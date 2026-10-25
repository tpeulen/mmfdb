"""The semantic review gate: opt-in per record, digest-bound, fails closed.

What matters: nothing leaves the machine for a record whose policy demands a
semantic review unless an INDEPENDENT review of the exact exported artifacts
(readme as rendered, CIF, origins, manifest, Zenodo metadata) is installed,
current, and passing -- while a passing report never clears anything by
itself (owner approvals, machine checks and the publish approval stand), the
reports stay private (never shipped), and no code path can generate a PASS.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from mmfdb.deposit import (
    DepositRecord,
    GateError,
    ZenodoClient,
    blockers,
    build_package,
    publish,
)
from mmfdb.deposit.record import scan
from mmfdb.deposit.semantic_review import (
    LIMITATIONS,
    REPORT_SCHEMA,
    bundle_digest,
    current_report,
    effective_verdict,
    evidence_bundle,
    gate_findings,
    install_report,
    report_path,
    require_semantic_review,
    required,
    scaffold,
)
from mmfdb.deposit.zenodo import (expected_files, metadata_plan, record_status, reserve_doi,
                                  upload, upload_metadata)

META = {"title": "T4L demo", "upload_type": "dataset", "description": "Demo record.",
        "creators": [{"name": "Peulen, Thomas-Otavio", "orcid": "0000-0002-1825-0097"}],
        "keywords": ["smFRET"], "access_right": "open", "license": "cc-by-4.0"}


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

    def _meta(self, json_):
        if json_ and (json_.get("metadata") or {}).get("prereserve_doi"):
            self.reserved = True

    def post(self, url, json=None, headers=None):
        self.calls.append(("POST", url, json))
        self._meta(json)
        return self.R(201, self._dep())

    def put(self, url, data=None, json=None, headers=None):
        self.calls.append(("PUT", url, json))
        self._meta(json)
        if "/bucket/" in url:
            body = data.read()
            self.files[url.rsplit("/", 1)[1]] = body
            return self.R(201, {"key": url.rsplit("/", 1)[1]})
        return self.R(200, self._dep())

    def get(self, url, headers=None, params=None):
        if url.endswith("/files"):
            return self.R(200, [{"filename": n, "checksum": hashlib.md5(b).hexdigest(),
                                 "filesize": len(b), "id": n} for n, b in self.files.items()])
        return self.R(200, self._dep())

    def delete(self, url, headers=None):
        self.files.pop(url.rsplit("/", 1)[1], None)
        return self.R(204)


@pytest.fixture()
def record(tmp_path: Path) -> Path:
    root = tmp_path / "records" / "t4l-demo"
    for rel, data in {
        "measurements/2014-08-12_7.5M-urea/Split-0000.ht3": b"photons" * 100,
        "measurements/2014-08-12_7.5M-urea/2014-08-12_7.5M-urea.mmfdb.pto": b"pto",
        "calibrations/2014-08-12_pq-hydraharp/h2o-scatter-irf/Split_irf-0000.ht3": b"irf",
        "README.md": "# demo\n\n```mermaid\ngraph TD\n    R[Record] --> M[measurements/]\n```\n".encode(),
        "metadata.cif": b"data_demo\n",
        "origins.json": b'{"original_locations": {}}\n',
        "manifest_sha256.csv": b"sha256  ./README.md\n",
    }.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    DepositRecord(folder=root, metadata=dict(META)).save()
    return root


def _load(record: Path) -> DepositRecord:
    return DepositRecord.load(record)


def _approve_all(rec: DepositRecord) -> None:
    for i in rec.items:
        rec.approve(i.id, by="owner")


def _approve_and_package(record: Path, tmp_path: Path) -> DepositRecord:
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    rec.save()
    return rec


def _filled(scaffold_: dict, verdict="PASS", findings=None, reviewer=None,
            assessment="reviewed independently of the producer") -> dict:
    s = dict(scaffold_)
    s["verdict"] = verdict
    s["findings"] = findings if findings is not None else [
        {"severity": "info", "source": "README.md",
         "evidence": "sample descriptions state the probes",
         "summary": "descriptions match the recorded chemistry"}]
    rv = dict(s["reviewer"])
    rv.update(reviewer or {})
    rv["role"] = rv.get("role") or "independent semantic reviewer"
    rv["kind"] = rv.get("kind") or "llm"
    rv["by"] = rv.get("by") or "HQ reviewer"
    rv["identity_verified"] = rv.get("identity_verified", False)
    s["reviewer"] = rv
    s["independence"] = {"producer_identity": "deploy-worker", "assessment": assessment,
                         "verified": False}
    return s


# -- backwards compatibility -----------------------------------------------------

def test_without_a_policy_the_generic_gates_apply(record: Path, tmp_path: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    assert not required(rec)
    assert blockers(rec) == []
    assert gate_findings(rec) == []
    fake = FakeZenodo()
    upload(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls  # unaffected: no policy, no report needed
    assert record_status(rec)["semantic_review"] == "n/a"


def test_the_policy_is_explicit_persisted_and_undroppable(record: Path, tmp_path: Path):
    rec = scan(record)
    require_semantic_review(rec, campaign="T4L", by="owner", note="paused until HQ review")
    rec.save()
    rec2 = _load(record)
    assert required(rec2) and rec2.review_policy["campaign"] == "T4L"
    assert not hasattr(require_semantic_review, "__wrapped__")


# -- fails closed: missing / stale / negative ------------------------------------

def test_upload_is_refused_without_a_report_and_sends_nothing(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    fake = FakeZenodo()
    with pytest.raises(GateError, match="semantic review.*missing"):
        upload(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls == []  # nothing left the machine


def test_the_metadata_swap_and_the_doi_reservation_are_gated_too(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    fake = FakeZenodo()
    plan = metadata_plan(rec, "sandbox.zenodo.org")
    assert plan["refused"] and "semantic review" in plan["refused"][0]
    with pytest.raises(GateError, match="semantic review"):
        upload_metadata(rec, ZenodoClient(token="t", session=fake))
    with pytest.raises(GateError, match="semantic review"):
        reserve_doi(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls == []


def test_the_sandbox_is_enforced_like_production(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    fake = FakeZenodo()
    client = ZenodoClient(token="t", base="https://sandbox.zenodo.org/api", session=fake)
    with pytest.raises(GateError, match="semantic review"):
        upload(rec, client)
    assert fake.calls == []  # the T4L sandbox pause is the same gate


def test_an_empty_scaffold_is_not_a_review(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    s = scaffold(rec)
    assert s["verdict"] is None and s["findings"] == []
    with pytest.raises(ValueError, match="not a review|verdict"):
        install_report(rec, s)
    with pytest.raises(GateError, match="missing"):
        upload(rec, ZenodoClient(token="t", session=FakeZenodo()))


def test_a_malformed_report_sidecar_fails_closed(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    report_path(rec).write_text("{not json")
    assert any("unreadable" in b for b in blockers(rec))
    with pytest.raises(GateError, match="unreadable"):
        upload(rec, ZenodoClient(token="t", session=FakeZenodo()))


# -- a current PASS opens the gate (and only that gate) ---------------------------

def test_a_current_pass_report_lets_the_upload_through(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    install_report(rec, _filled(scaffold(rec)))
    assert gate_findings(rec) == []
    fake = FakeZenodo()
    upload(rec, ZenodoClient(token="t", session=fake))
    assert fake.files  # the package actually went out
    assert record_status(rec)["semantic_review"] == "current PASS"


def test_a_block_report_blocks_and_names_the_finding(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    install_report(rec, _filled(scaffold(rec), verdict="BLOCK", findings=[
        {"severity": "major", "source": "README.md",
         "evidence": "'standard KH preparation'",
         "summary": "undefined preparation shorthand in the public README"}]))
    fake = FakeZenodo()
    with pytest.raises(GateError, match="BLOCKED by the review.*preparation shorthand"):
        upload(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls == []
    assert record_status(rec)["semantic_review"] == "current BLOCK"


def test_a_pass_with_major_findings_cannot_install_and_never_clears(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    s = _filled(scaffold(rec), verdict="PASS", findings=[
        {"severity": "major", "source": "metadata.cif", "evidence": "pH 8.0 invented",
         "summary": "an unsupported pH"}])
    with pytest.raises(ValueError, match="PASS while carrying"):
        install_report(rec, s)
    # hand-placed in the sidecar anyway: the gate still blocks
    report_path(rec).write_text(json.dumps({"schema": REPORT_SCHEMA, "record": rec.name,
                                            "reports": [dict(s, installed_at="x")]}))
    assert effective_verdict(current_report(rec)) == "BLOCK"
    assert blockers(rec)


def test_a_pass_never_overrides_the_owner_or_the_machine(record: Path, tmp_path: Path):
    rec = scan(record)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    require_semantic_review(rec, campaign="T4L")
    install_report(rec, _filled(scaffold(rec)))
    b = blockers(rec)
    assert any("pending" in b_ for b_ in b) and not any("semantic" in b_ for b_ in b)
    # the semantic gate is satisfied; the OWNER is not: still blocked
    with pytest.raises(GateError, match="pending"):
        upload(rec, ZenodoClient(token="t", session=FakeZenodo()))
    # machine checks stay mandatory: a nonconformant CIF blocks what a PASS says
    _approve_all(rec)
    (record / "metadata.cif").write_bytes(b"data_broken _unknown_tag ?\n")
    rec = scan(record)
    _approve_all(rec)
    assert any("error" in b_ for b_ in blockers(rec))


def test_a_publish_approval_is_still_needed_after_a_pass(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    install_report(rec, _filled(scaffold(rec)))
    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    upload(rec, client)
    with pytest.raises(GateError, match="publishing not approved"):
        from mmfdb.deposit import publish

        publish(rec, client)


# -- digest binding: any byte change voids the report ------------------------------

def test_any_metadata_byte_change_voids_the_report(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    install_report(rec, _filled(scaffold(rec)))
    original = (record / "README.md").read_bytes()
    # the RENDERED external readme is reviewed: a mermaid edit changes its render too
    (record / "README.md").write_bytes(original.replace(b"# demo", b"# demo!"))
    b = blockers(rec)
    assert any("stale" in b_ for b_ in b)
    with pytest.raises(GateError, match="stale"):
        upload(rec, ZenodoClient(token="t", session=FakeZenodo()))
    (record / "README.md").write_bytes(original)  # same bytes: current again
    assert blockers(rec) == []


def test_editing_the_zenodo_metadata_voids_the_report(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    install_report(rec, _filled(scaffold(rec)))
    rec.metadata["description"] = "Edited after the review."
    from mmfdb.deposit.record import refresh_metadata_item

    refresh_metadata_item(rec)
    assert any("stale" in b for b in blockers(rec))


def test_a_raw_data_change_voids_the_report(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    rec.save()
    install_report(rec, _filled(scaffold(rec)))
    (record / "measurements/2014-08-12_7.5M-urea/Split-0000.ht3").write_bytes(b"changed")
    rec = scan(record)  # the workflow re-scans; the change surfaces here
    stored = json.loads(report_path(rec).read_text())["reports"][0]
    assert evidence_bundle(rec)["archive_items_digest"] != \
        stored["evidence_bundle"]["archive_items_digest"]
    assert any("stale" in b for b in blockers(rec))  # voided report...
    assert any("changed since approval" in b for b in blockers(rec))  # ...and voided owner review


def test_the_stale_message_names_both_digests(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    install_report(rec, _filled(scaffold(rec)))
    old = bundle_digest(rec)
    (record / "origins.json").write_bytes(b'{"original_locations": {"x": 1}}\n')
    line = next(b for b in blockers(rec) if "stale" in b)
    assert old[:12] in line and bundle_digest(rec)[:12] in line


def test_install_refuses_a_report_bound_to_other_bytes(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    s = scaffold(rec)
    (record / "README.md").write_text("# changed after the scaffold\n")
    rec = scan(record)
    _approve_all(rec)
    with pytest.raises(ValueError, match="other bytes"):
        install_report(rec, s)


# -- private sidecars ---------------------------------------------------------------

def test_reports_stay_private_and_are_never_shipped(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    install_report(rec, _filled(scaffold(rec)))
    rp = report_path(rec)
    assert rp.is_file() and rp.parent == record.parent
    shipped = expected_files(rec)
    assert all(not n.startswith(".") for n in shipped)
    assert "README.md" in shipped  # the record folder's readme IS shipped (as sidecar)
    assert not any(".semantic-review" in n or ".deposit" in n for n in shipped)
    from mmfdb.deposit.zenodo import upload_plan

    assert all(".semantic-review" not in o["file"] and ".deposit" not in o["file"]
               for o in upload_plan(rec)["ops"])


# -- identity claims are stored, never verified --------------------------------------

def test_identity_claims_are_stored_but_never_trusted(record: Path, tmp_path: Path):
    rec = _approve_and_package(record, tmp_path)
    require_semantic_review(rec, campaign="T4L")
    s = _filled(scaffold(rec), reviewer={"provider": "some-provider", "model": "some-model"})
    install_report(rec, s)
    stored = current_report(rec)
    assert stored["reviewer"]["provider"] == "some-provider"  # recorded as claimed
    assert stored["reviewer"]["identity_verified"] is False
    assert gate_findings(rec) == []  # the gate does not interpret the claim
    # a report CLAIMING verification is refused: that guarantee cannot exist here
    bad = _filled(scaffold(rec), reviewer={"identity_verified": True})
    with pytest.raises(ValueError, match="identity_verified"):
        install_report(rec, bad)
    # the limitations travel with every report, scaffold included
    assert scaffold(rec)["limitations"] == list(LIMITATIONS)
    assert any("cryptographic" in lim for lim in LIMITATIONS)


# -- status surface --------------------------------------------------------------------

def test_record_status_tracks_the_semantic_state(record: Path, tmp_path: Path):
    rec = scan(record)
    assert record_status(rec)["semantic_review"] == "n/a"
    require_semantic_review(rec, campaign="T4L")
    rec.save()
    rec = _load(record)
    assert record_status(rec)["semantic_review"] == "missing"
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    install_report(rec, _filled(scaffold(rec)))
    assert record_status(rec)["semantic_review"] == "current PASS"
    (record / "metadata.cif").write_bytes(b"data_demo\n# changed\n")
    assert record_status(_load(record))["semantic_review"] == "stale"


# -- the CLI end to end -----------------------------------------------------------------

def test_the_cli_sets_the_policy_scaffolds_installs_and_gates(
        record: Path, tmp_path: Path, monkeypatch):
    from click.testing import CliRunner

    from mmfdb.deposit.__main__ import cli

    monkeypatch.setenv("MMFDB_REVIEWER", "owner")
    runner = CliRunner()
    r = runner.invoke(cli, ["review-policy", str(record), "--require-semantic",
                            "--campaign", "T4L", "--note", "paused until HQ review"])
    assert r.exit_code == 0, r.output
    assert "T4L" in r.output and "missing" in r.output

    rec = _approve_and_package(record, tmp_path)

    # the CLI upload refuses with an understandable, generic blocker line
    r = runner.invoke(cli, ["upload", str(record), "--sandbox"])
    assert r.exit_code == 1 and "semantic review" in r.output and "missing" in r.output

    scaffold_path = tmp_path / "review.json"
    r = runner.invoke(cli, ["review-report", str(record), "--scaffold", "--out",
                            str(scaffold_path)])
    assert r.exit_code == 0, r.output
    s = json.loads(scaffold_path.read_text())
    assert s["verdict"] is None
    filled = _filled(s)
    scaffold_path.write_text(json.dumps(filled, indent=2))
    r = runner.invoke(cli, ["review-report", str(record), "--install", str(scaffold_path)])
    assert r.exit_code == 0, r.output

    fake_holder = {}
    real_client = ZenodoClient

    class OfflineClient(real_client):
        def __init__(self, *a, **kw):
            kw["session"] = kw.get("session") or FakeZenodo()
            kw["token"] = kw.get("token", "t")
            super().__init__(*a, **kw)
            fake_holder["fake"] = self.s

    monkeypatch.setattr("mmfdb.deposit.__main__.ZenodoClient", OfflineClient)
    r = runner.invoke(cli, ["upload", str(record), "--sandbox", "--dry-run"])
    assert r.exit_code == 0, r.output
    assert "would new" in r.output
    r = runner.invoke(cli, ["upload", str(record), "--sandbox"])
    assert r.exit_code == 0, r.output
    assert fake_holder["fake"].calls, "the gated upload should reach the (fake) remote"
