# The evidence-led curation pipeline

MMFDB's curation pipeline separates two things that usually get blurred: the
**scientific context** a record needs (what the owner said, what a document
says, what may not be inferred) and the **candidate** a pipeline run produces
(the selected values, with their provenance). The core lives in
`mmfdb.curation`; it is project-agnostic — no domain science is hardcoded in
it, and it never imports the deposit module (the dependency points the other
way: the deposit gates import `mmfdb.curation`).

## The briefing store (`mmfdb.curation.scientific_context`)

Briefings live in an append-only store beside a project folder:
`<folder>.curation-context.json`. Curation state is never shipped with the
data.

```python
from mmfdb.curation.scientific_context import ContextStore

store = ContextStore.load(folder)        # empty store if the project has none
stored = store.add({                     # appended + saved atomically
    "entry_id": "laser-swap-655-640",
    "statement": "The 655 nm diode was replaced ... (EXACT words, kept verbatim)",
    "source": {"kind": "owner", "by": "M. Okafor", "ref": "logbook p. 42"},
    "applies_to": {"fields": ["excitation_nm"], "records": ["t4l-urea"]},
    "accepted_interpretation": "Header excitation entries after the swap are stale.",
    "prohibited_inference": ["Do not infer excitation from the header entry."],
    "evidence_refs": [{"path": "logbook/2026-02-18.md", "sha256": "..."}],
})
stored["version"], stored["digest"]      # assigned by the store
store.context_digest()                   # one digest over the whole history
store.latest("laser-swap-655-640")       # newest version
store.history("laser-swap-655-640")      # every version, append-only
store.conflicts()                        # UNRESOLVED entry-vs-entry contradictions
store.declared_conflicts()               # contradictions an entry declares & adjudicates
```

Rules the store enforces (each has a test):

- **Verbatim.** `statement` and `source` are never normalized, summarized or
  re-classified. A curator's input is never downgraded to a weaker note.
- **Immutable + explicitly versioned.** A revision is a NEW entry with
  `supersedes: <digest of the newest version>`. Without it (or with a wrong
  digest) the store refuses. Nothing silently replaces a statement.
- **Content-addressed.** `entry_digest` excludes `digest`/`created_at`;
  identical content gives identical digests.
- **Contradictions are kept.** Two effective entries that read the same field
  with differing `accepted_interpretation` are flagged by `conflicts()` and
  block candidates until an explicit revision settles them. A conflict an
  entry *declares* (e.g. against a stale header) is documented-and-adjudicated
  by that entry: it rides with the briefing for every reviewer, but does not
  block. Both sides are always preserved.

`validate_entry(entry)` and `mmfdb.curation.schema.briefing_json_schema()`
describe the same contract twice — as code and as the JSON Schema materialized
at `docs/curation/briefing.schema.json` (tests make drift impossible).
Worked examples: `examples/curation/`.

## Acknowledgement receipts

A receipt acknowledges briefings. It cites the **exact briefing digest**, the
**digest of every acknowledged entry**, the **actual effect** it claims, and
**evidence links**:

```python
from mmfdb.curation.scientific_context import acknowledge, validate_receipt

receipt = acknowledge(store, ["laser-swap-655-640"],
                      effect={"applied": True, "fields": ["excitation_nm"],
                              "how": "selected excitation_nm from the briefing, "
                                     "not the header"},
                      evidence=[{"ref": "facts.json", "sha256": "..."}],
                      by="t4l-header-adapter")
validate_receipt(store, receipt)   # refuses: wrong digest, unknown entry,
                                   # empty effect/evidence, altered limitations
```

**A receipt records a claim of acknowledgement and its stated effect; it does
not prove the acknowledged behavior happened.** That limitation ships inside
every receipt verbatim and installers refuse receipts that reword it.
Validation fails closed: any briefing revision voids every receipt made
against the old digest.

## The adapter contract (`mmfdb.curation.adapter`)

An adapter is the only place with project-specific knowledge. It reads its
inputs and produces **observations** (what the inputs literally say) and
**selected facts** (what it puts forward), each with **field provenance**, plus
a structural **correction policy**:

```python
from mmfdb.curation.adapter import Adapter, AdapterResult, fact, observation

class T4LHeaderAdapter(Adapter):
    id = "t4l-header-reader"
    version = "1.0"
    # TCSPC laser/excitation header entries are untrusted manual entries:
    correction_policy = {"excitation_nm": {"header_trusted": False}}

    def observe(self, ctx) -> AdapterResult:
        r = AdapterResult(adapter_id=self.id, adapter_version=self.version,
                          correction_policy=dict(self.correction_policy))
        header = parse_ht3_or_log(ctx.inputs["header"].data)
        r.observations.append(observation("excitation_nm", header["excitation_nm"],
                                          "header", "acquisition header"))
        entry = ctx.store.latest("laser-swap-655-640")   # the OKF/logbook correction
        if entry:
            r.selected_facts.append(fact("excitation_nm", corrected_value,
                                         "corrected", "correction", "owner briefing",
                                         briefing_entry_ids=["laser-swap-655-640"]))
            r.effects["laser-swap-655-640"] = {
                "applied": True, "fields": ["excitation_nm"],
                "how": "took the excitation from the briefing + OKF evidence"}
            r.constraints.append("laser-swap-655-640")
        else:
            r.selected_facts.append(fact("excitation_nm", header["excitation_nm"],
                                         "verified", "header", "acquisition header"))
        return r
```

The enforcement (`enforce_corrections`) is **structural — never phrase
scanning**: for each selected fact it compares the provenance *kind* against
the applicable owner briefings and the declared policy.

- A **header** fact on a field that an owner briefing corrects is **always**
  demoted to `unresolved` — citing the briefing does not make the header
  value trustworthy (an untrusted manual entry can never become a verified
  fact, whatever it cites).  The corrected value must be put forward as a
  `correction`-kind fact that cites the correcting entries: sourced from the
  briefing, not from the header.
- A `correction`-kind fact must cite the briefing too, or it is an
  untraceable claim.
- A field the policy marks untrusted with **no** owner briefing available is
  reported unresolved — missing context surfaces instead of passing.

Applicability respects `applies_to` scope: a `records`-scoped correction
applies only to the named records (empty = project-wide), and when the
project cannot be named the scope resolves fail-closed (the fact is demoted,
never silently verified).

The same briefing the adapter ran against is what the reviewer later receives
(`mmfdb.curation.cli briefing --json`, or the deposit evidence bundle digest).

## The candidate packet (`mmfdb.curation.candidate`)

One packet persists everything about a run: input/evidence/output **hashes**,
the **context digest** and entry identities, the **receipts**, the **adapter**
id/version, the **applied constraints**, the **unresolved fields**, and the
append-only **stage log**. Stages, forward-only:

```
generated -> machine_valid -> semantic_review_required -> (owner review loop)
                           \-> owner_review_required
any non-terminal stage  -> rejected            rejected is terminal
```

`machine_valid` means structurally sound (provenance present, receipts
validate against the *current* briefing) — never that the content is
scientifically right.

## One run() for API and CLI (`mmfdb.curation.pipeline`)

```python
from mmfdb.curation.pipeline import run, check_status

packet = run(MyAdapter(), project_folder,
             {"header": "acquisitions/session.ht3"}, by="curator")
packet["stage"]                    # semantic_review_required / owner_review_required / rejected
check_status(project_folder)       # ok, findings, conflicts, packets, context_digest
```

The CLI (`python -m mmfdb.curation`) is a thin wrapper over the same functions:

```
briefing-add PROJECT FILE     add entries; revisions require `supersedes`
briefing PROJECT [--json]     the briefing a run — and a reviewer — receives
run PROJECT --adapter module:Callable [--input NAME=PATH ...] [--by NAME]
check PROJECT                 exit 0 only when nothing stands out (fail closed)
evidence PROJECT              the canonical evidence bundle (context + packet digests)
```

Packets land in `<folder>.curation/` beside the project — one artifact per
run, never overwritten; the audit trail is append-only.

## Deposit integration (`mmfdb.deposit.curation_gate`)

For deposit records the gate is **opt-in per record** and merges with the
semantic review policy:

```
python -m mmfdb.deposit review-policy RECORD --require-curation-context
```

When required (and only then):

- `blockers(rec)` includes the curation findings: no packet, a packet bound to
  a stale briefing, an unacknowledged briefing, unresolved fields, or an
  unresolved briefing contradiction — each blocks upload, metadata swap, DOI
  reservation and publish on both hosts.
- `semantic_review.evidence_bundle(rec)` gains `curation_context_digest`:
  the reviewer reads the same briefing the adapter ran against, so **revising
  the briefing invalidates the installed review even when no exported byte
  changed**.
- The gate only ADDS requirements: a clean packet never clears owner item
  approvals, the machine checks or the publish approval, and a semantic PASS
  never grants owner approval. There is no auto-PASS anywhere.

Records that never opted in are untouched — same blockers, same evidence
bundle keys (tests pin this).

## Honest limits

- Receipts and packets are local JSON: nothing here is cryptographically
  authenticated, and no receipt *proves* behavior — it records a claim and its
  digest bindings.
- `machine_valid` is structural validation, not scientific judgement; the
  semantic review of the exported artifacts and the owner approvals stay
  exactly as they were.
- Contradiction detection is structural (same field, differing accepted
  readings). It cannot catch semantically distinct wording — that is what the
  independent reviewer is for.
