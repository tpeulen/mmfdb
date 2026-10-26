"""End to end, on the real CLI, with a project that has nothing to do with T4L.

The synthetic ``rubisco-session-2026`` project ships a MISLEADING run header
(the shelf label says ``rbcL-WT``, the buffer column says ``7.5``) while the
owner's logbook says the batch is the ``rbcL-C470A`` construct and the buffers
were re-made at pH 8.0 after a buffer-cart swap.  The run proves, through the
installed ``python -m mmfdb.curation`` commands only:

* the header-only values never become verified facts -- the first run routes
  the uncorrected construct to owner review instead,
* the owner's words stay verbatim and revising them is explicit (supersedes),
* the corrected values carry their briefing citations, and after both
  corrections the candidate routes to semantic review and ``check`` passes,
* every artifact lands on disk (briefing store, two packets, evidence bundle),
  and no T4L code or deposit module is involved anywhere.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mmfdb.curation.candidate import newest_packet, packets_dir
from mmfdb.curation.scientific_context import ContextStore

PY = sys.executable
FIXTURES = Path(__file__).parent / "fixtures"

PH_ENTRY_V1 = {
    "entry_id": "buffer-ph-is-8.0",
    "statement": ("The buffers were re-made at pH 8.0 on 2026-03-01 after the buffer-cart "
                  "swap; the run header's pH column still says 7.5 for sessions after that."),
    "source": {"kind": "owner", "by": "R. Chandra", "ref": "logbook p. 12"},
    "applies_to": {"fields": ["buffer_pH"]},
    "accepted_interpretation": "buffer pH is 8.0",
    "prohibited_inference": ["Do not infer the buffer pH from the run header column."],
    "evidence_refs": [{"path": "logbook.md"}],
}
CONSTRUCT_ENTRY = {
    "entry_id": "batch-is-rbcl-c470a",
    "statement": ("This protein batch is the rbcL-C470A mutant; the shelf label rbcL-WT "
                  "was printed before the mutagenesis order was filled."),
    "source": {"kind": "owner", "by": "R. Chandra", "ref": "sequencing report 2026-014"},
    "applies_to": {"fields": ["construct"]},
    "accepted_interpretation": "rbcL-C470A",
    "unresolved_conflicts": [{"with": "shelf-label", "description": "the vial says rbcL-WT"}],
}


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    p = tmp_path / "rubisco-session-2026"
    p.mkdir()
    (p / "header.json").write_text(json.dumps(
        {"construct": "rbcL-WT", "buffer_pH": 7.5, "instrument": "Xcalibur-2"}))
    (p / "logbook.md").write_text(
        "# logbook\n\n2026-03-01: buffer cart swapped; all buffers re-made at pH 8.0.\n"
        "2026-03-02: sequencing says this batch is rbcL-C470A, shelf label is stale.\n")
    return p


def _cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(FIXTURES))
    return subprocess.run([PY, "-m", "mmfdb.curation", *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)


def test_generic_project_end_to_end_through_the_real_cli(project: Path, tmp_path: Path):
    workdir = tmp_path  # cwd for the CLI (PYTHONPATH carries the adapter)

    # -- 1. the owner logs the pH correction; the construct is NOT yet corrected
    briefing = workdir / "ph.json"
    briefing.write_text(json.dumps(PH_ENTRY_V1))
    r = _cli(["briefing-add", str(project), str(briefing)], workdir)
    assert r.returncode == 0, r.stderr + r.stdout

    # -- 2. first candidate: the misleading header meets the briefing
    r = _cli(["run", str(project), "--adapter", "rubisco_adapter:SampleSheetAdapter",
              "--input", f"header={project / 'header.json'}", "--by", "curator-1"], workdir)
    assert r.returncode == 0, r.stderr + r.stdout
    packet1 = newest_packet(project)
    assert packet1["adapter"]["id"] == "rubisco-sample-sheet"
    # the uncorrected construct cannot pass: owner review, not a verified fact
    assert packet1["stage"] == "owner_review_required"
    construct = [f for f in packet1["selected_facts"] if f["field"] == "construct"]
    assert construct[0]["status"] == "unresolved"
    # the pH briefing WAS applied and acknowledged, with a receipt
    ph = [f for f in packet1["selected_facts"] if f["field"] == "buffer_pH"]
    assert ph[0]["value"] == 8.0 and ph[0]["provenance"]["kind"] == "correction"
    assert "buffer-ph-is-8.0" in ph[0]["provenance"]["briefing_entry_ids"]
    assert packet1["receipts"] and packet1["applied_constraints"] == ["buffer-ph-is-8.0"]
    # the misleading header survives as an OBSERVATION -- both readings preserved
    obs = [o for o in packet1["observations"] if o["field"] == "buffer_pH"]
    assert obs[0]["value"] == 7.5
    # ... and the packet is bound to the exact briefing it ran against
    assert packet1["context"]["digest"] == ContextStore.load(project).context_digest()
    assert (packets_dir(project) / f"{packet1['candidate_id']}.json").is_file()

    r = _cli(["check", str(project)], workdir)
    assert r.returncode == 1 and "unresolved" in r.stdout  # fail closed

    # -- 3. the owner revises the pH briefing (explicit supersedes) and adds
    #       the construct correction
    store = ContextStore.load(project)
    first = store.latest("buffer-ph-is-8.0")
    revision = workdir / "ph-v2.json"
    revision.write_text(json.dumps(
        PH_ENTRY_V1 | {"statement": "pH 8.0, double-checked against the buffer log",
                       "supersedes": first["digest"]}))
    r = _cli(["briefing-add", str(project), str(revision)], workdir)
    assert r.returncode == 0, r.stderr + r.stdout
    construct_file = workdir / "construct.json"
    construct_file.write_text(json.dumps(CONSTRUCT_ENTRY))
    r = _cli(["briefing-add", str(project), str(construct_file)], workdir)
    assert r.returncode == 0, r.stderr + r.stdout
    revised = ContextStore.load(project)
    assert revised.latest("buffer-ph-is-8.0")["version"] == 2
    assert revised.history("buffer-ph-is-8.0")[0]["statement"] == PH_ENTRY_V1["statement"]

    # -- 4. second candidate: both corrections land, the run goes clean
    r = _cli(["run", str(project), "--adapter", "rubisco_adapter:SampleSheetAdapter",
              "--input", f"header={project / 'header.json'}", "--by", "curator-1"], workdir)
    assert r.returncode == 0, r.stderr + r.stdout
    packet2 = newest_packet(project)
    assert packet2["stage"] == "semantic_review_required"
    assert packet2["unresolved_fields"] == []
    facts = {f["field"]: f for f in packet2["selected_facts"]}
    assert facts["construct"]["value"] == "rbcL-C470A"
    assert facts["construct"]["provenance"]["briefing_entry_ids"] == ["batch-is-rbcl-c470a"]
    # no header-kind fact anywhere: the misleading header is quoted, never trusted
    assert not any(f["provenance"]["kind"] == "header" and f["status"] == "verified"
                   for f in packet2["selected_facts"])
    assert packet2["context"]["digest"] == revised.context_digest()
    assert packet2["candidate_id"] != packet1["candidate_id"]

    r = _cli(["check", str(project)], workdir)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout + r.stderr

    # -- 5. the reviewer receives the SAME briefing, and the evidence bundle
    #       binds context, packets and digests
    r = _cli(["briefing", str(project), "--json"], workdir)
    assert r.returncode == 0
    reviewer_briefing = [json.loads(line) for line in r.stdout.splitlines()
                         if line.startswith("{")]
    statements = {e["statement"] for e in reviewer_briefing}
    # the CURRENT words, verbatim -- never paraphrased, never downgraded
    assert "pH 8.0, double-checked against the buffer log" in statements
    assert CONSTRUCT_ENTRY["statement"] in statements
    # and the reviewer sees the declared conflict beside the ruling
    construct_entry = [e for e in reviewer_briefing
                       if e["entry_id"] == "batch-is-rbcl-c470a"][0]
    assert construct_entry["unresolved_conflicts"][0]["description"] == \
        "the vial says rbcL-WT"
    r = _cli(["evidence", str(project)], workdir)
    assert r.returncode == 0
    bundle = json.loads(r.stdout)
    assert bundle["context_digest"] == revised.context_digest()
    assert bundle["packets"][0]["digest"] and bundle["ok"] is True
    (workdir / "evidence.json").write_text(r.stdout)  # an artifact, not a claim

    # -- 6. both packets stay on disk: the audit trail is append-only
    assert len(list(packets_dir(project).glob("*.json"))) == 2
    # the stale packet is detectably bound to the OLD briefing digest
    assert packet1["context"]["digest"] != packet2["context"]["digest"]


def test_the_pipeline_core_carries_no_t4l_science_and_no_deposit_imports():
    import mmfdb.curation

    pkg_dir = Path(mmfdb.curation.__file__).parent
    for py in list(pkg_dir.glob("*.py")) + list(pkg_dir.glob("*/*.py")):
        text = py.read_text(encoding="utf-8").lower()
        assert "t4l" not in text and "lysozyme" not in text, py
        # docstrings may name the dependency direction; actual imports may not
        code = py.read_text(encoding="utf-8")
        assert "from mmfdb.deposit" not in code and "import mmfdb.deposit" not in code, py
    src = (FIXTURES / "rubisco_adapter.py").read_text(encoding="utf-8")
    assert "mmfdb.deposit" not in src and "t4l" not in src.lower()
