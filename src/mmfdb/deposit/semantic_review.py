"""Digest-bound independent semantic review of the exported artifacts.

The machine checks (dictionary conformance, checksums, item digests) say a
package is well-formed; they do not say the exported content is scientifically
right. A *semantic review* is an independent reading of the actual exported
artifacts -- the rendered external README, metadata.cif, origins.json,
manifest_sha256.csv and the Zenodo metadata -- whose written verdict is bound
to the exact bytes read via a digest over the canonical evidence bundle
(:func:`evidence_bundle`). Any byte that changes -- a metadata edit, a
regeneration, a raw-data change -- changes the digest and voids the report;
the record must be reviewed again.

Opt-in per record: :func:`require_semantic_review` writes an explicit policy
into the record's private deposit sidecar (``review_policy``). Records without
the policy are unaffected (the generic gates keep working as before). A
required review is enforced wherever content leaves the machine -- upload,
metadata-only swap, DOI reservation, publish -- on BOTH hosts, production and
sandbox alike: the policy is bound to the record, not to a repository.

Where things live (both are curation state, never shipped: the archive and
its sidecars are selected by :func:`~mmfdb.deposit.zenodo.expected_files`,
and neither file is in it):

* the policy: ``review_policy`` inside ``<folder>.deposit.json`` (the record's
  private sidecar, beside the folder);
* the reports: ``<folder>.semantic-review.json``, beside the folder, one
  installed report per completed review, oldest first.

Honest limits, stated where the decision is made:

* Identity is self-reported. ``reviewer.provider`` / ``reviewer.model`` /
  ``reviewer.by`` are claims this machine cannot verify -- local report files
  carry no cryptographic authentication, and the gate must not pretend
  otherwise. :func:`install_report` therefore REFUSES any report claiming
  ``identity_verified: true``: inventing verification is worse than stating
  the limit.
* Independence of reviewer from producer cannot be *proven* from actor
  strings. Producer and reviewer identities are recorded side by side
  (advisory, for human judgement); the gate does not interpret them.
* A PASS never approves anything by itself. Owner review (every item
  approved at its current content), the machine checks and the publish
  approval all stay exactly as they were; the semantic gate only ADDS a
  requirement (:func:`gate_findings` is appended to
  :func:`~mmfdb.deposit.record.blockers`).
* No code here generates a passing report. The scaffold :func:`scaffold`
  writes carries no verdict and :func:`install_report` refuses it; the only
  way in is a review artifact a human or an independent LLM reviewer
  actually wrote after reading the exported bytes.

The report contract (what a reviewer fills in; see :func:`scaffold` for the
authoritative shape)::

    {
      "schema": "mmfdb.semantic-review/1",
      "record": "<record folder name>",
      "created_at": "<UTC ISO-8601>",
      "reviewed_artifact_digest": "<sha256 of the evidence bundle>",
      "evidence_bundle": {"README.md": {"sha256": ..., "bytes": ...},
                          ...,
                          "zenodo_metadata.json": {...},
                          "archive_items_digest": "<sha256>"},
      "verdict": "PASS" | "BLOCK",
      "findings": [{"severity": "blocker|major|minor|info",
                    "source": "<artifact or item id>",
                    "evidence": "<quoted bytes from the artifact>",
                    "summary": "<what it shows>"}],
      "reviewer": {"role": ..., "kind": "human|llm", "by": ...,
                   "provider": ..., "model": ..., "identity_verified": false},
      "independence": {"producer_identity": ..., "assessment": ...,
                       "verified": false},
      "limitations": [...],
      "notes": ""
    }
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
from pathlib import Path
from typing import Any

from .package import external_readme_text
from .record import METADATA_FILES, DepositRecord, _now, _reviewer

POLICY_SCHEMA = "mmfdb.semantic-review-policy/1"
REPORT_SCHEMA = "mmfdb.semantic-review/1"

#: The exported artifacts a review reads, by their shipped names. README.md is
#: reviewed as its rendered external text -- the bytes the repository page
#: shows, not the mermaid source in the record folder.
EVIDENCE_FILES = tuple(METADATA_FILES)

#: Findings of these severities prevent the operation, whatever the verdict says.
BLOCKING_SEVERITIES = ("blocker", "major")
SEVERITIES = ("blocker", "major", "minor", "info")
VERDICTS = ("PASS", "BLOCK")

#: The limitations every report carries; :func:`install_report` requires them
#: verbatim so no report can quietly claim more than the format can prove.
LIMITATIONS = (
    "Local report: this file is not cryptographically signed or authenticated; "
    "anyone with filesystem access can write or replace it.",
    "Reviewer/provider/model identity is self-reported and NOT verified; "
    "identity_verified must stay false.",
    "Producer/reviewer independence cannot be proven from actor strings; both "
    "identities are recorded for human judgement only.",
    "A PASS satisfies only the semantic review requirement; it never grants "
    "owner item approvals or the publish approval.",
)


# -- the policy ----------------------------------------------------------------

def required(rec: DepositRecord) -> bool:
    """Whether this record's policy demands a current semantic review."""
    return rec.review_policy.get("semantic_review") == "required"


def require_semantic_review(rec: DepositRecord, campaign: str = "", by: str = "",
                            note: str = "") -> dict:
    """Opt this record in: every external mutation needs a current PASS report.

    Explicit by design -- nothing here switches the requirement off again.
    Un-pausing a campaign is an owner decision made in the sidecar, not a
    flag this module offers. The policy is host-independent: it binds the
    record, so the sandbox is paused exactly like production.
    """
    policy = {"schema": POLICY_SCHEMA, "semantic_review": "required",
              "campaign": campaign, "set_by": by or _reviewer(),
              "set_at": _now(), "note": note}
    # Merge, never replace: a record can owe BOTH the semantic review and the
    # curation context gate; opting into one must not silently drop the other.
    rec.review_policy.update(policy)
    rec._note("semantic review required", campaign=campaign, note=note)
    return policy


# -- the canonical evidence bundle ---------------------------------------------

def _artifact_entry(data: bytes | None) -> dict:
    if data is None:
        return {"sha256": None, "bytes": 0, "missing": True}
    return {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def evidence_bundle(rec: DepositRecord) -> dict:
    """The exact bytes a review must have read, as source hashes.

    * the four exported metadata artifacts: README.md as its RENDERED external
      text (what the repository page shows -- ASCII tree, no mermaid),
      metadata.cif, origins.json and manifest_sha256.csv verbatim;
    * the Zenodo metadata as its canonical JSON text (the exact source the
      deposition is pushed from);
    * ``archive_items_digest``: the content digest the package is bound to,
      so raw-data changes invalidate the review just like metadata edits do.

    A missing artifact is recorded as ``missing`` rather than skipped: a
    review must not silently cover fewer bytes than it claims.
    """
    bundle: dict[str, Any] = {}
    for name in EVIDENCE_FILES:
        p = rec.folder / name
        if name == "README.md" and p.is_file():
            data = external_readme_text(p.read_text(encoding="utf-8")).encode("utf-8")
        else:
            data = p.read_bytes() if p.is_file() else None
        bundle[name] = _artifact_entry(data)
    text = json.dumps(rec.metadata, sort_keys=True, ensure_ascii=False)
    bundle["zenodo_metadata.json"] = _artifact_entry(text.encode("utf-8"))
    from .record import archive_digest

    bundle["archive_items_digest"] = archive_digest(rec)
    from .curation_gate import required as curation_required

    if curation_required(rec):
        # The reviewer reads the same briefing the adapter ran against: the
        # context digest rides in the bundle, so a briefing revision voids the
        # report even when no exported byte changed.
        from mmfdb.curation.scientific_context import ContextStore

        bundle["curation_context_digest"] = ContextStore.load(rec.folder).context_digest()
    return bundle


def bundle_digest(rec: DepositRecord) -> str:
    """sha256 over the canonical evidence bundle: what ``reviewed_artifact_digest`` binds."""
    text = json.dumps(evidence_bundle(rec), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- the report sidecar ---------------------------------------------------------

def report_path(rec: DepositRecord) -> Path:
    """Where the reports live: beside the record folder, never shipped."""
    return rec.folder.parent / f"{rec.folder.name}.semantic-review.json"


def load_reports(rec: DepositRecord) -> list[dict]:
    """Every installed report, oldest first. A malformed sidecar raises:
    the gate treats that as a blocker, it never reads past what it understands."""
    p = report_path(rec)
    if not p.is_file():
        return []
    d = json.loads(p.read_text(encoding="utf-8"))
    if d.get("schema") != REPORT_SCHEMA:
        raise ValueError(f"{p}: not a {REPORT_SCHEMA} report sidecar ({d.get('schema')!r})")
    if not isinstance(d.get("reports"), list):
        raise ValueError(f"{p}: 'reports' must be a list")
    return d["reports"]


def current_report(rec: DepositRecord) -> dict | None:
    """The newest installed report bound to the CURRENT bundle digest."""
    digest = bundle_digest(rec)
    found = None
    for r in load_reports(rec):
        if r.get("reviewed_artifact_digest") == digest:
            found = r
    return found


def effective_verdict(report: dict) -> str:
    """BLOCK unless the report says PASS and carries no blocker/major finding.

    A verdict is only as good as its findings: a "PASS" that lists a major
    problem does not clear the gate.
    """
    if report.get("verdict") != "PASS":
        return "BLOCK"
    findings = report.get("findings") or []
    bad = [f for f in findings if f.get("severity") in BLOCKING_SEVERITIES]
    return "BLOCK" if bad else "PASS"


# -- the gate -------------------------------------------------------------------

def gate_findings(rec: DepositRecord) -> list[str]:
    """Why the semantic review gate is not satisfied (empty = it is).

    No-op for records whose policy does not require a review. Everything
    below fails closed: a missing, unreadable, stale or negative report is a
    blocker, never a pass.
    """
    if not required(rec):
        return []
    campaign = rec.review_policy.get("campaign") or "this campaign"
    try:
        reports = load_reports(rec)
    except (ValueError, json.JSONDecodeError) as exc:
        return [f"semantic review ({campaign}): report sidecar unreadable -- {exc}; "
                "a reviewer must reinstall a valid report"]
    if not reports:
        return [f"semantic review ({campaign}): required by policy and missing -- "
                "an independent reviewer must read the exported artifacts and "
                "install a report (`review-report --scaffold` starts one)"]
    report = current_report(rec)
    digest = bundle_digest(rec)
    if report is None:
        newest = reports[-1].get("reviewed_artifact_digest", "?")
        return [f"semantic review ({campaign}): stale -- the record changed since "
                f"the last review (reviewed {str(newest)[:12]}, current {digest[:12]}); "
                "review the new artifacts and install a fresh report"]
    if effective_verdict(report) == "BLOCK":
        blocking = [f for f in report.get("findings", [])
                    if f.get("severity") in BLOCKING_SEVERITIES]
        first = blocking[0] if blocking else {}
        tail = (f"{len(blocking)} blocking finding(s)" if blocking
                else f"verdict {report.get('verdict')}")
        detail = f" -- {first.get('source', '?')}: {first.get('summary', '')}" if first else ""
        return [f"semantic review ({campaign}): BLOCKED by the review ({tail}){detail}; "
                "fix the findings and have the artifacts reviewed again"]
    return []


# -- installing a report ---------------------------------------------------------

def _validate(report: dict, rec: DepositRecord, digest: str, bundle: dict) -> None:
    def bad(why: str) -> None:
        raise ValueError(f"{rec.name}: refusing this semantic review report: {why}")

    if report.get("schema") != REPORT_SCHEMA:
        bad(f"schema must be {REPORT_SCHEMA!r}, not {report.get('schema')!r}")
    if report.get("record") != rec.name:
        bad(f"it reviews record {report.get('record')!r}, not {rec.name!r}")
    if report.get("reviewed_artifact_digest") != digest:
        bad("it is bound to other bytes "
            f"(reviewed {str(report.get('reviewed_artifact_digest'))[:12]}, "
            f"current {digest[:12]}) -- review the CURRENT artifacts")
    if report.get("evidence_bundle") != bundle:
        bad("its evidence bundle does not match the record's current one")
    if report.get("verdict") not in VERDICTS:
        bad(f"verdict must be one of {VERDICTS} (an empty scaffold is not a review)")
    findings = report.get("findings")
    if not isinstance(findings, list):
        bad("findings must be a list")
    for f in findings:
        if f.get("severity") not in SEVERITIES:
            bad(f"finding severity {f.get('severity')!r} is not one of {SEVERITIES}")
        for key in ("source", "evidence", "summary"):
            if not isinstance(f.get(key), str) or not f[key]:
                bad(f"a {f.get('severity')} finding has no {key}")
    if report.get("verdict") == "PASS" and any(
            f["severity"] in BLOCKING_SEVERITIES for f in findings):
        bad("it says PASS while carrying blocker/major findings -- the verdict "
            "must be BLOCK, or the findings resolved and the report rewritten")
    rv = report.get("reviewer")
    if not isinstance(rv, dict):
        bad("reviewer must name who reviewed (role, kind, by)")
    else:
        if not rv.get("role") or rv.get("kind") not in ("human", "llm") or not rv.get("by"):
            bad("reviewer needs a nonempty role, a kind of 'human' or 'llm', and a 'by' name")
        if rv.get("identity_verified") is not False:
            bad("reviewer.identity_verified must be false: this machine cannot "
                "cryptographically verify who wrote a local report, and a report "
                "claiming otherwise invents a guarantee")
        for key in ("provider", "model"):
            if rv.get(key) is not None and not isinstance(rv.get(key), str):
                bad(f"reviewer.{key} must be a string or null (it is a claim, never verified)")
    if tuple(report.get("limitations") or ()) != LIMITATIONS:
        bad("limitations must state the format's limits verbatim (a report that "
            "claims more than a local file can prove is not installable)")
    ind = report.get("independence")
    if not isinstance(ind, dict) or not ind.get("assessment") or \
            ind.get("verified") is not False:
        bad("independence needs the reviewer's own assessment and verified: false "
            "(independence is asserted by the reviewer, not proven here)")


def install_report(rec: DepositRecord, report: dict, source: str = "") -> dict:
    """Validate and install one completed review, binding it to the current bytes.

    Refused unless the report reviews exactly the current evidence bundle
    (an approval of other bytes is not an approval of these), names its
    reviewer honestly, and states the format's limits. The install is noted
    in the record's log; the report itself is appended to the private sidecar.
    """
    digest, bundle = bundle_digest(rec), evidence_bundle(rec)
    _validate(report, rec, digest, bundle)
    stored = dict(report, installed_at=_now(), **({"source": source} if source else {}))
    p = report_path(rec)
    reports = load_reports(rec) if p.is_file() else []
    p.write_text(json.dumps({"schema": REPORT_SCHEMA, "record": rec.name,
                             "reports": reports + [stored]},
                            indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    rec._note("semantic review installed", verdict=report["verdict"],
              digest=digest, reviewer=report["reviewer"].get("by"),
              findings=len(report["findings"]))
    return stored


def producer_identity(rec: DepositRecord) -> str:
    """The last recorded producer/helper actor, as a claim for the report.

    Advisory only: a free string from the log, kept beside the reviewer's
    identity so a human can judge independence. The gate cannot verify either.
    """
    for e in reversed(rec.log):
        if e.get("event") != "review" and e.get("by"):
            return str(e["by"])
    return ""


def scaffold(rec: DepositRecord) -> dict:
    """An EMPTY report for a reviewer to fill in after reading the exported bytes.

    Carries no verdict and no findings: :func:`install_report` refuses it
    until a review happened. Nothing in this module can turn it into a PASS.
    """
    return {
        "schema": REPORT_SCHEMA,
        "record": rec.name,
        "created_at": _now(),
        "reviewed_artifact_digest": bundle_digest(rec),
        "evidence_bundle": evidence_bundle(rec),
        "verdict": None,
        "findings": [],
        "reviewer": {"role": "independent semantic reviewer", "kind": None,
                     "by": None, "provider": None, "model": None,
                     "identity_verified": False},
        "independence": {"producer_identity": producer_identity(rec),
                         "assessment": None, "verified": False},
        "limitations": list(LIMITATIONS),
        "notes": "",
    }


def state(rec: DepositRecord) -> str:
    """One word for :func:`~mmfdb.deposit.zenodo.record_status`: how the gate stands."""
    if not required(rec):
        return "n/a"
    try:
        reports = load_reports(rec)
    except (ValueError, json.JSONDecodeError):
        return "unreadable"
    if not reports:
        return "missing"
    report = current_report(rec)
    if report is None:
        return "stale"
    return "current PASS" if effective_verdict(report) == "PASS" else "current BLOCK"
