"""Zenodo: upload a reviewed package as a draft, compare, and (gated) publish.

Nothing here runs unless :func:`~mmfdb.deposit.record.blockers` is empty: every
item of the record approved at its current content and the package built from
exactly that content. Uploading creates or updates a **draft**; publishing is a
separate call that additionally needs a publish approval bound to the package's
MD5 and a remote file that matches it.

The token comes from the system keychain (:mod:`.credentials`, entered once in
the deposit tool) or ``ZENODO_TOKEN``, and is never written to a file. The HTTP
session is injectable, so the flow is testable without a network.

API notes (verified 2026-10): files are PUT to the deposition's
``links.bucket`` with ``Content-Type: application/octet-stream`` (anything else
is a 415); large PUTs occasionally return 502 and succeed when retried.
"""

from __future__ import annotations

import urllib.parse

import time
from pathlib import Path
from typing import Any

from .credentials import load_token
from .record import METADATA_ITEM, DepositRecord, _now, blockers

API = "https://zenodo.org/api"

#: the two repositories a record can be deposited to; the remote state is kept
#: per host, so a sandbox trial run never mixes with the production record
PRODUCTION_HOST = "zenodo.org"
SANDBOX_HOST = "sandbox.zenodo.org"


_KNOWN_HOSTS = (PRODUCTION_HOST, SANDBOX_HOST)


def host_of(base_url: str) -> str:
    """Which repository a base URL points at.

    Only the two Zenodo repositories are known; anything else raises instead
    of silently counting as production (a mistyped or look-alike base URL
    must never put a deposition on the wrong server).
    """
    host = urllib.parse.urlsplit(base_url).hostname or base_url
    if host not in _KNOWN_HOSTS:
        raise ValueError(f"unknown Zenodo host {host!r} in {base_url!r}: "
                         f"expected one of {', '.join(_KNOWN_HOSTS)}")
    return host


def remote_view(rec: "DepositRecord", host: str = PRODUCTION_HOST) -> dict:
    """The record's remote state for one repository host, created on demand.

    ``rec.remote`` is ``{"hosts": {"sandbox.zenodo.org": {...}, "zenodo.org":
    {...}}}``; each view holds what that repository knows of the record
    (deposition id, files, uploads, DOIs). Legacy sidecars with a flat remote
    dict are quarantined under ``remote["_legacy"]`` on load and attached to
    a host only by an explicit :func:`mmfdb.deposit.migrate_remote`.
    """
    return rec.remote.setdefault("hosts", {}).setdefault(host, {})

SANDBOX = "https://sandbox.zenodo.org/api"


class GateError(RuntimeError):
    """The record is not cleared for this step; the message lists why."""


class ZenodoClient:
    """The few deposition calls a record needs."""

    def __init__(self, token: str | None = None, base: str = API, session: Any = None,
                 retries: int = 3) -> None:
        from .credentials import env_name

        self.base = base.rstrip("/")
        self.token, self.token_source = (token, "given") if token else load_token(self.base)
        if not self.token:
            raise RuntimeError(f"no Zenodo token for {self.base}: enter it in the deposit "
                               "tool (stored in the system keychain) or set "
                               f"{env_name(self.base)}")
        if session is None:
            import requests

            session = requests.Session()
        self.s = session
        self.retries = retries

    def _h(self, extra: dict | None = None) -> dict:
        return {"Authorization": f"Bearer {self.token}", **(extra or {})}

    def _check(self, r: Any, what: str) -> Any:
        if r.status_code >= 400:
            raise RuntimeError(f"Zenodo {what}: HTTP {r.status_code} {r.text[:300]}")
        return r.json() if r.content else {}

    def check_token(self) -> str:
        """``""`` when the token may create depositions, else what is wrong."""
        r = self.s.get(f"{self.base}/deposit/depositions", params={"size": 1},
                       headers=self._h())
        if r.status_code == 200:
            return ""
        if r.status_code in (401, 403):
            return (f"rejected (HTTP {r.status_code}): the token is wrong, expired, or lacks "
                    "the deposit:write scope")
        return f"HTTP {r.status_code}: {r.text[:200]}"

    def deposition(self, dep_id: int | str) -> dict:
        return self._check(self.s.get(f"{self.base}/deposit/depositions/{dep_id}",
                                      headers=self._h()), "get deposition")

    def create(self, metadata: dict) -> dict:
        return self._check(self.s.post(f"{self.base}/deposit/depositions", json={
            "metadata": metadata}, headers=self._h()), "create deposition")

    def update_metadata(self, dep_id: int | str, metadata: dict) -> dict:
        return self._check(self.s.put(f"{self.base}/deposit/depositions/{dep_id}", json={
            "metadata": metadata}, headers=self._h()), "update metadata")

    def files(self, dep_id: int | str) -> list[dict]:
        """Remote files as ``{name, md5, bytes, id}``."""
        out = []
        for f in self._check(self.s.get(f"{self.base}/deposit/depositions/{dep_id}/files",
                                        headers=self._h()), "list files"):
            md5 = str(f.get("checksum", "")).removeprefix("md5:")
            out.append({"name": f.get("filename") or f.get("key"), "md5": md5,
                        "bytes": int(f.get("filesize") or f.get("size") or 0),
                        "id": f.get("id")})
        return out

    def delete_file(self, dep_id: int | str, file_id: str) -> None:
        r = self.s.delete(f"{self.base}/deposit/depositions/{dep_id}/files/{file_id}",
                          headers=self._h())
        if r.status_code not in (204, 404):
            self._check(r, "delete file")

    def put_file(self, bucket: str, path: Path, name: str | None = None) -> dict:
        for attempt in range(self.retries):
            with open(path, "rb") as f:
                r = self.s.put(f"{bucket}/{name or path.name}", data=f,
                               headers=self._h({"Content-Type": "application/octet-stream"}))
            if r.status_code != 502 or attempt == self.retries - 1:
                return self._check(r, f"upload {path.name}")
            time.sleep(5 * (attempt + 1))
        raise AssertionError("unreachable")

    def new_version(self, dep_id: int | str) -> dict:
        """A new-version draft of the published *dep_id* (it starts with that version's files)."""
        d = self._check(self.s.post(
            f"{self.base}/deposit/depositions/{dep_id}/actions/newversion", headers=self._h()),
            "new version")
        draft = str(d.get("links", {}).get("latest_draft", "")).rstrip("/").rsplit("/", 1)[-1]
        if not draft:
            raise RuntimeError(f"Zenodo gave no draft for a new version of {dep_id}")
        return self.deposition(draft)

    def publish(self, dep_id: int | str) -> dict:
        return self._check(self.s.post(
            f"{self.base}/deposit/depositions/{dep_id}/actions/publish", headers=self._h()),
            "publish")


def refresh_remote(rec: DepositRecord, client: ZenodoClient) -> dict:
    """Read what the repository holds for this record into ``rec.remote``."""
    r = remote_view(rec, host_of(client.base))
    dep_id = r.get("deposition_id")
    if not dep_id:
        return rec.remote
    d = client.deposition(dep_id)
    r.update({"state": d.get("state"), "submitted": bool(d.get("submitted")),
              "files": client.files(dep_id), "checked_at": _now(),
              "html": d.get("links", {}).get("html", "")})
    return r


def compare(rec: DepositRecord, host: str = PRODUCTION_HOST) -> list[str]:
    """Differences between the package and the host's remote draft (empty = identical)."""
    r = remote_view(rec, host)
    files = {f["name"]: f for f in r.get("files", [])}
    if not r.get("deposition_id"):
        return ["not uploaded"]
    expected = expected_files(rec)
    out = [f"remote has an extra file {n}" for n in files if n not in expected]
    for name, md5 in expected.items():
        if name not in files:
            out.append(f"remote lacks {name}")
        elif files[name]["md5"] != md5:
            out.append(f"{name}: remote md5 {files[name]['md5']} != local {md5}")
    return out


def expected_files(rec: DepositRecord) -> dict[str, str]:
    """Every file the draft must hold: the package zip plus its sidecars --
    the readable metadata; in the metadata-separate mode also the provenance
    (origins.json) and the checksum manifest."""
    out = {}
    if rec.package.get("path"):
        out[Path(rec.package["path"]).name] = rec.package["md5"]
    for sc in rec.package.get("sidecars", []):
        out[sc["name"]] = sc["md5"]
    return out


def upload_plan(rec: DepositRecord, host: str = PRODUCTION_HOST) -> dict:
    """Exactly what :func:`upload` would do now, file by file.

    One operation per file -- ``upload`` (not on the remote), ``replace``
    (different md5), ``keep`` (identical) or ``delete`` (on the remote, not
    part of the package) -- plus whether the Zenodo metadata will be pushed.
    Reads the review state only (the remote as last checked); call
    :func:`refresh_remote` first for a live picture. ``kind`` is what
    :func:`upload_kind` says the upload is, ``bytes`` the total to transfer.
    """
    def _size(name: str) -> int:
        if rec.package.get("path") and name == Path(rec.package["path"]).name:
            return int(rec.package.get("bytes", 0) or 0)
        return next((int(sc.get("bytes", 0) or 0)
                     for sc in rec.package.get("sidecars", []) if sc["name"] == name), 0)

    r = remote_view(rec, host)
    remote = {f["name"]: f for f in r.get("files", [])}
    expected = expected_files(rec)
    ops, bytes_ = [], 0
    for name, md5 in expected.items():
        f = remote.get(name)
        if f is None:
            action = "upload"
            bytes_ += _size(name)
        elif f.get("md5") != md5:
            action = "replace"
            bytes_ += _size(name)
        else:
            action = "keep"
        ops.append({"file": name, "action": action, "bytes": _size(name),
                    "md5": md5, "remote_md5": str(f.get("md5", "")) if f else "",
                    "remote_bytes": int(f.get("size", 0) or 0) if f else 0})
    for name in remote:
        if name not in expected:
            ops.append({"file": name, "action": "delete", "bytes": 0, "md5": "",
                        "remote_md5": str(remote[name].get("md5", "")),
                        "remote_bytes": int(remote[name].get("size", 0) or 0)})
    last = (r.get("uploads") or [{}])[-1]
    return {"kind": upload_kind(rec, host), "ops": ops, "bytes": bytes_,
            "metadata": "keep" if last.get("metadata_digest") == metadata_digest(rec)
            else "push",
            "deposition": r.get("deposition_id"),
            "counts": {a: sum(1 for o in ops if o["action"] == a)
                       for a in ("upload", "replace", "keep", "delete")}}


def metadata_digest(rec: DepositRecord) -> str:
    """sha256 of the record's Zenodo metadata, as the review binds it."""
    import hashlib
    import json

    text = json.dumps(rec.metadata, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def upload_history(rec: DepositRecord, host: str = PRODUCTION_HOST) -> list[dict]:
    """Every upload of the record *on this host*, oldest first: the host's
    tracked uploads, preceded by the uploads only the record's log knows
    (made before uploads were tracked). A log entry whose deposition is
    tracked on ANY host counts as accounted for, so one host's history never
    lists another host's deposition."""
    tracked = list(remote_view(rec, host).get("uploads", []))
    known = {(u["deposition_id"], u["md5"]) for u in tracked}
    for other in rec.remote.get("hosts", {}).values():
        known |= {(u.get("deposition_id"), u.get("md5")) for u in other.get("uploads", [])}
    older = [{"at": e["at"], "kind": "upload", "deposition_id": e.get("deposition"),
              "name": "", "bytes": 0, "md5": e.get("md5", ""),
              "verified": not e.get("differences")}
             for e in rec.log if e.get("event") == "upload" and "kind" not in e
             and (e.get("deposition"), e.get("md5")) not in known]
    return older + tracked


def _reserved(dep: dict) -> str:
    pre = (dep.get("metadata") or {}).get("prereserve_doi") or {}
    return str(pre.get("doi", "")) if isinstance(pre, dict) else ""


def _sent_metadata(rec: DepositRecord, host: str = PRODUCTION_HOST) -> dict:
    """The reviewed metadata as sent: with the DOI reservation kept once there is one."""
    meta = dict(rec.metadata)
    if remote_view(rec, host).get("reserved_doi"):
        meta["prereserve_doi"] = True
    return meta


def reserve_doi(rec: DepositRecord, client: ZenodoClient) -> str:
    """Reserve the record's DOI before it is published, and return it.

    Zenodo gives a draft its final DOI on request (``prereserve_doi``); it is
    registered with DataCite only on publishing, but can be written into a
    manuscript now. Needs a draft: one is created from the reviewed metadata
    when there is none (no files yet). Refused (:class:`GateError`) while the
    Zenodo metadata is not approved at its current content -- it leaves the
    machine -- and for a record already published (it has its DOI).
    """
    meta_item = next((i for i in rec.items if i.id == METADATA_ITEM), None)
    if meta_item is None or meta_item.status != "approved" or meta_item.errors:
        raise GateError("approve the Zenodo metadata first: reserving a DOI sends it to Zenodo")
    from .semantic_review import gate_findings

    semantic = gate_findings(rec)
    if semantic:
        raise GateError("semantic review gate (reserving a DOI mutates the remote):\n  "
                        + "\n  ".join(semantic))
    from .curation_gate import gate_findings as curation_gate_findings

    curation = curation_gate_findings(rec)
    if curation:
        raise GateError("curation gate (reserving a DOI mutates the remote):\n  "
                        + "\n  ".join(curation))
    r = remote_view(rec, host_of(client.base))
    if r.get("doi") and r.get("state") == "done":
        raise GateError(f"published already: DOI {r['doi']}")
    if r.get("reserved_doi"):
        return r["reserved_doi"]
    meta = dict(rec.metadata, prereserve_doi=True)
    dep_id = r.get("deposition_id")
    dep = client.update_metadata(dep_id, meta) if dep_id else client.create(meta)
    doi = _reserved(dep) or _reserved(client.deposition(dep["id"]))
    if not doi:
        raise RuntimeError("Zenodo did not return a reserved DOI")
    r.update({"deposition_id": dep["id"], "reserved_doi": doi, "reserved_at": _now()})
    rec._note("reserve doi", deposition=dep["id"], doi=doi)
    return doi


def upload_kind(rec: DepositRecord, host: str = PRODUCTION_HOST) -> str:
    """What :func:`upload` would do now.

    ``"new"`` (no deposition yet), ``"update"`` (replace the package or the
    metadata of the unpublished draft), ``"new version"`` (the record is
    published: a new version of it, under the same concept DOI) or
    ``"current"`` (the draft holds exactly this package and was sent exactly
    this metadata).
    """
    r = remote_view(rec, host)
    if not r.get("deposition_id"):
        return "new"
    if r.get("doi") and r.get("state") == "done":
        return "new version"
    last = (r.get("uploads") or [{}])[-1]
    same_meta = last.get("metadata_digest") == metadata_digest(rec)
    return "current" if not compare(rec, host) and same_meta else "update"


def record_status(rec: DepositRecord, host: str = PRODUCTION_HOST) -> dict:
    """Where a record stands, in one row: review, gate, and what Zenodo holds of it.

    ``upload`` is what an upload would do now (:func:`upload_kind`), so
    ``current`` means: this package and this metadata are on Zenodo already.
    Read from the review state only -- no network; *Check* refreshes it.
    A record whose legacy remote state is not attached to a host yet reports
    ``state == "legacy remote"`` and ``legacy == True``: nothing is claimed
    for either repository until the state is migrated to one.
    """
    c = rec.counts()
    b = blockers(rec)
    from .semantic_review import state as semantic_state

    legacy = "_legacy" in rec.remote
    r = remote_view(rec, host)
    hist = upload_history(rec, host)
    last = hist[-1] if hist else {}
    if r.get("doi") and r.get("state") == "done":
        state = "published"
    elif r.get("deposition_id"):
        state = "draft"
    else:
        state = "legacy remote" if legacy else "not uploaded"
    return {"name": rec.name, "approved": f"{c.get('approved', 0)}/{len(rec.items)}",
            "gate": "cleared" if not b else f"{len(b)} blocking",
            "semantic_review": semantic_state(rec),
            "upload": upload_kind(rec, host) if rec.package.get("md5") or r.get("deposition_id")
            else "no package",
            "deposition": str(r.get("deposition_id") or ""),
            "state": state,
            "reserved_doi": str(r.get("reserved_doi") or ""), "doi": str(r.get("doi") or ""),
            "last_upload": str(last.get("at", ""))[:16].replace("T", " "),
            "uploads": len(hist), "md5": str(rec.package.get("md5") or ""),
            "legacy": legacy}


def upload(rec: DepositRecord, client: ZenodoClient, metadata: dict | None = None) -> dict:
    """Upload the reviewed package: a new draft, an update of the draft, or a new version.

    Refuses (:class:`GateError`) unless :func:`blockers` is empty. The draft
    ends up holding exactly the package -- an older package, or any other
    file, is removed from it -- and the MD5 is compared after the upload.
    Every upload is appended to ``rec.remote["uploads"]`` (when, which
    deposition, what kind, the package's name, size and MD5): what was
    uploaded is tracked, not inferred.
    """
    host = host_of(client.base)
    r = remote_view(rec, host)
    reasons = blockers(rec)
    if reasons:
        raise GateError("not cleared for upload:\n  " + "\n  ".join(reasons))
    if metadata is not None and metadata != rec.metadata:
        raise GateError("only the reviewed metadata is uploaded (edit it in the record, review it)")
    kind = upload_kind(rec, host)
    if kind == "current":
        raise GateError("the draft already holds this package and metadata: nothing to upload")
    meta = _sent_metadata(rec, host)
    dep_id = r.get("deposition_id")
    if kind == "new version":
        previous = {k: r.get(k) for k in ("deposition_id", "doi", "published_at")}
        r.setdefault("published", []).append(previous)
        dep = client.new_version(dep_id)
        for key in ("doi", "published_at", "reserved_doi", "reserved_at"):
            r.pop(key, None)  # the new version has a DOI of its own
        dep = client.update_metadata(dep["id"], meta) if meta else dep
        doi = _reserved(dep) or _reserved(client.deposition(dep["id"]))
        if doi:  # the new draft mints its own DOI reservation: keep it in view
            r["reserved_doi"], r["reserved_at"] = doi, _now()
    elif kind == "update":
        dep = client.update_metadata(dep_id, meta) if meta else client.deposition(dep_id)
    else:
        dep = client.create(meta)
    dep_id = dep["id"]
    r["deposition_id"] = dep_id
    zp = Path(rec.package["path"])
    expected = expected_files(rec)
    uploads = [(zp, zp.name)] + [
        (Path(sc.get("path") or rec.folder / sc["name"]), sc["name"])
        for sc in rec.package.get("sidecars", [])]
    for f in client.files(dep_id):
        if expected.get(f["name"]) == f["md5"]:
            continue  # already there, content-identical
        client.delete_file(dep_id, f["id"])
    remote_names = {f["name"] for f in client.files(dep_id)}
    sent = []
    for path, remote_name in uploads:
        if remote_name not in remote_names:
            client.put_file(dep["links"]["bucket"], path, name=remote_name)
            sent.append(remote_name)
    refresh_remote(rec, client)
    diff = compare(rec, host)
    r.setdefault("uploads", []).append({
        "at": _now(), "kind": kind, "deposition_id": dep_id, "name": zp.name,
        "bytes": rec.package.get("bytes", zp.stat().st_size), "md5": rec.package["md5"],
        "metadata_digest": metadata_digest(rec), "package_sent": zp.name in sent,
        "sent": sent,
        "verified": not diff})
    rec._note("upload", deposition=dep_id, kind=kind, md5=rec.package["md5"],
              differences=diff, host=host)
    if diff:
        raise RuntimeError(f"uploaded {zp.name} does not verify: {diff}")
    return r


def metadata_plan(rec: DepositRecord, host: str = PRODUCTION_HOST) -> dict:
    """Exactly what :func:`upload_metadata` would send now, without a network.

    The metadata-only swap of an unpublished draft: the sidecars whose content
    changed plus the Zenodo metadata -- never the raw archive. ``refused``
    names every reason the swap is not possible right now (the record not
    cleared -- the edited metadata must be reviewed again, a published record,
    no draft on this host, a raw archive that no longer matches the draft).
    ``ops`` holds the non-archive file operations, ``bytes`` what they would
    transfer, ``metadata`` whether the reviewed Zenodo metadata would be pushed.
    """
    r = remote_view(rec, host)
    refused = []
    reasons = blockers(rec)
    if reasons:
        refused.append("not cleared: " + reasons[0])
    if r.get("doi") and r.get("state") == "done":
        refused.append(f"published on {host}: a published version is immutable; "
                       "upload a new version instead")
    elif not r.get("deposition_id"):
        refused.append(f"no draft on {host}: upload the record first")
    plan = upload_plan(rec, host)
    zp = Path(rec.package["path"]).name if rec.package.get("path") else ""
    ops = [o for o in plan["ops"] if o["file"] != zp]
    zip_op = next((o for o in plan["ops"] if o["file"] == zp), None)
    if zip_op is not None and zip_op["action"] != "keep":
        refused.append(f"the draft does not hold the raw archive unchanged "
                       f"({zip_op['action']}): rebuild it and upload it -- a metadata-only "
                       "swap never sends the raw archive")
    return {"kind": "metadata-only", "ops": ops,
            "bytes": sum(int(o["bytes"]) for o in ops if o["action"] != "keep"),
            "metadata": plan["metadata"], "deposition": r.get("deposition_id"),
            "counts": {a: sum(1 for o in ops if o["action"] == a)
                       for a in ("upload", "replace", "keep", "delete")},
            "refused": refused}


def upload_metadata(rec: DepositRecord, client: ZenodoClient) -> dict:
    """Swap the metadata of an unpublished draft -- without sending the raw archive.

    The metadata-only counterpart of :func:`upload` for a record whose package
    was built with ``separate_metadata``: it pushes the reviewed Zenodo
    metadata and the sidecars whose content changed (README.md, metadata.cif
    -- and, when the regeneration rewrote them, origins.json and
    manifest_sha256.csv), and leaves the archive on the draft exactly as it
    is -- verified afterwards by its MD5. Refused (:class:`GateError`)

    * while :func:`~mmfdb.deposit.record.blockers` is not empty: the edited
      metadata must be reviewed again first, like before any upload;
    * for a record already **published** on this host: a published version is
      immutable, a correction is a new version (the full upload);
    * with no draft on this host (upload the record first);
    * when the draft does not hold the raw archive unchanged: the archive must
      be rebuilt and uploaded -- this call never sends raw bytes.

    The upload is tracked in ``rec.remote["uploads"]`` like any other
    (``kind == "metadata-only"``, ``package_sent`` False).
    """
    host = host_of(client.base)
    r = remote_view(rec, host)
    reasons = blockers(rec)
    if reasons:
        raise GateError("not cleared for a metadata-only upload:\n  " + "\n  ".join(reasons))
    if r.get("doi") and r.get("state") == "done":
        raise GateError("published already: a published version is immutable; "
                        "upload a new version instead")
    dep_id = r.get("deposition_id")
    if not dep_id:
        raise GateError(f"no draft on {host}: upload the record first")
    plan = metadata_plan(rec, host)
    if plan["refused"]:
        raise GateError(";\n  ".join(plan["refused"]))
    if plan["metadata"] == "keep" and not plan["counts"]["upload"] and not plan["counts"]["replace"]:
        raise GateError("the draft already holds this package and metadata: nothing to upload")
    meta = _sent_metadata(rec, host)
    dep = client.update_metadata(dep_id, meta) if plan["metadata"] == "push" \
        else client.deposition(dep_id)
    remote = {f["name"]: f for f in client.files(dep_id)}
    sent = []
    for sc in rec.package.get("sidecars", []):
        f = remote.get(sc["name"])
        if f is not None and f["md5"] == sc["md5"]:
            continue
        client.put_file(dep["links"]["bucket"],
                        Path(sc.get("path") or rec.folder / sc["name"]), name=sc["name"])
        sent.append(sc["name"])
    refresh_remote(rec, client)
    diff = compare(rec, host)
    r.setdefault("uploads", []).append({
        "at": _now(), "kind": "metadata-only", "deposition_id": dep_id,
        "name": Path(rec.package["path"]).name, "bytes": int(rec.package.get("bytes", 0) or 0),
        "md5": rec.package["md5"], "metadata_digest": metadata_digest(rec),
        "package_sent": False, "sent": sent, "verified": not diff})
    rec._note("upload", deposition=dep_id, kind="metadata-only", md5=rec.package["md5"],
              differences=diff, host=host, sent=sent)
    if diff:
        raise RuntimeError(f"the swapped draft does not verify: {diff}")
    return r


def publish(rec: DepositRecord, client: ZenodoClient) -> dict:
    """Publish the draft -- irreversible, so gated on its own approval."""
    r = remote_view(rec, host_of(client.base))
    reasons = blockers(rec, for_publish=True, host=host_of(client.base))
    if reasons:
        raise GateError("not cleared for publishing:\n  " + "\n  ".join(reasons))
    d = client.publish(r["deposition_id"])
    r.update({"state": d.get("state"), "doi": d.get("doi", ""), "published_at": _now()})
    rec._note("publish", deposition=r["deposition_id"], doi=r.get("doi"))
    return r
