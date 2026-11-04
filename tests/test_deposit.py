"""The deposition path: scan -> review -> package -> draft upload -> publish.

What matters is the gate: nothing reaches the repository that a person has
not approved at its current content, and publishing needs an approval of the
exact package that sits in the draft.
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
    compare,
    items_digest,
    publish,
    scan,
    upload,
)


@pytest.fixture()
def record(tmp_path: Path) -> Path:
    root = tmp_path / "records" / "t4l-demo"
    for rel, data in {
        "measurements/2014-08-12_7.5M-urea/Split-0000.ht3": b"photons" * 100,
        "measurements/2014-08-12_7.5M-urea/2014-08-12_7.5M-urea.mmfdb.pto": b"pto",
        "calibrations/2014-08-12_pq-hydraharp/h2o-scatter-irf/Split_irf-0000.ht3": b"irf",
        "calibrations/2014-08-12_pq-hydraharp/rho110/Split_rho110-0000.ht3": b"rh",
        "README.md": ("# demo\n\n```mermaid\ngraph TD\n"
                     '    R[Record] --> M[measurements/]\n'
                     "    R --> C[calibrations/]\n"
                     '    M0["2014-08-12_7.5M-urea<br/>1 raw files"]\n'
                     "    M --> M0\n"
                     "    M0 -.calibrated by.-> C_hh\n"
                     '    C --> C_hh["2014-08-12_pq-hydraharp · h2o-scatter-irf · rho110"]\n'
                     "```\n").encode(),
        "metadata.cif": b"data_demo\n",
    }.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    DepositRecord(folder=root, metadata=dict(META)).save()
    return root


#: A complete deposition: the Zenodo metadata is a reviewed, checked item too.
META = {"title": "T4L demo", "upload_type": "dataset", "description": "Demo record.",
        "creators": [{"name": "Peulen, Thomas-Otavio", "orcid": "0000-0002-1825-0097"}],
        "keywords": ["smFRET"], "access_right": "open", "license": "cc-by-4.0"}


def _approve_all(rec: DepositRecord) -> None:
    for i in rec.items:
        rec.approve(i.id, by="tester")


def test_scan_finds_measurement_calibration_and_metadata_items(record: Path):
    rec = scan(record)
    roles = {i.id: (i.role, i.group) for i in rec.items}
    assert roles["measurements/2014-08-12_7.5M-urea"] == ("measurement", "")
    assert roles["calibrations/2014-08-12_pq-hydraharp/h2o-scatter-irf"] == (
        "calibration", "2014-08-12_pq-hydraharp")
    assert roles["README.md"][0] == "metadata"
    assert rec.counts() == {"pending": len(rec.items), "approved": 0, "rejected": 0}
    # the review lives beside the folder, so it is not packed with the data
    assert rec.save() == record.parent / "t4l-demo.deposit.json"


def test_stray_files_become_an_item_of_their_own(record: Path):
    (record / "notes.txt").write_text("x")
    rec = scan(record)
    assert rec.item("(unassigned files)").files == 1


def test_an_approval_is_void_once_the_content_changes(record: Path):
    rec = scan(record)
    rec.approve("calibrations/2014-08-12_pq-hydraharp/rho110", by="tester")
    rec.save()
    (record / "calibrations/2014-08-12_pq-hydraharp/rho110/extra.ht3").write_bytes(b"new")
    rec = scan(record)
    it = rec.item("calibrations/2014-08-12_pq-hydraharp/rho110")
    assert it.review.status == "approved" and it.status == "pending"
    assert any("changed since approval" in b for b in blockers(rec))


def test_flags_and_origins_come_from_the_describer(record: Path):
    def describe(item_id):
        if item_id.endswith("h2o-scatter-irf"):
            return {"origin": "server:/irf", "flags": ["role inferred from the analysis Info"]}
        return {}

    rec = scan(record, describe=describe)
    it = rec.item("calibrations/2014-08-12_pq-hydraharp/h2o-scatter-irf")
    assert it.origin == "server:/irf" and it.flags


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
        self.files, self.published, self.calls, self.id = {}, False, [], 7
        self.reserved = False

    def _dep(self):
        i = self.id
        meta = {"prereserve_doi": {"doi": f"10.5281/zenodo.{i}", "recid": i}} if self.reserved else {}
        return {"id": i, "state": "done" if self.published else "unsubmitted", "metadata": meta,
                "submitted": self.published, "doi": f"10.5281/zenodo.{i}" if self.published else "",
                "links": {"bucket": f"https://z/bucket/{i}", "html": f"https://z/deposit/{i}",
                          "latest_draft": f"https://z/api/deposit/depositions/{i}"}}

    def _meta(self, json):
        if json and (json.get("metadata") or {}).get("prereserve_doi"):
            self.reserved = True

    def post(self, url, json=None, headers=None):
        self.calls.append(("POST", url, json))
        self._meta(json)
        if url.endswith("/actions/publish"):
            self.published = True
        if url.endswith("/actions/newversion"):
            # the new version is a draft that starts with the published version's files
            self.id, self.published, self.reserved = self.id + 1, False, False
        return self.R(201, self._dep())

    def put(self, url, data=None, json=None, headers=None):
        self.calls.append(("PUT", url))
        self._meta(json)
        if "/bucket/" in url:
            assert headers["Content-Type"] == "application/octet-stream"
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


def test_upload_is_refused_until_every_item_is_approved(record: Path, tmp_path: Path):
    rec = scan(record)
    build_package(rec, tmp_path / "zips")
    fake = FakeZenodo()
    with pytest.raises(GateError, match="pending"):
        upload(rec, ZenodoClient(token="t", session=fake))
    assert fake.calls == []  # nothing left the machine


def test_full_path_to_a_published_record(record: Path, tmp_path: Path):
    rec = scan(record)
    _approve_all(rec)
    zp = build_package(rec, tmp_path / "zips")
    assert zp.name == "t4l-demo.zip" and blockers(rec) == []
    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    upload(rec, client)
    assert fake.calls[0][2]["metadata"]["title"] == "T4L demo"
    assert compare(rec) == []
    assert fake.files["t4l-demo.zip"] == zp.read_bytes()
    with pytest.raises(GateError, match="publishing not approved"):
        publish(rec, client)
    rec.approve_publish(by="tester")
    publish(rec, client)
    assert _prod(rec)["doi"] == "10.5281/zenodo.7"


def test_a_rebuilt_package_needs_a_new_publish_approval(record: Path, tmp_path: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    upload(rec, ZenodoClient(token="t", session=FakeZenodo()))
    rec.approve_publish(by="tester")
    (record / "README.md").write_text("# changed\n")
    rec = scan(record)
    assert any("README.md" in b for b in blockers(rec, for_publish=True))


def test_a_package_built_before_an_item_changed_blocks(record: Path, tmp_path: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    rec.save()
    (record / "metadata.cif").write_text("data_changed\n")
    rec = scan(record)
    rec.approve("metadata.cif", by="tester")
    assert "package predates the current item content (rebuild it)" in blockers(rec)


def test_the_token_comes_from_the_keychain_before_the_environment(monkeypatch):
    from mmfdb.deposit import credentials

    vault = {}
    monkeypatch.setattr(credentials, "_KNOWN", {})
    monkeypatch.setattr(credentials._store, "store_session_token",
                        lambda h, p, u, t: vault.__setitem__((h, u), t) or True)
    monkeypatch.setattr(credentials._store, "load_session_token",
                        lambda h, p, u: vault.get((h, u)))
    monkeypatch.setattr(credentials._store, "delete_session_token",
                        lambda h, p, u: vault.pop((h, u), None) is not None)
    monkeypatch.setenv("ZENODO_SANDBOX_TOKEN", "from-env")
    base = "https://sandbox.zenodo.org/api"
    assert credentials.load_token(base) == ("from-env", "environment")
    assert credentials.store_token(base, " stored \n")
    assert credentials.load_token(base) == ("stored", "keychain")
    # one token per host: production reads ZENODO_TOKEN, not the sandbox variable
    monkeypatch.setenv("ZENODO_TOKEN", "from-env")
    assert credentials.load_token("https://zenodo.org/api") == ("from-env", "environment")
    assert ZenodoClient(base=base, session=FakeZenodo()).token == "stored"
    credentials.delete_token(base)
    monkeypatch.delenv("ZENODO_TOKEN", raising=False)
    monkeypatch.delenv("ZENODO_SANDBOX_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="no Zenodo token"):
        ZenodoClient(base=base, session=FakeZenodo())


def test_showing_the_token_source_never_reads_the_os_store(monkeypatch):
    """A GUI asks ``known_token`` every frame; only ``load_token`` may launch the keychain."""
    from mmfdb.deposit import credentials

    reads = []
    vault = {}

    def load(h, p, u):
        reads.append(h)
        return vault.get((h, u))

    monkeypatch.setattr(credentials, "_KNOWN", {})
    monkeypatch.setattr(credentials._store, "load_session_token", load)
    monkeypatch.setattr(credentials._store, "store_session_token",
                        lambda h, p, u, t: vault.__setitem__((h, u), t) or True)
    monkeypatch.setattr(credentials._store, "delete_session_token",
                        lambda h, p, u: vault.pop((h, u), None) is not None or True)
    monkeypatch.delenv("ZENODO_TOKEN", raising=False)
    monkeypatch.delenv("ZENODO_SANDBOX_TOKEN", raising=False)
    base = "https://sandbox.zenodo.org/api"
    vault[("zenodo-sandbox.zenodo.org", "deposit")] = "kept"
    for _ in range(100):
        assert credentials.known_token(base) == ("", credentials.UNCHECKED)
    assert reads == []
    monkeypatch.setenv("ZENODO_SANDBOX_TOKEN", "from-env")
    assert credentials.known_token(base) == ("from-env", "environment")
    assert reads == []
    # the first real need reads the store once; afterwards the answer is known
    assert credentials.load_token(base) == ("kept", "keychain")
    assert credentials.known_token(base) == ("kept", "keychain")
    assert len(reads) == 1
    credentials.delete_token(base)
    assert credentials.known_token(base) == ("from-env", "environment")
    monkeypatch.delenv("ZENODO_TOKEN", raising=False)
    monkeypatch.delenv("ZENODO_SANDBOX_TOKEN", raising=False)
    assert credentials.known_token(base) == ("", "")
    credentials.store_token(base, "new")
    assert credentials.known_token(base) == ("new", "keychain")
    assert len(reads) == 1


def test_browsing_the_record_in_a_file_manager_changes_nothing(record: Path, tmp_path: Path):
    rec = scan(record)
    _approve_all(rec)
    rec.save()
    for junk in (".DS_Store", "measurements/.DS_Store",
                 "calibrations/2014-08-12_pq-hydraharp/rho110/._Split_rho110-0000.ht3"):
        (record / junk).write_bytes(b"finder")
    rec = scan(record)
    assert all(i.status == "approved" for i in rec.items)
    assert "(unassigned files)" not in [i.id for i in rec.items]
    import zipfile

    names = zipfile.ZipFile(build_package(rec, tmp_path / "zips")).namelist()
    assert not [n for n in names if ".DS_Store" in n or "/._" in n]


def test_a_nonconformant_metadata_cif_blocks_even_when_approved(record: Path, tmp_path: Path):
    (record / "metadata.cif").write_text("data_x\n_flr_instrument.id one\n")
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    errs = rec.item("metadata.cif").errors
    assert errs and "type" in errs[0]
    assert any("metadata.cif" in b and "error" in b for b in blockers(rec))


def test_only_the_reviewed_metadata_is_uploaded(record: Path, tmp_path: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    with pytest.raises(GateError, match="reviewed metadata"):
        upload(rec, ZenodoClient(token="t", session=FakeZenodo()), metadata={"title": "other"})


def test_editing_the_metadata_voids_its_approval_not_the_package(record: Path, tmp_path: Path):
    from mmfdb.deposit.record import METADATA_ITEM

    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    rec.save()
    meta = {**rec.metadata, "title": "T4L demo, corrected"}
    rec = scan(record, metadata=meta)
    assert blockers(rec) == [f"{METADATA_ITEM}: changed since approval"]


def test_incomplete_metadata_blocks_whatever_the_review_says(record: Path, tmp_path: Path):
    from mmfdb.deposit.record import METADATA_ITEM

    rec = scan(record, metadata={"title": "x", "creators": [{"name": "Thomas Peulen"}]})
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    errors = rec.item(METADATA_ITEM).errors
    assert "description is empty" in errors
    assert any("'Family, Given'" in e for e in errors)
    assert blockers(rec) and blockers(rec)[0].startswith(METADATA_ITEM)


def test_a_record_made_by_hand(tmp_path: Path):
    """new -> add data -> metadata -> scan: the path without a build script."""
    from mmfdb.deposit.compose import add_data, new_record, zenodo_problems
    from mmfdb.deposit.record import METADATA_ITEM

    src = tmp_path / "src"
    (src / "run1").mkdir(parents=True)
    (src / "run1" / "a.ht3").write_bytes(b"photons")
    (src / "run1" / ".DS_Store").write_bytes(b"x")
    (src / "irf.ht3").write_bytes(b"irf")
    root = tmp_path / "records"
    root.mkdir()
    with pytest.raises(ValueError, match="record name"):
        new_record(root, "My Record")
    rec = new_record(root, "demo-by-hand", title="Demo")
    assert zenodo_problems(rec.metadata)  # the template is not yet a deposition

    r = add_data(rec, [src / "run1"], "measurement", "2014-08-12_0M-urea")
    assert r == {"item": "measurements/2014-08-12_0M-urea", "linked": 1, "copied": 0,
                 "present": 0}
    placed = rec.folder / "measurements/2014-08-12_0M-urea/run1/a.ht3"
    assert placed.stat().st_ino == (src / "run1" / "a.ht3").stat().st_ino  # no second copy
    assert not (placed.parent / ".DS_Store").exists()
    with pytest.raises(ValueError, match="group"):
        add_data(rec, [src / "irf.ht3"], "calibration", "irf")
    add_data(rec, [src / "irf.ht3"], "calibration", "irf", group="2014-08-12_hydraharp")
    assert add_data(rec, [src / "irf.ht3"], "calibration", "irf",
                    group="2014-08-12_hydraharp")["present"] == 1  # adding twice is harmless
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "irf.ht3").write_bytes(b"different")
    with pytest.raises(FileExistsError):
        add_data(rec, [tmp_path / "other" / "irf.ht3"], "calibration", "irf",
                 group="2014-08-12_hydraharp")

    rec.metadata.update(META)
    rec = scan(rec.folder, metadata=rec.metadata)
    ids = {i.id: i for i in rec.items}
    assert set(ids) == {"measurements/2014-08-12_0M-urea",
                        "calibrations/2014-08-12_hydraharp/irf", METADATA_ITEM}
    assert ids["measurements/2014-08-12_0M-urea"].origin == str(src / "run1")
    assert ids[METADATA_ITEM].errors == []


def test_a_measurement_names_its_calibrations_from_its_container(record: Path):
    """The container's _mmfdb_calibration links say which calibrations a measurement uses."""
    tttrlib = pytest.importorskip("tttrlib")
    meas = record / "measurements/2014-08-12_7.5M-urea"
    pto = meas / "2014-08-12_7.5M-urea.mmfdb.pto"
    pto.unlink()
    f = tttrlib.PtoFile()
    assert f.create(str(pto), "m")
    tag = tttrlib.PtoTag()
    tag.name, tag.type, tag.target = "_mmfdb_calibration.0.path", tttrlib.PtoType_Text, 0
    tag.text = "../../calibrations/2014-08-12_pq-hydraharp/h2o-scatter-irf"
    f.add_tag(tag)
    assert f.commit()
    f.close()
    rec = scan(record)
    assert rec.item("measurements/2014-08-12_7.5M-urea").uses == [
        "calibrations/2014-08-12_pq-hydraharp/h2o-scatter-irf"]
    rec.save()
    again = DepositRecord.load(record)
    assert again.item("measurements/2014-08-12_7.5M-urea").uses == [
        "calibrations/2014-08-12_pq-hydraharp/h2o-scatter-irf"]


def test_without_links_the_describer_says_what_a_measurement_uses(record: Path):
    uses = ["calibrations/2014-08-12_pq-hydraharp/rho110"]
    rec = scan(record, describe=lambda i: {"uses": uses} if i.startswith("measurements/") else {})
    assert rec.item("measurements/2014-08-12_7.5M-urea").uses == uses



def _prod(rec):
    """The production host's view of a record's remote state (the FakeZenodo
    tests build clients on the production base)."""
    return rec.remote["hosts"]["zenodo.org"]


def _cleared(record: Path, tmp_path: Path):
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    return rec


def _change(rec, record: Path, tmp_path: Path, text: bytes):
    (record / "README.md").write_bytes(text)
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    return rec


def test_an_upload_updates_the_draft_and_is_tracked(record: Path, tmp_path: Path):
    from mmfdb.deposit import upload_kind

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = _cleared(record, tmp_path)
    assert upload_kind(rec) == "new"
    upload(rec, client)
    # the external README carries the layout as an ASCII tree, not mermaid
    readme = fake.files["README.md"].decode()
    assert "```mermaid" not in readme and "├──" in readme
    rec.save()
    assert upload_kind(rec) == "current"
    with pytest.raises(GateError, match="already holds"):
        upload(rec, client)
    rec = _change(rec, record, tmp_path, b"# demo, corrected\n")
    assert upload_kind(rec) == "update"
    upload(rec, client)
    assert sorted(fake.files) == ["README.md", "metadata.cif", "t4l-demo.zip"]
    assert hashlib.md5(fake.files["t4l-demo.zip"]).hexdigest() == rec.package["md5"]
    sc = {x["name"]: x["md5"] for x in rec.package["sidecars"]}
    assert sc["README.md"] == hashlib.md5(fake.files["README.md"]).hexdigest()
    assert sc["metadata.cif"] == hashlib.md5(fake.files["metadata.cif"]).hexdigest()
    assert [(u["kind"], u["deposition_id"], u["verified"]) for u in _prod(rec)["uploads"]] == [
        ("new", 7, True), ("update", 7, True)]
    assert _prod(rec)["uploads"][-1]["md5"] == rec.package["md5"]


def test_a_sandbox_trial_run_never_touches_the_production_state(record: Path, tmp_path: Path):
    """Sandbox and production keep separate remote states per record."""
    from mmfdb.deposit import compare, upload, upload_kind, upload_plan

    fake = FakeZenodo()
    sandbox = ZenodoClient(token="t", session=fake, base="https://sandbox.zenodo.org/api")
    rec = _cleared(record, tmp_path)
    upload(rec, sandbox)

    assert upload_kind(rec, "sandbox.zenodo.org") == "current"
    assert compare(rec, "sandbox.zenodo.org") == []
    assert upload_plan(rec, "sandbox.zenodo.org")["counts"]["keep"] == 3
    # production has no draft: the sandbox trial run left it untouched
    assert upload_kind(rec, "zenodo.org") == "new"
    assert compare(rec, "zenodo.org") == ["not uploaded"]
    assert upload_plan(rec, "zenodo.org")["kind"] == "new"


def _flat_remote(deposition_id: int = 624694) -> dict:
    """A sidecar's remote state as the pre-sandbox-support writes left it."""
    return {"deposition_id": deposition_id, "state": "unsubmitted",
            "files": [{"name": "t4l-demo.zip", "md5": "x", "size": 3}],
            "uploads": [{"at": "2026-10-22T10:00:00", "kind": "new",
                         "deposition_id": deposition_id, "md5": "x", "verified": True}],
            "reserved_doi": f"10.5281/zenodo.{deposition_id}"}


def _write_flat_remote(record: Path, flat: dict) -> None:
    state = record.parent / f"{record.name}.deposit.json"
    d = json.loads(state.read_text())
    d["remote"] = flat
    state.write_text(json.dumps(d))


def test_a_legacy_flat_remote_is_quarantined_until_a_host_names_it(record: Path):
    """A flat sidecar does not say which repository its deposition ids belong
    to, and guessing (the sandbox, because every flat sidecar so far was a
    sandbox run) would replay production ids against the sandbox and the other
    way round. So the load keeps the state verbatim under ``remote["_legacy"]``
    and no host view sees it: an upload starts a fresh draft, publishing is
    refused, until the state is attached to an explicit host."""
    from mmfdb.deposit import compare, upload_kind

    flat = _flat_remote()
    _write_flat_remote(record, flat)
    rec = DepositRecord.load(record)
    assert rec.remote["_legacy"] == flat  # verbatim, nothing dropped
    assert rec.remote["hosts"] == {}  # no host was guessed
    # both hosts refuse to act on it: the ids are unusable until migrated
    assert upload_kind(rec, "sandbox.zenodo.org") == "new"
    assert upload_kind(rec, "zenodo.org") == "new"
    assert compare(rec, "sandbox.zenodo.org") == ["not uploaded"]
    # the quarantine survives a save/reload: the legacy data is never lost
    rec.save()
    assert DepositRecord.load(record).remote["_legacy"] == flat


def test_migrate_remote_attaches_the_legacy_state_to_one_named_host(record: Path):
    """The explicit migration: names the host, moves the state verbatim, and
    writes the decision into the record's log."""
    from mmfdb.deposit import migrate_remote, upload_history, upload_kind

    flat = _flat_remote()
    _write_flat_remote(record, flat)
    rec = DepositRecord.load(record)
    rec._note("upload", deposition=624694, md5="x", differences=[])  # a pre-tracking log entry
    migrate_remote(rec, "sandbox.zenodo.org", note="was a sandbox trial run")
    assert rec.remote["hosts"]["sandbox.zenodo.org"] == flat
    assert "_legacy" not in rec.remote
    moved = rec.log[-1]
    assert moved["event"] == "remote migrated" and moved["host"] == "sandbox.zenodo.org"
    assert moved["deposition_id"] == 624694 and moved["note"] == "was a sandbox trial run"
    assert upload_kind(rec, "sandbox.zenodo.org") == "update"  # package differs
    # the pre-tracking log entry is now accounted for -- and only on its host
    assert upload_history(rec, "sandbox.zenodo.org")
    assert upload_history(rec, "zenodo.org") == []
    rec.save()
    rec = DepositRecord.load(record)
    assert rec.remote["hosts"]["sandbox.zenodo.org"]["deposition_id"] == 624694


def test_migrate_remote_refuses_ambiguity_and_overwrites(record: Path):
    """No legacy state, two hosts named, an unknown host, or a host that
    already holds state: refused, the record is left as it was."""
    from mmfdb.deposit import migrate_remote

    _write_flat_remote(record, _flat_remote())
    rec = DepositRecord.load(record)
    with pytest.raises(ValueError, match="--sandbox|--production|migrate"):
        migrate_remote(rec, "")  # no host named
    with pytest.raises(ValueError, match="unknown host"):
        migrate_remote(rec, "example.org")
    migrate_remote(rec, "sandbox.zenodo.org")
    with pytest.raises(ValueError, match="no legacy remote state"):
        migrate_remote(rec, "zenodo.org")
    # a host that already holds state is never overwritten
    _write_flat_remote(record, _flat_remote(111))
    rec2 = DepositRecord.load(record)
    rec2.remote["hosts"]["zenodo.org"] = {"deposition_id": 42}
    with pytest.raises(ValueError, match="already holds"):
        migrate_remote(rec2, "zenodo.org")
    assert rec2.remote["_legacy"]["deposition_id"] == 111  # untouched
    assert rec2.remote["hosts"]["zenodo.org"] == {"deposition_id": 42}


def test_a_flat_production_sidecar_is_never_replayed_against_the_sandbox(
        record: Path, tmp_path: Path):
    """The audit hazard: upload() with a quarantined legacy id starts a fresh
    draft on the server it talks to -- it never PUTs to, or deletes files of,
    the deposition the flat sidecar happened to name."""
    _write_flat_remote(record, _flat_remote(12345))
    rec = _cleared(record, tmp_path)
    rec.save()  # the cleared review state on disk, then the legacy flat remote beside it
    _write_flat_remote(record, _flat_remote(12345))
    rec = DepositRecord.load(record)
    fake = FakeZenodo()
    sandbox = ZenodoClient(token="t", session=fake, base="https://sandbox.zenodo.org/api")
    upload(rec, sandbox)
    assert rec.remote["hosts"]["sandbox.zenodo.org"]["deposition_id"] == 7  # a fresh draft
    assert all("12345" not in c[1] for c in fake.calls)  # the legacy id unused


def test_record_status_says_the_legacy_state_is_waiting(record: Path):
    from mmfdb.deposit import record_status

    _write_flat_remote(record, _flat_remote())
    rec = DepositRecord.load(record)
    st = record_status(rec, "zenodo.org")
    assert st["legacy"] is True and st["state"] == "legacy remote"
    assert st["deposition"] == ""  # no host may claim the quarantined ids


def test_the_upload_plan_names_every_file_operation(record: Path, tmp_path: Path):
    from mmfdb.deposit import upload, upload_kind, upload_plan

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = _cleared(record, tmp_path)

    # nothing uploaded yet: the plan says what a first upload would send
    plan = upload_plan(rec)
    assert plan["kind"] == "new"
    assert plan["metadata"] == "push"
    assert plan["counts"] == {"upload": 3, "replace": 0, "keep": 0, "delete": 0}
    assert {o["file"] for o in plan["ops"]} == {"t4l-demo.zip", "README.md", "metadata.cif"}
    assert plan["bytes"] == sum(o["bytes"] for o in plan["ops"])

    upload(rec, client)
    rec.save()
    # uploaded and unchanged: nothing to do
    plan = upload_plan(rec)
    assert plan["kind"] == "current"
    assert plan["counts"] == {"upload": 0, "replace": 0, "keep": 3, "delete": 0}
    assert plan["metadata"] == "keep" and plan["bytes"] == 0

    # a changed record README: the zip and the derived external README are
    # replaced, the cif sidecar is untouched
    rec = _change(rec, record, tmp_path, b"# demo, corrected\n")
    plan = upload_plan(rec)
    assert plan["kind"] == "update"
    by_file = {o["file"]: o for o in plan["ops"]}
    assert by_file["t4l-demo.zip"]["action"] == "replace"
    assert by_file["README.md"]["action"] == "replace"
    assert by_file["metadata.cif"]["action"] == "keep"
    assert plan["bytes"] == (by_file["t4l-demo.zip"]["bytes"]
                             + by_file["README.md"]["bytes"])

    # a file the package no longer has is deleted from the draft
    _prod(rec)["files"].append({"name": "stale.txt", "md5": "x", "size": 3})
    plan = upload_plan(rec)
    assert plan["counts"]["delete"] == 1
    stale = next(o for o in plan["ops"] if o["file"] == "stale.txt")
    assert stale["action"] == "delete" and stale["remote_md5"] == "x"


def test_a_published_record_is_updated_as_a_new_version(record: Path, tmp_path: Path):
    from mmfdb.deposit import upload_kind

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = _cleared(record, tmp_path)
    upload(rec, client)
    rec.approve_publish(by="tester")
    publish(rec, client)
    rec.save()
    assert upload_kind(rec) == "new version"
    rec = _change(rec, record, tmp_path, b"# demo v2\n")
    upload(rec, client)
    assert _prod(rec)["deposition_id"] == 8 and "doi" not in _prod(rec)
    assert _prod(rec)["published"] == [{"deposition_id": 7, "doi": "10.5281/zenodo.7",
                                         "published_at": _prod(rec)["published"][0]["published_at"]}]
    assert _prod(rec)["uploads"][-1]["kind"] == "new version"
    assert any(c[1].endswith("/7/actions/newversion") for c in fake.calls)


def test_metadata_naming_the_pto_format_blocks():
    from mmfdb.deposit.compose import zenodo_problems

    meta = dict(META, title="T4L: raw data and burst analysis (PTO.MFDB)",
                keywords=["smFRET", "PTO.MFDB"], description="Donor and acceptor dyes.")
    found = zenodo_problems(meta)
    assert any(f.startswith("title names the PTO") for f in found)
    assert any("keyword names the PTO" in f for f in found)
    assert not any(f.startswith("description") for f in found)  # "acceptor" is not "PTO"


def test_uploads_made_before_tracking_come_from_the_log(record: Path, tmp_path: Path):
    from mmfdb.deposit import upload_history

    rec = _cleared(record, tmp_path)
    rec._note("upload", deposition=5, md5="abc", differences=[])
    (old,) = upload_history(rec)
    assert (old["deposition_id"], old["md5"], old["verified"]) == (5, "abc", True)
    upload(rec, ZenodoClient(token="t", session=FakeZenodo()))
    assert [u["kind"] for u in upload_history(rec)] == ["upload", "new"]


def test_a_metadata_change_updates_the_draft_without_resending_the_package(record, tmp_path):
    from mmfdb.deposit import upload_kind
    from mmfdb.deposit.record import refresh_metadata_item

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = _cleared(record, tmp_path)
    upload(rec, client)
    assert upload_kind(rec) == "current"
    rec.metadata["description"] = "Demo record, described better."
    refresh_metadata_item(rec)
    rec.approve("Zenodo metadata", by="tester")
    assert upload_kind(rec) == "update"
    puts = sum(1 for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1])
    upload(rec, client)
    assert sum(1 for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]) == puts
    assert _prod(rec)["uploads"][-1]["package_sent"] is False
    assert upload_kind(rec) == "current"


def test_a_doi_is_reserved_before_publishing(record: Path, tmp_path: Path):
    from mmfdb.deposit import reserve_doi

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = scan(record)
    with pytest.raises(GateError, match="approve the Zenodo metadata"):
        reserve_doi(rec, client)
    assert fake.calls == []
    rec.approve("Zenodo metadata", by="tester")
    doi = reserve_doi(rec, client)  # no package needed: a draft with metadata only
    assert doi == "10.5281/zenodo.7" and _prod(rec)["deposition_id"] == 7
    assert reserve_doi(rec, client) == doi and len(fake.calls) == 1  # asked once
    _approve_all(rec)
    build_package(rec, tmp_path / "zips")
    upload(rec, client)  # the same draft, the reservation kept
    assert _prod(rec)["deposition_id"] == 7 and _prod(rec)["reserved_doi"] == doi
    sent = [c[2] for c in fake.calls if c[0] == "POST" and c[2]]
    assert sent[0]["metadata"]["prereserve_doi"] is True
    rec.approve_publish(by="tester")
    publish(rec, client)
    assert _prod(rec)["doi"] == doi


def test_the_cli_lists_uploads_and_publishes_after_three_answers(record: Path, tmp_path: Path,
                                                                 monkeypatch):
    from click.testing import CliRunner

    from mmfdb.deposit import __main__ as cli_mod

    fake = FakeZenodo()
    monkeypatch.setattr(cli_mod, "_client", lambda sandbox: ZenodoClient(token="t", session=fake))
    rec = _cleared(record, tmp_path)
    rec.save()
    run = CliRunner().invoke
    out = run(cli_mod.cli, ["records", str(record.parent)]).output
    assert "t4l-demo" in out and "new" in out and "not uploaded" in out
    out = run(cli_mod.cli, ["upload", "--dry-run", str(record)]).output
    assert "would new" in out and fake.calls == []
    r = run(cli_mod.cli, ["upload", str(record)])
    assert r.exit_code == 0 and "new -> draft 7, md5 verified" in r.output
    assert "current -- skipped" in run(cli_mod.cli, ["upload", str(record)]).output
    assert "new" in run(cli_mod.cli, ["history", str(record)]).output
    run(cli_mod.cli, ["approve-publish", str(record)])
    r = run(cli_mod.cli, ["publish", str(record)], input="y\ny\nwrong-name\n")
    assert r.exit_code != 0 and not fake.published
    r = run(cli_mod.cli, ["publish", str(record)], input="y\nn\n")
    assert r.exit_code != 0 and not fake.published
    r = run(cli_mod.cli, ["publish", str(record)], input="y\ny\nt4l-demo\n")
    assert r.exit_code == 0 and fake.published and "10.5281/zenodo.7" in r.output


def test_the_cli_publish_gate_checks_the_host_it_publishes_on(record: Path, tmp_path: Path,
                                                              monkeypatch):
    """`publish --sandbox` gates on the sandbox's draft, not on production's
    (a sandbox trial draft used to read "not uploaded" here -- or, the other
    way round, a production draft waved a sandbox publish through)."""
    from click.testing import CliRunner

    from mmfdb.deposit import __main__ as cli_mod
    from mmfdb.deposit.zenodo import SANDBOX_HOST

    fake = FakeZenodo()
    monkeypatch.setattr(cli_mod, "_client",
                        lambda sandbox: ZenodoClient(token="t", session=fake, base=(
                            "https://sandbox.zenodo.org/api" if sandbox
                            else "https://zenodo.org/api")))
    rec = _cleared(record, tmp_path)
    upload(rec, ZenodoClient(token="t", session=fake, base="https://sandbox.zenodo.org/api"))
    rec.approve_publish(by="tester")
    rec.save()
    run = CliRunner().invoke
    r = run(cli_mod.cli, ["publish", str(record), "--sandbox"],
            input="y\ny\n" + rec.name + "\n")
    assert r.exit_code == 0, r.output
    assert fake.published and SANDBOX_HOST in r.output


def test_the_cli_refuses_to_publish_the_sandbox_when_only_production_matches(
        record: Path, tmp_path: Path, monkeypatch):
    """A production draft and a publish approval must not wave a `publish
    --sandbox` through: the gate reads the sandbox's own (stale) draft."""
    from click.testing import CliRunner

    from mmfdb.deposit import __main__ as cli_mod
    from mmfdb.deposit.zenodo import SANDBOX_HOST

    fake = FakeZenodo()
    monkeypatch.setattr(cli_mod, "_client",
                        lambda sandbox: ZenodoClient(token="t", session=fake, base=(
                            "https://sandbox.zenodo.org/api" if sandbox
                            else "https://zenodo.org/api")))
    rec = _cleared(record, tmp_path)
    upload(rec, ZenodoClient(token="t", session=fake))  # production draft, matching
    rec.remote["hosts"][SANDBOX_HOST] = {"deposition_id": 999, "files": [
        {"name": "stale.zip", "md5": "deadbeef", "size": 1}]}
    rec.approve_publish(by="tester")
    rec.save()
    r = CliRunner().invoke(cli_mod.cli, ["publish", str(record), "--sandbox"],
                           input="y\ny\n" + rec.name + "\n")
    assert r.exit_code != 0 and not fake.published
    assert "not cleared for publishing on sandbox.zenodo.org" in r.output  # refused at the gate
    assert "Publish " + rec.name not in r.output  # no confirmation was even asked


def test_the_cli_history_shows_each_host_s_state(record: Path, tmp_path: Path, monkeypatch):
    """Published versions and DOIs come from the host's view -- `history`
    used to read the flat fields migration empties and never showed any."""
    from click.testing import CliRunner

    from mmfdb.deposit import __main__ as cli_mod

    fake = FakeZenodo()
    monkeypatch.setattr(cli_mod, "_client", lambda sandbox: ZenodoClient(token="t", session=fake))
    rec = _cleared(record, tmp_path)
    upload(rec, ZenodoClient(token="t", session=fake))
    rec.approve_publish(by="tester")
    publish(rec, ZenodoClient(token="t", session=fake))
    rec.save()
    run = CliRunner().invoke
    out = run(cli_mod.cli, ["history", str(record)]).output
    assert "published" in out and "10.5281/zenodo.7" in out
    # the sandbox history shows none of it: nothing was ever uploaded there
    out = run(cli_mod.cli, ["history", str(record), "--sandbox"]).output
    assert "published" not in out and "10.5281" not in out


def test_a_new_version_gets_its_own_reserved_doi(record: Path, tmp_path: Path):
    """The new-version draft mints a fresh DOI reservation; the published
    version's DOI stays with the version that owns it."""
    from mmfdb.deposit import reserve_doi, upload_kind

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = _cleared(record, tmp_path)
    doi = reserve_doi(rec, client)
    assert doi == "10.5281/zenodo.7"
    upload(rec, client)
    rec.approve_publish(by="tester")
    publish(rec, client)
    rec.save()
    assert _prod(rec)["doi"] == doi
    rec = _change(rec, record, tmp_path, b"# demo v2\n")
    assert upload_kind(rec) == "new version"
    upload(rec, client)
    assert _prod(rec)["deposition_id"] == 8 and "doi" not in _prod(rec)
    assert _prod(rec)["reserved_doi"] == "10.5281/zenodo.8"  # the new draft's own DOI
    assert _prod(rec)["published"][-1]["doi"] == doi  # v1 keeps the DOI it published under


def test_host_of_knows_only_the_two_zenodo_hosts():
    """Any other base URL refuses instead of silently counting as production."""
    from mmfdb.deposit import host_of

    assert host_of("https://zenodo.org/api") == "zenodo.org"
    assert host_of("https://sandbox.zenodo.org/api") == "sandbox.zenodo.org"
    with pytest.raises(ValueError, match="unknown Zenodo host"):
        host_of("https://zenodo.org.evil.com/api")
    with pytest.raises(ValueError, match="unknown Zenodo host"):
        host_of("https://example.org/api")


def test_the_cli_migrates_a_legacy_sidecar_only_when_a_host_is_named(
        record: Path, tmp_path: Path):
    from click.testing import CliRunner

    from mmfdb.deposit import __main__ as cli_mod
    from mmfdb.deposit.record import DepositRecord

    _write_flat_remote(record, _flat_remote())
    run = CliRunner().invoke
    r = run(cli_mod.cli, ["migrate-remote", str(record)])
    assert r.exit_code != 0 and "sandbox" in r.output  # refused: no host named
    r = run(cli_mod.cli, ["migrate-remote", str(record), "--sandbox", "--production"])
    assert r.exit_code != 0  # refused: ambiguous
    r = run(cli_mod.cli, ["migrate-remote", str(record), "--sandbox"])
    assert r.exit_code == 0 and "624694" in r.output, r.output
    rec = DepositRecord.load(record)
    assert rec.remote["hosts"]["sandbox.zenodo.org"]["deposition_id"] == 624694
    assert any(e["event"] == "remote migrated" for e in rec.log)
    r = run(cli_mod.cli, ["migrate-remote", str(record), "--production"])
    assert r.exit_code != 0 and "no legacy remote state" in r.output


# -- metadata-separate packages: the raw archive never carries editable metadata --

def _separate(rec: DepositRecord, tmp_path: Path) -> Path:
    return build_package(rec, tmp_path / "zips", separate_metadata=True)


def test_a_metadata_separate_package_excludes_every_metadata_file(record: Path, tmp_path: Path):
    """The opt-in mode keeps the raw archive immutable: README.md,
    metadata.cif, origins.json and manifest_sha256.csv ALL ride beside it as
    sidecars. The manifest hashes the editable files, so a regeneration
    rewrites it -- inside the archive that would re-send the raw data on every
    metadata correction; beside it, the archive's bytes never move."""
    import zipfile

    (record / "origins.json").write_text('{"original_locations": {}}')
    (record / "manifest_sha256.csv").write_text("file,sha256\n")
    rec = scan(record)
    _approve_all(rec)
    zp = _separate(rec, tmp_path)
    assert rec.package["mode"] == "metadata-separate"
    names = [n.split("/", 1)[1] for n in zipfile.ZipFile(zp).namelist()]
    assert any(n.startswith("measurements/") for n in names)
    for name in ("README.md", "metadata.cif", "origins.json", "manifest_sha256.csv"):
        assert name not in names  # every metadata file is a sidecar
    assert {s["name"] for s in rec.package["sidecars"]} == {
        "README.md", "metadata.cif", "origins.json", "manifest_sha256.csv"}
    assert len(rec.package["sidecars"]) == 4
    # the default build is unchanged: everything in one archive
    zp = build_package(rec, tmp_path / "zips2")
    names = [n.split("/", 1)[1] for n in zipfile.ZipFile(zp).namelist()]
    assert "README.md" in names and "origins.json" in names
    assert rec.package["mode"] == "bundled"


def test_editing_a_metadata_file_does_not_void_a_separate_package(record: Path, tmp_path: Path):
    """A metadata edit needs a fresh review -- never a new archive: the zip's
    bytes and md5 are retained, and the gate opens again after re-approval."""
    rec = scan(record)
    _approve_all(rec)
    zp = _separate(rec, tmp_path)
    raw, md5 = zp.read_bytes(), rec.package["md5"]
    rec.save()
    (record / "README.md").write_text("# corrected\\n")
    (record / "metadata.cif").write_bytes(b"data_corrected\\n")
    rec = scan(record)
    assert rec.item("README.md").status == "pending"  # fresh review required
    rec.approve("README.md", by="tester")
    rec.approve("metadata.cif", by="tester")
    assert blockers(rec) == []  # no "package predates ..." -- no rebuild asked
    assert zp.read_bytes() == raw and rec.package["md5"] == md5


def test_regenerating_provenance_does_not_void_a_separate_package(
        record: Path, tmp_path: Path):
    """A metadata-only regeneration the way a builder writes it: the README
    edit changes the manifest (it hashes the README) and origins.json is
    rewritten -- every metadata item is pending again, the archive is not."""
    import hashlib

    (record / "origins.json").write_text('{"original_locations": {"a": {}}}')
    manifest = record / "manifest_sha256.csv"
    manifest.write_text("x" * 32 + "  ./README.md\n")
    rec = scan(record)
    _approve_all(rec)
    zp = _separate(rec, tmp_path)
    raw, md5 = zp.read_bytes(), rec.package["md5"]
    rec.save()
    (record / "README.md").write_text("# corrected\\n")
    (record / "origins.json").write_text('{"original_locations": {"a": {}, "b": {}}}')
    manifest.write_text("y" * 32 + "  ./README.md\n")  # e.g. regenerated
    rec = scan(record)
    for name in ("README.md", "origins.json", "manifest_sha256.csv"):
        assert rec.item(name).status == "pending"
        rec.approve(name, by="tester")
    assert blockers(rec) == []  # provenance is sidecar content, not archive content
    assert zp.read_bytes() == raw and rec.package["md5"] == md5
    assert hashlib.sha256(raw).hexdigest() == rec.package["sha256"]


def test_the_external_manifest_is_deterministic_and_verified(record: Path, tmp_path: Path):
    """The sidecar manifest describes the complete record: one sorted
    ``sha256  ./path`` line per content file (itself excepted), so the same
    record content rebuilds it byte-identically and every line checks against
    the folder."""
    from mmfdb.deposit import refresh_sidecars
    from mmfdb.deposit.record import content_files, file_digest

    def write_manifest(rec_dir: Path) -> None:
        files = [p for p in content_files(rec_dir) if p.name != "manifest_sha256.csv"]
        (rec_dir / "manifest_sha256.csv").write_text(
            "".join(f"{file_digest(p)}  ./{p.relative_to(rec_dir).as_posix()}\n"
                    for p in files))

    write_manifest(record)
    rec = scan(record)
    _approve_all(rec)
    _separate(rec, tmp_path)
    first = (record / "manifest_sha256.csv").read_bytes()
    write_manifest(record)
    assert (record / "manifest_sha256.csv").read_bytes() == first  # deterministic
    lines = {}
    for line in first.decode().splitlines():
        digest, rel = line.strip().split("  ", 1)
        lines[rel] = digest
    for p in content_files(record):
        if p.name == "manifest_sha256.csv":
            assert f"./{p.relative_to(record).as_posix()}" not in lines
            continue
        assert lines[f"./{p.relative_to(record).as_posix()}"] == file_digest(p)
    assert len(lines) == len(content_files(record)) - 1
    # a scan keeps the sidecars' staged md5s in step with an edited manifest
    write_manifest(record)  # unchanged content -> same bytes, same md5
    sc = {s["name"]: s["md5"] for s in refresh_sidecars(rec, tmp_path / "zips",
                                                        separate=True)}
    assert sc["manifest_sha256.csv"] == hashlib.md5(first).hexdigest()


def test_editing_raw_content_still_forces_a_rebuild(record: Path, tmp_path: Path):
    rec = scan(record)
    _approve_all(rec)
    _separate(rec, tmp_path)
    rec.save()
    (record / "measurements/2014-08-12_7.5M-urea/Split-0000.ht3").write_bytes(b"new photons")
    rec = scan(record)
    _approve_all(rec)
    assert "package predates the current item content (rebuild it)" in blockers(rec)


def test_a_separate_package_built_by_the_old_rule_is_rebuilt_not_reused(
        record: Path, tmp_path: Path):
    """A package recorded while provenance was still archive content (the
    digest binding covered origins.json and the manifest) does not silently
    pass the new gate: the binding mismatch demands one rebuild, and only the
    rebuilt -- provenance-free -- archive is uploaded."""
    import zipfile

    (record / "origins.json").write_text('{"original_locations": {}}')
    (record / "manifest_sha256.csv").write_text("legacy\n")
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    rec.package["items_digest"] = items_digest(rec)  # the old binding: metadata included
    rec.save()
    assert "package predates the current item content (rebuild it)" in blockers(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)  # rebuilt under the new rule
    assert blockers(rec) == []
    names = [n.split("/", 1)[1] for n in
             zipfile.ZipFile(rec.package["path"]).namelist()]
    assert "origins.json" not in names and "manifest_sha256.csv" not in names


def test_a_metadata_only_swap_sends_no_raw_archive(record: Path, tmp_path: Path):
    """The swap: fresh metadata review, same raw digest, only sidecars sent."""
    from mmfdb.deposit import metadata_plan, upload_kind, upload_metadata

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    upload(rec, client)
    zip_on_zenodo = fake.files["t4l-demo.zip"]
    rec.save()
    (record / "README.md").write_text("# demo, corrected\\n")
    rec = scan(record)
    rec.approve("README.md", by="tester")
    plan = metadata_plan(rec)
    assert plan["refused"] == [] and plan["kind"] == "metadata-only"
    by_file = {o["file"]: o for o in plan["ops"]}
    assert by_file["README.md"]["action"] == "replace"
    assert "t4l-demo.zip" not in by_file  # the raw archive is not part of the swap
    assert plan["bytes"] == by_file["README.md"]["bytes"]
    puts = [c[1].rsplit("/", 1)[-1] for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]]
    upload_metadata(rec, client)
    puts_after = [c[1].rsplit("/", 1)[-1] for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]]
    assert puts_after == puts + ["README.md"]  # the zip was never PUT again
    assert fake.files["t4l-demo.zip"] == zip_on_zenodo  # byte-identical raw archive
    assert hashlib.md5(fake.files["t4l-demo.zip"]).hexdigest() == rec.package["md5"]
    assert compare(rec) == []
    last = _prod(rec)["uploads"][-1]
    assert (last["kind"], last["package_sent"], last["sent"]) == ("metadata-only", False, ["README.md"])
    assert upload_kind(rec) == "current"


def test_a_metadata_swap_refuses_a_changed_raw_archive(record: Path, tmp_path: Path):
    from mmfdb.deposit import metadata_plan, upload_metadata

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    upload(rec, client)
    rec.save()
    (record / "measurements/2014-08-12_7.5M-urea/Split-0000.ht3").write_bytes(b"new photons")
    rec = scan(record)
    _approve_all(rec)
    assert "rebuild it" in blockers(rec)[0]  # changed raw forces a rebuild
    with pytest.raises(GateError, match="rebuild"):
        upload_metadata(rec, client)
    # rebuilt: the gate opens, but the swap still refuses -- the draft holds the
    # OLD archive, and a metadata-only swap never sends raw bytes
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    assert blockers(rec) == []
    assert any("raw archive" in r for r in metadata_plan(rec)["refused"])
    puts = [c for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]]
    with pytest.raises(GateError, match="raw archive"):
        upload_metadata(rec, client)
    assert [c for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]] == puts


def test_a_metadata_swap_is_refused_for_a_published_record(record: Path, tmp_path: Path):
    """Draft-only safety: a published version is immutable; corrections are a
    new version, which goes through the full upload."""
    from mmfdb.deposit import metadata_plan, upload_metadata

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    upload(rec, client)
    rec.approve_publish(by="tester")
    publish(rec, client)
    rec.save()
    (record / "README.md").write_text("# corrected\\n")
    rec = scan(record)
    rec.approve("README.md", by="tester")
    assert any("published" in r for r in metadata_plan(rec)["refused"])
    with pytest.raises(GateError, match="published"):
        upload_metadata(rec, client)


def test_a_metadata_swap_needs_the_fresh_metadata_review(record: Path, tmp_path: Path):
    from mmfdb.deposit import upload_metadata

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    upload(rec, client)
    puts = [c for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]]
    rec.save()
    (record / "README.md").write_text("# corrected\\n")
    rec = scan(record)  # the edit is NOT re-approved
    with pytest.raises(GateError, match="README.md"):
        upload_metadata(rec, client)
    assert [c for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]] == puts


def test_the_metadata_swap_keeps_the_hosts_apart(record: Path, tmp_path: Path):
    from mmfdb.deposit import metadata_plan, upload_metadata

    fake = FakeZenodo()
    sandbox = ZenodoClient(token="t", session=fake, base="https://sandbox.zenodo.org/api")
    rec = scan(record)
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    upload(rec, sandbox)
    rec.save()
    (record / "README.md").write_text("# corrected\\n")
    rec = scan(record)
    rec.approve("README.md", by="tester")
    assert metadata_plan(rec, "sandbox.zenodo.org")["refused"] == []
    assert any("no draft on zenodo.org" in r for r in metadata_plan(rec)["refused"])
    with pytest.raises(GateError, match="no draft on zenodo.org"):
        upload_metadata(rec, ZenodoClient(token="t", session=fake))
    assert _prod(rec) == {}  # production was never touched


def test_the_cli_builds_metadata_separate_and_swaps_metadata_only(record: Path, tmp_path: Path,
                                                                  monkeypatch):
    from click.testing import CliRunner

    from mmfdb.deposit import __main__ as cli_mod

    fake = FakeZenodo()
    monkeypatch.setattr(cli_mod, "_client", lambda sandbox: ZenodoClient(token="t", session=fake))
    rec = scan(record)
    _approve_all(rec)
    rec.save()
    run = CliRunner().invoke
    r = run(cli_mod.cli, ["package", str(record), str(tmp_path / "zips"),
                          "--separate-metadata"])
    assert r.exit_code == 0 and "metadata-separate" in r.output, r.output
    r = run(cli_mod.cli, ["upload", str(record)])
    assert r.exit_code == 0 and "new -> draft 7" in r.output, r.output
    (record / "README.md").write_text("# demo, corrected\\n")
    run(cli_mod.cli, ["scan", str(record)])
    run(cli_mod.cli, ["review", str(record), "README.md"])
    puts = [c[1].rsplit("/", 1)[-1] for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]]
    r = run(cli_mod.cli, ["upload", "--metadata-only", "--dry-run", str(record)])
    assert r.exit_code == 0 and "would swap metadata" in r.output and "raw archive" in r.output
    r = run(cli_mod.cli, ["upload", "--metadata-only", str(record)])
    assert r.exit_code == 0 and "metadata swapped" in r.output, r.output
    puts_after = [c[1].rsplit("/", 1)[-1] for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]]
    assert puts_after == puts + ["README.md"]


# -- previews: public files the record declares, uploaded beside the archive --

PNG = b"\x89PNG\r\n\x1a\n" + b"day-1 decays"


def _with_preview(record: Path, data: bytes = PNG, rel: str = "previews/preview_2014-08-12.png"):
    p = record / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return rel


def test_a_declared_preview_is_a_reviewable_item(record: Path):
    """A preview is record content a person must see before it is public: it
    is an item of its own (checksummed, pending until approved), and the
    declaration persists, so a later scan keeps it without re-declaring."""
    rel = _with_preview(record)
    rec = scan(record, previews=[rel])
    it = rec.item(rel)
    assert (it.role, it.group, it.files) == ("metadata", "preview", 1)
    assert it.digest and it.status == "pending"
    assert "(unassigned files)" not in {i.id for i in rec.items}
    rec.save()
    again = scan(record)  # the declaration is kept
    assert again.previews == [rel] and again.item(rel).digest == it.digest
    assert DepositRecord.load(record).previews == [rel]


def test_an_undeclared_preview_file_stays_unassigned(record: Path):
    _with_preview(record)
    rec = scan(record)
    assert rec.previews == []
    assert rec.item("(unassigned files)").files == 1


def test_a_preview_declaration_is_checked(record: Path):
    rel = _with_preview(record)
    with pytest.raises(ValueError, match="inside the record"):
        scan(record, previews=["../elsewhere.png"])
    with pytest.raises(ValueError, match="missing"):
        scan(record, previews=["previews/none.png"])
    _with_preview(record, rel="other/preview_2014-08-12.png")
    with pytest.raises(ValueError, match="same name"):
        scan(record, previews=[rel, "other/preview_2014-08-12.png"])
    _with_preview(record, rel="previews/README.md")
    with pytest.raises(ValueError, match="same name"):
        scan(record, previews=["previews/README.md"])
    with pytest.raises(ValueError, match="measurements"):
        scan(record, previews=["measurements/2014-08-12_7.5M-urea/Split-0000.ht3"])


def test_a_separate_package_carries_previews_beside_never_inside(record: Path, tmp_path: Path):
    """The raw archive is unchanged by a preview: it is not packed, it rides
    beside the zip as a sidecar under its own file name."""
    import zipfile

    plain = scan(record)
    _approve_all(plain)
    zp = _separate(plain, tmp_path / "a")
    raw = zp.read_bytes()
    rel = _with_preview(record)
    rec = scan(record, previews=[rel])
    _approve_all(rec)
    zp = _separate(rec, tmp_path / "b")
    names = [n.split("/", 1)[1] for n in zipfile.ZipFile(zp).namelist()]
    assert rel not in names and not any(n.startswith("previews/") for n in names)
    assert zp.read_bytes() == raw  # byte-identical raw archive with or without previews
    sc = {s["name"]: s for s in rec.package["sidecars"]}
    assert sc["preview_2014-08-12.png"]["md5"] == hashlib.md5(PNG).hexdigest()
    assert sc["preview_2014-08-12.png"]["bytes"] == len(PNG)
    assert Path(sc["preview_2014-08-12.png"]["path"]) == record / rel
    assert blockers(rec) == []


def test_records_without_previews_keep_their_sidecars(record: Path, tmp_path: Path):
    rec = scan(record)
    _approve_all(rec)
    _separate(rec, tmp_path)
    assert [s["name"] for s in rec.package["sidecars"]] == ["README.md", "metadata.cif"]
    assert "previews" not in json.loads(rec.save().read_text()) or \
        json.loads(rec.path.read_text())["previews"] == []


def test_a_bundled_package_packs_the_preview_and_shows_it_beside(record: Path, tmp_path: Path):
    import zipfile

    rel = _with_preview(record)
    rec = scan(record, previews=[rel])
    _approve_all(rec)
    zp = build_package(rec, tmp_path / "zips")
    names = [n.split("/", 1)[1] for n in zipfile.ZipFile(zp).namelist()]
    assert rel in names
    assert "preview_2014-08-12.png" in {s["name"] for s in rec.package["sidecars"]}


def test_a_changed_preview_is_swapped_without_the_raw_archive(record: Path, tmp_path: Path):
    """Replacing a preview is a metadata-only change: fresh review of the
    preview, no rebuild, and the swap sends the preview alone."""
    from mmfdb.deposit import metadata_plan, upload_metadata, upload_plan

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rel = _with_preview(record)
    rec = scan(record, previews=[rel])
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    upload(rec, client)
    assert fake.files["preview_2014-08-12.png"] == PNG
    zip_on_zenodo = fake.files["t4l-demo.zip"]
    rec.save()
    _with_preview(record, data=PNG + b" redrawn")
    rec = scan(record)
    assert rec.item(rel).status == "pending"
    assert blockers(rec) == [f"{rel}: changed since approval"]  # review again, no rebuild
    rec.approve(rel, by="tester")
    plan = upload_plan(rec)
    by_file = {o["file"]: o["action"] for o in plan["ops"]}
    assert by_file["t4l-demo.zip"] == "keep"
    assert by_file["preview_2014-08-12.png"] == "replace"
    mplan = metadata_plan(rec)
    assert mplan["refused"] == []
    assert {o["file"] for o in mplan["ops"] if o["action"] != "keep"} == {"preview_2014-08-12.png"}
    puts = [c[1].rsplit("/", 1)[-1] for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]]
    upload_metadata(rec, client)
    puts_after = [c[1].rsplit("/", 1)[-1] for c in fake.calls if c[0] == "PUT" and "/bucket/" in c[1]]
    assert puts_after == puts + ["preview_2014-08-12.png"]
    assert fake.files["t4l-demo.zip"] == zip_on_zenodo
    assert fake.files["preview_2014-08-12.png"] == PNG + b" redrawn"
    assert compare(rec) == []


def test_dropping_a_preview_declaration_removes_it_from_the_draft(record: Path, tmp_path: Path):
    from mmfdb.deposit import upload_plan

    fake = FakeZenodo()
    client = ZenodoClient(token="t", session=fake)
    rel = _with_preview(record)
    rec = scan(record, previews=[rel])
    _approve_all(rec)
    build_package(rec, tmp_path / "zips", separate_metadata=True)
    upload(rec, client)
    rec.save()
    (record / rel).unlink()
    rec = scan(record, previews=[])
    assert rel not in {i.id for i in rec.items}
    ops = {o["file"]: o["action"] for o in upload_plan(rec)["ops"]}
    assert ops["preview_2014-08-12.png"] == "delete" and ops["t4l-demo.zip"] == "keep"
