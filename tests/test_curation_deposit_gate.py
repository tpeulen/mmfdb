"""The deposit curation gate: opt-in, receipt-bound, fail-closed.

What matters: for a record whose policy demands curation context, nothing
leaves the machine while briefings are unacknowledged, contradicted, or run
against a stale briefing -- and while the semantic review is missing or stale.
Editing the briefing invalidates the installed semantic review even when no
exported byte changed, because the reviewer's evidence bundle now carries the
briefing digest.  Records that never opted in are completely unaffected.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from mmfdb.deposit import (GateError, ZenodoClient, blockers, build_package, reserve_doi,
                           scan, upload)
from mmfdb.deposit.record import DepositRecord
from mmfdb.deposit.semantic_review import (
    bundle_digest,
    current_report,
    evidence_bundle,
    install_report,
    require_semantic_review,
    scaffold,
)
from mmfdb.deposit.curation_gate import gate_findings, require_curation_context, required
from mmfdb.curation.adapter import Adapter, AdapterResult, fact
from mmfdb.curation.candidate import newest_packet
from mmfdb.curation.pipeline import run
from mmfdb.curation.scientific_context import ContextStore

META = {"title": "PhyB2 demo", "upload_type": "dataset", "description": "Demo record.",
        "creators": [{"name": "Peulen, Thomas-Otavio", "orcid": "0000-0002-1825-0097"}],
        "keywords": ["smFRET"], "access_right": "open", "license": "cc-by-4.0"}

LASER = {"entry_id": "laser-swap-655-640", "statement": "excitation is 640 nm after the swap",
         "source": {"kind": "owner", "by": "M. Okafor"},
         "applies_to": {"fields": ["excitation_nm"], "records": ["phyb2-record"]}}


@pytest.fixture()
def record(tmp_path: Path) -> Path:
    root = tmp_path / "records" / "phyb2-record"
    for rel, data in {
        "measurements/session-1/Split-0000.ht3": b"photons" * 100,
        "README.md": b"# phyb2 demo\n",
        "metadata.cif": b"data_phyb2\n",
    }.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    DepositRecord(folder=root, metadata=dict(META)).save()
    return root


class HeaderAdapter(Adapter):
    """A test adapter: reads the session header, applies the owner's laser
    correction from the briefing, and acknowledges it with a receipt."""

    id = "phyb2-header-reader"
    version = "1.0"
    correction_policy = {"excitation_nm": {"header_trusted": False}}

    def observe(self, ctx) -> AdapterResult:
        header = json.loads(ctx.inputs["header"].data)
        r = AdapterResult(adapter_id=self.id, adapter_version=self.version,
                          correction_policy=dict(self.correction_policy))
        r.observations.append({"field": "excitation_nm", "value": header["excitation_nm"],
                               "provenance": {"kind": "header", "source": "session header"}})
        applied = [e for e in ctx.store.effective()
                   if e["entry_id"] == "laser-swap-655-640"]
        if applied:
            r.selected_facts.append(fact("excitation_nm", applied[0]["statement"].split()[2],
                                         "corrected", "correction", "owner briefing",
                                         briefing_entry_ids=["laser-swap-655-640"]))
            r.effects["laser-swap-655-640"] = {
                "applied": True, "fields": ["excitation_nm"],
                "how": "selected excitation_nm from the briefing, not the header"}
            r.constraints.append("laser-swap-655-640")
        else:
            r.selected_facts.append(fact("excitation_nm", header["excitation_nm"],
                                         "verified", "header", "session header"))
        return r


class FakeZenodo:
    """Just enough of the deposition API, with the bucket in memory."""

    class R:
        def __init__(self, code, body=None):
            self.status_code = code
            self.content = b"" if body is None else b"1"
            self._b = body
            self.text = json.dumps(body)

        def json(self):
            return self._b

    def __init__(self):
        self.files, self.calls, self.id = {}, [], 7
        self.reserved = False

    def _dep(self):
        i = self.id
        meta = {"prereserve_doi": {"doi": f"10.5281/zenodo.{i}", "recid": i}} if self.reserved else {}
        return {"id": i, "state": "unsubmitted", "metadata": meta, "submitted": False,
                "doi": "", "links": {"bucket": f"https://z/bucket/{i}",
                                     "html": f"https://z/deposit/{i}",
                                     "latest_draft": f"https://z/api/deposit/depositions/{i}"}}

    def post(self, url, json=None, headers=None):
        self.calls.append(("POST", url))
        return self.R(201, self._dep())

    def put(self, url, data=None, json=None, headers=None):
        self.calls.append(("PUT", url))
        if "/bucket/" in url:
            self.files[url.rsplit("/", 1)[1]] = data.read()
        return self.R(201 if "/bucket/" in url else 200, self._dep())

    def get(self, url, headers=None, params=None):
        if url.endswith("/files"):
            return self.R(200, [{"filename": n, "checksum": hashlib.md5(b).hexdigest(),
                                 "filesize": len(b), "id": n} for n, b in self.files.items()])
        return self.R(200, self._dep())

    def delete(self, url, headers=None):
        self.files.pop(url.rsplit("/", 1)[1], None)
        return self.R(204)


def _approve_all(rec: DepositRecord) -> None:
    for i in rec.items:
        rec.approve(i.id, by="tester")


def _run_candidate(record: Path, header: bytes = b'{"excitation_nm": 655}') -> dict:
    return run(HeaderAdapter(), record, {"header": header}, by="tester")


def test_opt_in_is_explicit_and_merges_with_the_semantic_policy(record: Path):
    rec = scan(record)
    assert not required(rec) and gate_findings(rec) == []
    require_curation_context(rec, campaign="phyb2", by="tester")
    require_semantic_review(rec, campaign="phyb2", by="tester")
    rec.save()
    rec = DepositRecord.load(record)
    assert required(rec)
    assert rec.review_policy.get("semantic_review") == "required"  # both coexist
    assert rec.review_policy.get("campaign") == "phyb2"


def test_missing_context_blocks_readiness_and_transfer_without_any_network_call(record: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, record.parent / "zips")
    require_curation_context(rec, by="tester")
    rec.save()
    fake = FakeZenodo()
    b = blockers(rec)
    assert any("no candidate packet" in x for x in b)
    with pytest.raises(GateError):
        upload(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls == []  # no POST, no PUT: the gate speaks before the wire


def test_stale_context_blocks_even_after_a_formerly_clean_state(record: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, record.parent / "zips")
    store = ContextStore.load(record)
    store.add(dict(LASER))
    _run_candidate(record)
    require_curation_context(rec, by="tester")
    require_semantic_review(rec, by="tester")
    rec.save()
    report = scaffold(rec)
    report.update(verdict="PASS", findings=[],
                  reviewer={"role": "independent semantic reviewer", "kind": "llm",
                            "by": "independent-reviewer", "provider": "zai",
                            "model": "glm", "identity_verified": False},
                  independence={"producer_identity": "tester",
                                "assessment": "no producer/reviewer overlap", "verified": False})
    install_report(rec, report)
    rec.save()
    assert blockers(rec) == []
    # ... now the owner revises the briefing: same exported bytes, void review
    first = store.latest("laser-swap-655-640")
    store.add(LASER | {"statement": "640 nm, double-checked against the logbook",
                       "supersedes": first["digest"]})
    rec = DepositRecord.load(record)
    assert current_report(rec) is None  # the report no longer matches the bundle
    assert any("stale" in x for x in gate_findings(rec))
    b = blockers(rec)
    assert any("stale" in x for x in b)
    fake = FakeZenodo()
    with pytest.raises(GateError):
        upload(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls == []


def test_a_full_clean_cycle_uploads_and_the_bundle_carries_the_briefing_digest(record: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, record.parent / "zips")
    ContextStore.load(record).add(dict(LASER))
    packet = _run_candidate(record)
    assert packet["stage"] == "semantic_review_required"
    require_curation_context(rec, by="tester")
    require_semantic_review(rec, by="tester")
    rec.save()
    bundle = evidence_bundle(rec)
    assert "curation_context_digest" in bundle
    assert bundle["curation_context_digest"] == ContextStore.load(record).context_digest()
    report = scaffold(rec)
    report.update(verdict="PASS", findings=[],
                  reviewer={"role": "independent semantic reviewer", "kind": "llm",
                            "by": "independent-reviewer", "provider": "zai",
                            "model": "glm", "identity_verified": False},
                  independence={"producer_identity": "tester",
                                "assessment": "no producer/reviewer overlap", "verified": False})
    install_report(rec, report)
    rec.save()
    assert blockers(rec) == []  # owner approvals + clean packet + current PASS
    fake = FakeZenodo()
    remote = upload(rec, ZenodoClient(token="t", session=fake))
    assert remote["deposition_id"] and fake.calls  # the wire only after every gate


def test_an_unacknowledged_briefing_blocks_and_a_pass_never_replaces_the_owner(record: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, record.parent / "zips")
    ContextStore.load(record).add(dict(LASER))
    # an adapter that reads the header but never acknowledges the briefing
    class Mute(HeaderAdapter):
        def observe(self, ctx):
            r = AdapterResult(adapter_id=self.id, adapter_version=self.version,
                              correction_policy=dict(self.correction_policy))
            header = json.loads(ctx.inputs["header"].data)
            r.selected_facts.append(fact("excitation_nm", header["excitation_nm"],
                                         "verified", "header", "session header"))
            return r

    packet = run(Mute(), record, {"header": b'{"excitation_nm": 655}'}, by="tester")
    assert packet["unresolved_fields"]  # the header-only value was demoted
    require_curation_context(rec, by="tester")
    rec.save()
    b = blockers(rec)
    assert any("unacknowledged" in x for x in b)
    assert any("unresolved" in x for x in b)
    fake = FakeZenodo()
    with pytest.raises(GateError):
        upload(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls == []


def test_records_without_the_policy_are_untouched_by_curation_state(record: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, record.parent / "zips")
    rec.save()
    before = blockers(rec)
    keys_before = set(evidence_bundle(rec))
    # curation state exists but the record never opted in
    ContextStore.load(record).add(dict(LASER))
    _run_candidate(record)
    rec = DepositRecord.load(record)
    assert gate_findings(rec) == [] and blockers(rec) == before
    assert "curation_context_digest" not in evidence_bundle(rec)
    assert set(evidence_bundle(rec)) == keys_before
    fake = FakeZenodo()
    upload(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls  # the generic path works exactly as before
    # ... and bundle_digest is stable for unchanged bytes (the canonicalization
    # is the semantic review's, not a new scheme)
    assert bundle_digest(rec) == bundle_digest(DepositRecord.load(record))


def test_reserve_doi_respects_the_curation_gate(record: Path):
    """Reserving a DOI POSTs/PUTs to Zenodo, so a record without a clean
    curation context must be stopped before the wire -- like upload, publish
    and the metadata swap (docs/curation.md: curation findings block DOI
    reservation)."""
    from mmfdb.deposit.record import METADATA_ITEM

    rec = scan(record)
    _approve_all(rec)
    require_curation_context(rec, by="tester")
    rec.save()
    meta_item = next(i for i in rec.items if i.id == METADATA_ITEM)
    assert meta_item.status == "approved" and not meta_item.errors
    fake = FakeZenodo()
    with pytest.raises(GateError, match="curation"):
        reserve_doi(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls == []  # no POST, no PUT: the gate speaks before the wire
