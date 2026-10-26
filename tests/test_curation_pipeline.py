"""The candidate pipeline: adapter contract, correction enforcement, packets.

What matters: a header-only value for a field an owner corrected can never
become a verified fact (the mechanism is structural -- provenance kind plus
briefing applicability, never phrase scanning); the packet persists the exact
inputs, briefing state, receipts, evidence and output hashes with the applied
constraints and the unresolved fields; the stage machine fails closed; and the
CLI runs the very same ``run()`` the Python API does.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from mmfdb.curation.adapter import (
    Adapter,
    AdapterResult,
    AdapterError,
    InputFile,
    enforce_corrections,
    fact,
    observation,
)
from mmfdb.curation.candidate import (
    PACKET_SCHEMA,
    CandidateError,
    advance,
    build_packet,
    load_packet,
    machine_findings,
    packet_digest,
    route,
    save_packet,
)
from mmfdb.curation.pipeline import check_status, run
from mmfdb.curation.scientific_context import ContextStore

OWNER = {"kind": "owner", "by": "M. Okafor"}


def _store(tmp_path: Path, *entries: dict) -> ContextStore:
    store = ContextStore.load(tmp_path)
    for e in entries:
        store.add(e)
    return store


LASER = {"entry_id": "laser-swap-655-640", "statement": "excitation is 640 nm after the swap",
         "source": OWNER, "applies_to": {"fields": ["excitation_nm"]}}
CONSTRUCT = {"entry_id": "batch-is-c20s", "statement": "this batch is PhyB2-C20S, not WT",
             "source": OWNER, "applies_to": {"fields": ["construct"]}}


class _Adapter(Adapter):
    id = "test-reader"
    version = "1.0"
    correction_policy = {"excitation_nm": {"header_trusted": False},
                         "construct": {"header_trusted": False}}

    def observe(self, ctx: object) -> AdapterResult:
        r = AdapterResult(adapter_id=self.id, adapter_version=self.version,
                          correction_policy=dict(self.correction_policy))
        header = json.loads(ctx.inputs["header"].data)
        r.observations.append(observation(
            "excitation_nm", header["excitation_nm"], "header", "acq header",
            ref="header.json"))
        r.selected_facts.append(fact(
            "excitation_nm", header["excitation_nm"], "verified", "header",
            "acq header", ref="header.json"))
        r.selected_facts.append(fact(
            "construct", header["construct"], "verified", "header",
            "acq header", ref="header.json"))
        return r


def _ctx(tmp_path: Path, store: ContextStore, header: dict | None = None) -> object:
    from mmfdb.curation.adapter import RunContext

    data = json.dumps(header or {"excitation_nm": 655, "construct": "PhyB2-WT"}).encode()
    return RunContext(inputs={"header": InputFile("header", None, data)},
                      store=store, project=tmp_path)


# -- the adapter contract ---------------------------------------------------------

def test_a_fact_without_provenance_kind_or_source_is_refused():
    with pytest.raises(AdapterError, match="kind"):
        fact("excitation_nm", 640, "verified", "stethoscope", "nobody")
    with pytest.raises(AdapterError, match="source"):
        fact("excitation_nm", 640, "verified", "header", "")
    with pytest.raises(AdapterError, match="status"):
        fact("excitation_nm", 640, "definitely true", "header", "h")


def test_header_only_value_on_a_corrected_field_never_becomes_verified(tmp_path: Path):
    store = _store(tmp_path, LASER)
    result = _Adapter().observe(_ctx(tmp_path, store))
    unresolved = enforce_corrections(result, store)
    exc = [f for f in result.selected_facts if f["field"] == "excitation_nm"]
    assert exc[0]["status"] == "unresolved"
    assert any(u["field"] == "excitation_nm" and "header-only" in u["reason"] for u in unresolved)
    assert "laser-swap-655-640" in unresolved[0]["entry_ids"]


def test_a_fact_citing_the_correction_entry_stays_verified(tmp_path: Path):
    store = _store(tmp_path, LASER)
    result = _Adapter().observe(_ctx(tmp_path, store))
    result.selected_facts[0] = fact("excitation_nm", 640, "corrected", "correction",
                                    "owner briefing", briefing_entry_ids=["laser-swap-655-640"])
    result.effects["laser-swap-655-640"] = {
        "applied": True, "fields": ["excitation_nm"], "how": "took 640 from the briefing"}
    unresolved = enforce_corrections(result, store)
    assert result.selected_facts[0]["status"] == "corrected"
    assert not any(u["field"] == "excitation_nm" for u in unresolved)


def test_untrusted_header_without_any_briefing_stays_unresolved(tmp_path: Path):
    store = _store(tmp_path)  # no briefing at all
    result = _Adapter().observe(_ctx(tmp_path, store))
    unresolved = enforce_corrections(result, store)
    fields = {u["field"] for u in unresolved}
    assert {"excitation_nm", "construct"} <= fields
    assert not any("briefing" in u["reason"] and "no owner" not in u["reason"]
                   for u in unresolved if u["field"] == "excitation_nm")


def test_correction_provenance_without_a_briefing_reference_is_demoted(tmp_path: Path):
    store = _store(tmp_path, LASER)
    result = _Adapter().observe(_ctx(tmp_path, store))
    result.selected_facts[0] = fact("excitation_nm", 640, "corrected", "correction", "trust me")
    unresolved = enforce_corrections(result, store)
    assert result.selected_facts[0]["status"] == "unresolved"
    assert any("without a briefing reference" in u["reason"] for u in unresolved)


# -- the owner rule: citing a warning never verifies an untrusted value ------------

def test_a_header_fact_citing_the_correction_is_still_demoted(tmp_path: Path):
    """A header-only value does not become verified by citing the briefing that
    warns about it: the citation must be carried by a ``correction``-kind fact
    whose source is the briefing (independent evidence), not the header."""
    store = _store(tmp_path, LASER)
    result = _Adapter().observe(_ctx(tmp_path, store))
    result.selected_facts[0] = fact(
        "excitation_nm", 655, "verified", "header", "acq header", ref="header.json",
        briefing_entry_ids=["laser-swap-655-640"])
    unresolved = enforce_corrections(result, store)
    assert result.selected_facts[0]["status"] == "unresolved"
    assert any(u["field"] == "excitation_nm" and "header-only" in u["reason"]
               for u in unresolved)


def test_a_bypassing_header_fact_citing_the_briefing_never_reaches_review_ready(tmp_path: Path):
    """Known-bad header bytes (here: only re-labelled with a citation) must not
    let the packet land in ``semantic_review_required`` -- the owner reviews it."""
    project = tmp_path / "phyb2-bypass"
    project.mkdir()
    _store(project, LASER)

    class CiteHeader(_Adapter):
        def observe(self, ctx):
            r = AdapterResult(adapter_id=self.id, adapter_version=self.version,
                              correction_policy=dict(self.correction_policy))
            header = json.loads(ctx.inputs["header"].data)
            r.selected_facts.append(fact(
                "excitation_nm", header["excitation_nm"], "verified", "header",
                "acq header", briefing_entry_ids=["laser-swap-655-640"]))
            r.effects["laser-swap-655-640"] = {
                "applied": True, "fields": ["excitation_nm"],
                "how": "cited the briefing over the header value"}
            r.constraints.append("laser-swap-655-640")
            return r

    packet = run(CiteHeader(), project, {"header": b'{"excitation_nm": 655}'})
    assert packet["stage"] == "owner_review_required"
    assert any(u["field"] == "excitation_nm" for u in packet["unresolved_fields"])


# -- scoped applicability: unrelated facts are preserved ---------------------------

PH_OTHER = {"entry_id": "ph-scope-other", "statement": "buffer pH is 8.0 in other-dataset",
            "source": OWNER,
            "applies_to": {"fields": ["buffer_pH"], "records": ["other-dataset"]}}
PH_HERE = {"entry_id": "ph-scope-here", "statement": "buffer pH is 8.0 in phyb2-scope",
           "source": OWNER,
           "applies_to": {"fields": ["buffer_pH"], "records": ["phyb2-scope"]}}


def _scoped_result() -> AdapterResult:
    result = AdapterResult(adapter_id="test-reader", adapter_version="1.0")
    result.selected_facts.append(fact("buffer_pH", 7.5, "verified", "header", "acq header"))
    return result


def test_a_correction_scoped_to_other_records_preserves_this_projects_fact(tmp_path: Path):
    store = _store(tmp_path, PH_OTHER)
    result = _scoped_result()
    unresolved = enforce_corrections(result, store, project="phyb2-scope")
    assert result.selected_facts[0]["status"] == "verified"  # unrelated fact preserved
    assert unresolved == []


def test_a_correction_scoped_to_this_record_still_demotes(tmp_path: Path):
    store = _store(tmp_path, PH_HERE)
    result = _scoped_result()
    unresolved = enforce_corrections(result, store, project="phyb2-scope")
    assert result.selected_facts[0]["status"] == "unresolved"
    assert any(u["field"] == "buffer_pH" for u in unresolved)


def test_scoped_correction_without_project_context_fails_closed(tmp_path: Path):
    """Without a project name the scope cannot be resolved, so the fact is not
    silently verified -- it is demoted and a person decides."""
    store = _store(tmp_path, PH_HERE)
    result = _scoped_result()
    unresolved = enforce_corrections(result, store)
    assert result.selected_facts[0]["status"] == "unresolved"


# -- the packet --------------------------------------------------------------------

def _packet(tmp_path: Path, store: ContextStore, result: AdapterResult, receipts=()):
    header = InputFile("header", None, b'{"excitation_nm": 655}')
    inputs = {"header": {"sha256": __import__("hashlib").sha256(header.data).hexdigest(),
                         "bytes": len(header.data), "path": "header"}}
    return build_packet(result, store, inputs, receipts, by="tester")


def test_packet_persists_hashes_context_receipts_constraints_and_stages(tmp_path: Path):
    store = _store(tmp_path, LASER)
    result = _Adapter().observe(_ctx(tmp_path, store))
    result.constraints.append("laser-swap-655-640")
    result.evidence["logbook.md"] = b"logbook text"
    result.outputs["facts.json"] = b"{}"
    packet = _packet(tmp_path, store, result)
    assert packet["schema"] == PACKET_SCHEMA
    assert packet["context"]["digest"] == store.context_digest()
    assert packet["inputs"]["header"]["sha256"]
    assert packet["evidence"]["logbook.md"]["sha256"]
    assert packet["output"]["facts.json"]["sha256"]
    assert packet["applied_constraints"] == ["laser-swap-655-640"]
    assert packet["adapter"] == {"id": "test-reader", "version": "1.0"}
    assert packet["stage"] == "generated"
    assert packet["stage_log"][-1]["to"] == "generated"
    p = save_packet(packet, tmp_path)
    assert load_packet(p)["candidate_id"] == packet["candidate_id"]
    assert packet_digest(load_packet(p)) == packet_digest(packet)


def test_stage_machine_rejects_illegal_jumps_and_rejected_is_terminal():
    packet = {"stage": "generated", "stage_log": []}
    with pytest.raises(CandidateError, match="transition"):
        advance(packet, "semantic_review_required", "too fast")
    advance(packet, "machine_valid", "checks pass")
    advance(packet, "owner_review_required", "unresolved construct")
    advance(packet, "semantic_review_required", "owner reviewed")
    with pytest.raises(CandidateError, match="terminal"):
        advance(packet | {"stage": "rejected"}, "machine_valid", "no way back")
    assert [s["to"] for s in packet["stage_log"]] == [
        "machine_valid", "owner_review_required", "semantic_review_required"]


def test_machine_validation_fails_closed_on_tampered_facts_and_stale_context(tmp_path: Path):
    store = _store(tmp_path, LASER)
    result = _Adapter().observe(_ctx(tmp_path, store))
    packet = _packet(tmp_path, store, result)
    assert machine_findings(packet, store) == []  # clean packet passes quietly
    broken = packet | {"selected_facts": [{"field": "x", "value": 1, "status": "verified",
                                           "provenance": {"kind": "guess", "source": "vibes"}}]}
    assert any("provenance" in f or "kind" in f for f in machine_findings(broken, store))
    stale = packet | {"context": {"digest": "0" * 64, "entries": []}}
    assert any("stale" in f for f in machine_findings(stale, store))


# -- the pipeline -------------------------------------------------------------------

def test_pipeline_routes_unresolved_fields_to_owner_review(tmp_path: Path):
    project = tmp_path / "phyb2"
    project.mkdir()
    store = _store(project, LASER)
    packet = run(_Adapter(), project, {"header": b'{"excitation_nm": 655, "construct": "WT"}'})
    # the header-only construct cannot be verified, so a human must review
    assert packet["stage"] == "owner_review_required"
    assert any(u["field"] == "construct" for u in packet["unresolved_fields"])
    status = check_status(project)
    assert not status["ok"] and status["packets"][0]["candidate_id"] == packet["candidate_id"]


def test_pipeline_routes_a_clean_packet_to_semantic_review(tmp_path: Path):
    project = tmp_path / "phyb2-clean"
    project.mkdir()
    _store(project, LASER)

    class Clean(_Adapter):
        def observe(self, ctx):
            r = AdapterResult(adapter_id=self.id, adapter_version=self.version,
                              correction_policy=dict(self.correction_policy))
            r.selected_facts.append(fact("excitation_nm", 640, "corrected", "correction",
                                         "owner briefing",
                                         briefing_entry_ids=["laser-swap-655-640"]))
            r.effects["laser-swap-655-640"] = {
                "applied": True, "fields": ["excitation_nm"], "how": "briefing applied"}
            r.constraints.append("laser-swap-655-640")
            return r

    packet = run(Clean(), project, {"header": b"{}"})
    assert packet["stage"] == "semantic_review_required"
    status = check_status(project)
    assert status["ok"], status["findings"]


def test_check_status_flags_an_unacknowledged_briefing_and_a_stale_packet(tmp_path: Path):
    project = tmp_path / "phyb2-mute"
    project.mkdir()
    store = _store(project, LASER)
    packet = run(_Adapter(), project, {"header": b'{"excitation_nm": 655, "construct": "WT"}'})
    status = check_status(project)
    # the adapter never acknowledged the laser briefing: the receipt is missing
    assert any("unacknowledged" in f and "laser-swap-655-640" in f for f in status["findings"])
    assert not status["ok"]
    # ... and once the briefing is revised, the packet is stale
    first = store.latest("laser-swap-655-640")
    store.add(LASER | {"statement": "640 nm, double-checked", "supersedes": first["digest"]})
    status = check_status(project)
    assert any("stale" in f for f in status["findings"])
    assert packet["context"]["digest"] != store.context_digest()


# -- the CLI runs the same contract --------------------------------------------------

def test_cli_briefing_add_run_check_use_the_same_core(tmp_path: Path):
    from mmfdb.curation.cli import cli

    project = tmp_path / "phyb2-cli"
    project.mkdir()
    (project / "header.json").write_text('{"excitation_nm": 655, "construct": "PhyB2-WT"}')
    briefing = tmp_path / "laser.json"
    briefing.write_text(json.dumps(LASER))
    r = CliRunner().invoke(cli, ["briefing-add", str(project), str(briefing)])
    assert r.exit_code == 0, r.output
    assert ContextStore.load(project).context_digest()

    r = CliRunner().invoke(cli, ["run", str(project), "--adapter",
                                 "test_curation_pipeline:_Adapter",
                                 "--input", f"header={project / 'header.json'}"])
    assert r.exit_code == 0, r.output
    packets = list((project.parent / "phyb2-cli.curation").glob("*.json"))
    assert len(packets) == 1
    packet = load_packet(packets[0])
    assert packet["adapter"]["id"] == "test-reader"

    r = CliRunner().invoke(cli, ["check", str(project)])
    assert r.exit_code == 1  # not ok: the run left findings -- fail closed
    assert "unresolved" in r.output and "unacknowledged" in r.output

    r = CliRunner().invoke(cli, ["evidence", str(project)])
    assert r.exit_code == 0, r.output
    bundle = json.loads(r.output)
    assert bundle["context_digest"] == ContextStore.load(project).context_digest()
    assert bundle["packets"][0]["digest"] == packet_digest(packet)
