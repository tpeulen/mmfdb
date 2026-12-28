"""A deposition record and its review state: ``<record>.deposit.json``.

A record is a folder that will be packed into ONE archive and uploaded as one
repository entry (a Zenodo deposition). Before anything leaves the machine a
person checks it, and this file is where that check is written down:

* ``items`` -- the units a reviewer judges: every measurement folder, every
  calibration folder, and the metadata files (README, flrCIF, provenance).
  Each carries where it came from, how many files and bytes it holds, a
  content digest, the ``flags`` that say why it needs a closer look (data added
  beyond the obvious, a role inferred rather than recorded) and its ``review``.
* ``review`` on an item is ``pending``, ``approved`` or ``rejected``, with who,
  when and a note. An approval is bound to the item's digest: when the content
  changes after approval, the item is pending again -- an approval of other
  bytes is not an approval of these.
* ``package`` -- the archive that is uploaded, with its size and checksums.
* ``remote`` -- what the repository holds after upload (deposition id, file
  names and MD5s), so local and remote can be compared at any time.

The file lives BESIDE the record folder (``records/<name>.deposit.json``), not
inside it, so the review is not shipped with the data.

:func:`blockers` is the gate every upload passes: it lists what still stands in
the way, and an upload proceeds only when it is empty.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = "mmfdb.deposit/1"
STATUSES = ("pending", "approved", "rejected")
ROLES = ("measurement", "calibration", "metadata", "other")

#: Files a record carries at its root; each is one metadata item.
METADATA_FILES = ("README.md", "metadata.cif", "origins.json", "manifest_sha256.csv")
#: The repository's own metadata (title, creators, description, license) is
#: reviewed like a file: it is what the world reads first about the data.
METADATA_ITEM = "Zenodo metadata"

#: The metadata a person keeps editing after the raw data is frozen. In the
#: metadata-separate package mode these files are NOT packed into the raw
#: archive -- they travel beside it as sidecars -- so correcting them never
#: invalidates (or re-sends) the raw archive.
EDITABLE_METADATA_FILES = ("README.md", "metadata.cif")

#: The provenance beside the data: where every unit came from
#: (``origins.json``) and the checksum manifest that verifies the record
#: (``manifest_sha256.csv``). The manifest hashes the editable files too, so
#: regenerating metadata changes it; the metadata-separate mode therefore
#: externalizes these beside the editable files: provenance stays editable
#: after the raw data is frozen, the external manifest stays deterministic
#: (sorted ``sha256  ./path`` lines) and verifiable against the record folder,
#: and a metadata-only regeneration never invalidates (or re-sends) the raw
#: archive. The record folder keeps every file, so the manifest still
#: describes the complete record once archive and sidecars are combined.
PROVENANCE_METADATA_FILES = ("origins.json", "manifest_sha256.csv")

#: How the upload archive is built (``rec.package["mode"]``). ``"bundled"`` --
#: the default, also for packages recorded before modes existed -- packs every
#: file, the editable metadata included. ``"metadata-separate"`` packs the raw
#: record content (measurements, calibrations) and leaves every metadata file
#: to the sidecars -- the editable files AND the provenance (origins.json,
#: manifest_sha256.csv): a metadata-only regeneration then never touches the
#: raw archive.
BUNDLED = "bundled"
METADATA_SEPARATE = "metadata-separate"

#: The item group of a declared preview (:attr:`DepositRecord.previews`).
PREVIEW_GROUP = "preview"


#: Files an operating system leaves in folders it shows (Finder, Explorer,
#: Spotlight). Browsing a record to check it must not change what is
#: reviewed or shipped, so these are neither scanned nor packed.
OS_CLUTTER = frozenset({".DS_Store", "Thumbs.db", "desktop.ini", ".localized", "Icon\r"})
OS_CLUTTER_DIRS = frozenset({".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
                             "__MACOSX"})


def is_clutter(path: Path) -> bool:
    """Whether *path* is operating-system clutter rather than record content."""
    return (path.name in OS_CLUTTER or path.name.startswith("._")
            or any(part in OS_CLUTTER_DIRS for part in path.parts))


def content_files(base: Path) -> list[Path]:
    """Every file under *base* that is record content, sorted."""
    return sorted(p for p in base.rglob("*") if p.is_file() and not is_clutter(p))


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _reviewer() -> str:
    return os.environ.get("MMFDB_REVIEWER") or os.environ.get("USER") or "unknown"


def file_digest(path: Path, algorithm: str = "sha256") -> str:
    """Hex digest of one file, read in blocks."""
    h = hashlib.new(algorithm)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def tree_digest(root: Path, files: Iterable[Path]) -> str:
    """Digest of a set of files: their relative paths and sha256s, in order."""
    h = hashlib.sha256()
    for p in sorted(files):
        h.update(f"{p.relative_to(root).as_posix()}\0{file_digest(p)}\n".encode())
    return h.hexdigest()


@dataclass
class Review:
    """One reviewer decision. ``digest`` is what was looked at."""

    status: str = "pending"
    by: str = ""
    at: str = ""
    note: str = ""
    digest: str = ""

    def to_dict(self) -> dict:
        return {"status": self.status, "by": self.by, "at": self.at, "note": self.note,
                "digest": self.digest}

    @classmethod
    def from_dict(cls, d: dict | None) -> Review:
        d = d or {}
        return cls(**{k: str(d.get(k, "")) for k in ("status", "by", "at", "note", "digest")}
                   ) if d else cls()


@dataclass
class Item:
    """A unit of review: a folder (or a metadata file) of the record."""

    id: str
    role: str
    group: str = ""
    description: str = ""
    origin: str = ""
    files: int = 0
    bytes: int = 0
    digest: str = ""
    flags: list[str] = field(default_factory=list)
    #: What a machine check found wrong (e.g. dictionary conformance). Unlike a
    #: flag, an error blocks the upload whatever the review says.
    errors: list[str] = field(default_factory=list)
    #: A measurement's calibrations, by item id: what its container links to
    #: (``_mmfdb_calibration``), else what the builder says. One calibration is
    #: used by every measurement of its day and stored once.
    uses: list[str] = field(default_factory=list)
    review: Review = field(default_factory=Review)

    @property
    def status(self) -> str:
        """The effective status: an approval of other content counts as pending."""
        if self.review.status == "approved" and self.review.digest != self.digest:
            return "pending"
        return self.review.status or "pending"

    def to_dict(self) -> dict:
        return {"id": self.id, "role": self.role, "group": self.group,
                "description": self.description, "origin": self.origin, "files": self.files,
                "bytes": self.bytes, "digest": self.digest, "flags": list(self.flags),
                "errors": list(self.errors), "uses": list(self.uses),
                "review": self.review.to_dict()}

    @classmethod
    def from_dict(cls, d: dict) -> Item:
        return cls(id=d["id"], role=d.get("role", "other"), group=d.get("group", ""),
                   description=d.get("description", ""), origin=d.get("origin", ""),
                   files=int(d.get("files", 0)), bytes=int(d.get("bytes", 0)),
                   digest=d.get("digest", ""), flags=list(d.get("flags", [])),
                   errors=list(d.get("errors", [])), uses=list(d.get("uses", [])),
                   review=Review.from_dict(d.get("review")))


@dataclass
class DepositRecord:
    """The review state of one record folder, persisted as ``<folder>.deposit.json``."""

    folder: Path
    title: str = ""
    metadata: dict = field(default_factory=dict)
    items: list[Item] = field(default_factory=list)
    package: dict = field(default_factory=dict)
    remote: dict = field(default_factory=dict)
    publish: Review = field(default_factory=Review)
    log: list[dict] = field(default_factory=list)
    #: Where hand-added data came from, per item id (shown as its origin, never shipped).
    sources: dict[str, list[str]] = field(default_factory=dict)
    #: The record's semantic review policy (opt-in; see
    #: :mod:`~mmfdb.deposit.semantic_review`). Empty for records that never
    #: opted in -- the generic gates are unchanged for them.
    review_policy: dict = field(default_factory=dict)
    #: Additional public files the record declares -- e.g. preview images of
    #: the data, ``previews/preview_<day>.png`` -- as paths relative to the
    #: folder. Each is an item of its own (reviewed, checksummed) and is
    #: uploaded BESIDE the archive under its file name, like README.md; in
    #: the metadata-separate mode it is never packed, so replacing a preview
    #: never invalidates (or re-sends) the raw archive. Empty for records that
    #: declare none (their package is unchanged).
    previews: list[str] = field(default_factory=list)

    # -- persistence -------------------------------------------------------------

    @property
    def name(self) -> str:
        return self.folder.name

    @property
    def path(self) -> Path:
        """Where the review state lives: beside the folder, never inside it."""
        return self.folder.parent / f"{self.folder.name}.deposit.json"

    def to_dict(self) -> dict:
        out = {"schema": SCHEMA, "record": self.name, "title": self.title,
               "metadata": self.metadata, "items": [i.to_dict() for i in self.items],
               "package": self.package, "remote": self.remote,
               "publish": self.publish.to_dict(), "log": self.log, "sources": self.sources,
               "review_policy": self.review_policy}
        if self.previews:  # records without previews keep their file unchanged
            out["previews"] = list(self.previews)
        return out

    def save(self) -> Path:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.path)
        return self.path

    @classmethod
    def load(cls, folder: str | Path) -> DepositRecord:
        folder = Path(folder)
        if folder.name.endswith(".deposit.json"):
            folder = folder.with_name(folder.name[: -len(".deposit.json")])
        d = json.loads((folder.parent / f"{folder.name}.deposit.json").read_text(encoding="utf-8"))
        if d.get("schema") != SCHEMA:
            raise ValueError(f"{folder}: not a {SCHEMA} record ({d.get('schema')!r})")
        return cls(folder=folder, title=d.get("title", ""), metadata=d.get("metadata", {}),
                   items=[Item.from_dict(i) for i in d.get("items", [])],
                   package=d.get("package", {}), remote=_migrate_remote(d.get("remote", {})),
                   publish=Review.from_dict(d.get("publish")), log=d.get("log", []),
                   sources=d.get("sources", {}),
                   review_policy=d.get("review_policy", {}),
                   previews=list(d.get("previews", [])))

    # -- the items ---------------------------------------------------------------

    def item(self, item_id: str) -> Item:
        for i in self.items:
            if i.id == item_id:
                return i
        raise KeyError(item_id)

    def _note(self, event: str, **kw: Any) -> None:
        self.log.append({"at": _now(), "by": _reviewer(), "event": event, **kw})

    def set_review(self, item_id: str, status: str, note: str = "", by: str = "") -> Item:
        """Record a reviewer's decision on one item, bound to its current digest."""
        if status not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}, not {status!r}")
        it = self.item(item_id)
        it.review = Review(status=status, by=by or _reviewer(), at=_now(), note=note,
                           digest=it.digest if status != "pending" else "")
        self._note("review", item=item_id, status=status, note=note)
        return it

    def approve(self, item_id: str, note: str = "", by: str = "") -> Item:
        return self.set_review(item_id, "approved", note, by)

    def reject(self, item_id: str, note: str = "", by: str = "") -> Item:
        return self.set_review(item_id, "rejected", note, by)

    def approve_publish(self, note: str = "", by: str = "") -> Review:
        """Approve publishing THIS package (bound to its MD5; a rebuild voids it)."""
        if not self.package.get("md5"):
            raise ValueError("no package to approve for publishing")
        self.publish = Review(status="approved", by=by or _reviewer(), at=_now(), note=note,
                              digest=self.package["md5"])
        self._note("publish approval", md5=self.package["md5"], note=note)
        return self.publish

    def counts(self) -> dict[str, int]:
        out = dict.fromkeys(STATUSES, 0)
        for i in self.items:
            out[i.status] += 1
        return out


def _folder_items(root: Path, top: str) -> list[Path]:
    base = root / top
    return sorted(base.iterdir()) if base.is_dir() else []


def origins_describer(folder: str | Path) -> Callable[[str], dict]:
    """Describe items from the record's ``origins.json`` (origin + content), if any.

    The provenance a record ships already says where each folder came from;
    the reviewer should see the same text, not a second copy of it.
    """
    try:
        loc = json.loads((Path(folder) / "origins.json").read_text(encoding="utf-8")).get("original_locations", {})
    except (FileNotFoundError, ValueError):
        loc = {}

    def describe(item_id: str) -> dict:
        d = loc.get(item_id) or {}
        return {k: v for k, v in (("origin", d.get("server", "")),
                                  ("description", d.get("content", ""))) if v}

    return describe


def linked_calibrations(record: Path, measurement: Path) -> list[str] | None:
    """The calibration items a measurement's container links to, or ``None``.

    Read from the ``_mmfdb_calibration.<n>.path`` tags of the measurement's
    ``.mmfdb.pto`` (relative to the container). ``None`` when there is no
    container, no tttrlib to read it, or no links -- the builder's word stands.
    """
    containers = sorted(measurement.glob("*.mmfdb.pto")) if measurement.is_dir() else []
    if not containers:
        return None
    try:
        import tttrlib
    except ImportError:
        return None
    out: list[str] = []
    f = tttrlib.PtoFile()
    if not f.open(str(containers[0])):
        return None
    try:
        while True:
            path = tttrlib.pto_tag(f, 0, f"_mmfdb_calibration.{len(out)}.path")
            if not path:
                break
            target = (containers[0].parent / str(path)).resolve()
            try:
                out.append(target.relative_to(record.resolve()).as_posix())
            except ValueError:
                out.append(str(path))
    finally:
        f.close()
    return out or None


def check_previews(folder: Path, previews: Iterable[str]) -> list[str]:
    """The validated preview declaration: relative paths of existing files
    inside *folder*, outside the data units, each with a file name of its own
    (it is uploaded under that name, beside the archive and the metadata
    files). Raises :class:`ValueError` naming the first problem."""
    out: list[str] = []
    names = set(METADATA_FILES)
    root = folder.resolve()
    for rel in previews:
        rel = Path(rel).as_posix()
        p = (folder / rel).resolve()
        if Path(rel).is_absolute() or not p.is_relative_to(root) or p == root:
            raise ValueError(f"preview {rel!r}: must be a path inside the record folder")
        rel = p.relative_to(root).as_posix()
        if rel.split("/", 1)[0] in ("measurements", "calibrations"):
            raise ValueError(f"preview {rel!r}: measurements/ and calibrations/ hold data "
                             "units, not previews")
        if not p.is_file():
            raise ValueError(f"preview {rel!r}: file missing")
        if p.name in names:
            raise ValueError(f"preview {rel!r}: another file beside the archive has the "
                             f"same name ({p.name})")
        names.add(p.name)
        out.append(rel)
    return out


def scan(folder: str | Path, describe: Callable[[str], dict] | None = None,
         title: str = "", metadata: dict | None = None,
         flags: dict[str, list[str]] | None = None,
         previews: Iterable[str] | None = None) -> DepositRecord:
    """Build (or refresh) the review state of a record folder.

    Items are every ``measurements/<x>``, every ``calibrations/<group>/<x>``,
    and each root metadata file. ``describe(item_id)`` may supply ``group``,
    ``description``, ``origin`` and ``flags`` for an item (default: the
    record's ``origins.json``); ``flags`` maps item ids to the reasons a
    reviewer must look closer -- the builder's knowledge, kept out of the
    shipped files. *previews* declares the record's preview files
    (:attr:`DepositRecord.previews`; ``None`` keeps the stored declaration):
    each is an item of group ``"preview"``. Existing reviews are
    kept; an item whose digest changed shows as pending again (see
    :attr:`Item.status`), and an item that disappeared is dropped and logged.
    """
    folder = Path(folder)
    if describe is None:
        describe = origins_describer(folder)
    try:
        rec = DepositRecord.load(folder)
    except FileNotFoundError:
        rec = DepositRecord(folder=folder)
    if title:
        rec.title = title
    if metadata is not None:
        rec.metadata = metadata
    if previews is not None:
        rec.previews = check_previews(folder, previews)
    else:
        rec.previews = check_previews(folder, rec.previews)
    old = {i.id: i for i in rec.items}
    units: list[tuple[str, str, str, list[Path]]] = []
    for m in _folder_items(folder, "measurements"):
        if m.is_dir():
            units.append((f"measurements/{m.name}", "measurement", "", content_files(m)))
    for g in _folder_items(folder, "calibrations"):
        for c in sorted(g.iterdir()) if g.is_dir() else []:
            if c.is_dir():
                units.append((f"calibrations/{g.name}/{c.name}", "calibration", g.name,
                              content_files(c)))
    for name in METADATA_FILES:
        p = folder / name
        if p.is_file():
            units.append((name, "metadata", "", [p]))
    for rel in rec.previews:
        units.append((rel, "metadata", PREVIEW_GROUP, [folder / rel]))
    covered = {p for *_, files in units for p in files}
    stray = [p for p in content_files(folder) if p not in covered]
    items = []
    for item_id, role, group, files in units:
        it = old.get(item_id) or Item(id=item_id, role=role, group=group)
        it.role, it.group = role, group or it.group
        it.files = len(files)
        it.bytes = sum(p.stat().st_size for p in files)
        it.digest = tree_digest(folder, files)
        if describe is not None:
            extra = describe(item_id) or {}
            it.description = extra.get("description", it.description)
            it.origin = extra.get("origin", it.origin)
            it.group = extra.get("group", it.group)
            it.flags = list(extra.get("flags", it.flags))
            it.uses = list(extra.get("uses", it.uses))
        if role == "measurement":
            linked = linked_calibrations(folder, folder / item_id)
            if linked is not None:
                it.uses = linked
        if flags is not None:
            it.flags = list(flags.get(item_id, []))
        items.append(it)
    if stray:
        it = old.get("(unassigned files)") or Item(id="(unassigned files)", role="other")
        it.files, it.bytes = len(stray), sum(p.stat().st_size for p in stray)
        it.digest = tree_digest(folder, stray)
        it.description = ", ".join(p.relative_to(folder).as_posix() for p in stray[:5])
        it.flags = ["files outside measurements/, calibrations/ and the metadata files"]
        items.append(it)
    meta = old.get(METADATA_ITEM) or Item(id=METADATA_ITEM, role="metadata")
    if flags is not None:
        meta.flags = list(flags.get(METADATA_ITEM, []))
    items.append(meta)
    for it in items:
        if not it.origin and rec.sources.get(it.id):
            it.origin = ", ".join(rec.sources[it.id])
        if it is not meta:
            it.errors = check_item(folder, it, rec)
    for gone in set(old) - {i.id for i in items}:
        rec._note("item removed", item=gone)
    rec.items = items
    refresh_metadata_item(rec)
    if rec.package.get("path"):
        # the sidecars ride beside the archive: a metadata edit must reach the
        # upload plan without a rebuild (their bytes and md5s are derived state)
        from .package import refresh_sidecars

        refresh_sidecars(rec)
    rec._note("scan", items=len(items))
    return rec


def refresh_metadata_item(rec: DepositRecord) -> Item:
    """Bring the :data:`METADATA_ITEM` in line with :attr:`DepositRecord.metadata`.

    Cheap (no file is read), so an editor calls it on every change; its
    approval holds only while the digest of the metadata is the approved one.
    """
    try:
        meta = rec.item(METADATA_ITEM)
    except KeyError:
        meta = Item(id=METADATA_ITEM, role="metadata")
        rec.items.append(meta)
    text = json.dumps(rec.metadata, sort_keys=True, ensure_ascii=False)
    meta.files, meta.bytes = 0, len(text.encode())
    meta.digest = hashlib.sha256(text.encode()).hexdigest()
    meta.description = "title, creators, description, license and keywords the deposition carries"
    meta.errors = check_item(rec.folder, meta, rec)
    return meta


def check_item(folder: Path, item: Item, rec: DepositRecord | None = None) -> list[str]:
    """Machine checks of one item.

    ``metadata.cif`` must conform to the dictionaries; the Zenodo metadata must
    be a complete deposition (:func:`mmfdb.deposit.compose.zenodo_problems`).
    """
    if item.id == METADATA_ITEM:
        from .compose import zenodo_problems

        return zenodo_problems(rec.metadata if rec is not None else {})
    if item.id != "metadata.cif":
        return []
    from mmfdb.schema.cif_validate import validate_cif

    problems = validate_cif((folder / "metadata.cif").read_text(encoding="utf-8"))
    return [str(p) for p in problems]


#: The keys that make a flat remote dict carry deposition state (ids a host
#: would act on), as opposed to harmless display leftovers.
_DEPOSITION_KEYS = frozenset({"deposition_id", "doi", "state", "files", "uploads",
                              "published", "reserved_doi", "reserved_at", "published_at"})


def _migrate_remote(remote: dict) -> dict:
    """A legacy flat remote dict is quarantined -- never attributed to a host.

    A flat sidecar does not say which repository its deposition ids belong to.
    Guessing (the sandbox: every flat sidecar written so far was a sandbox
    trial run) would replay production ids against sandbox.zenodo.org and the
    other way round -- :func:`mmfdb.deposit.upload` would PUT metadata to, and
    delete files from, a draft on the wrong server. So the state moves
    verbatim under ``remote["_legacy"]``, no host view sees it, and the safe
    behaviour follows: an upload starts a fresh draft, publishing reads "not
    uploaded". :func:`migrate_remote` attaches the state to an explicitly
    named host.
    """
    if "hosts" in remote or "_legacy" in remote or not _DEPOSITION_KEYS & remote.keys():
        return remote
    return {"_legacy": remote, "hosts": {}}


def migrate_remote(rec: DepositRecord, host: str, note: str = "") -> dict:
    """Attach a quarantined legacy remote state to one explicitly named host.

    The one deliberate host attribution (a sidecar written before the remote
    state was kept per host): the state moves verbatim into
    ``rec.remote["hosts"][host]``, the log records the decision, and the
    record should be saved. Refused -- the record left unchanged -- when
    there is no legacy state, when *host* is not one of the two Zenodo
    repositories, or when that host already holds state (never overwritten).
    """
    from .zenodo import PRODUCTION_HOST, SANDBOX_HOST

    if host not in (PRODUCTION_HOST, SANDBOX_HOST):
        raise ValueError(f"unknown host {host!r}: migrate to {PRODUCTION_HOST!r} "
                         f"or {SANDBOX_HOST!r}")
    legacy = rec.remote.get("_legacy")
    if not legacy:
        raise ValueError(f"{rec.name}: no legacy remote state to migrate")
    hosts = rec.remote.setdefault("hosts", {})
    if hosts.get(host):
        raise ValueError(f"{rec.name}: {host} already holds remote state "
                         f"(deposition {hosts[host].get('deposition_id')}); "
                         "not overwriting it")
    hosts[host] = legacy
    del rec.remote["_legacy"]
    rec._note("remote migrated", host=host, deposition_id=legacy.get("deposition_id"),
              note=note)
    return legacy


def blockers(rec: DepositRecord, for_publish: bool = False, host: str = "zenodo.org") -> list[str]:
    """Everything that stands between this record and an upload (empty = go).

    Every item approved (at its current content), a package that exists and
    still matches its recorded checksum, and -- for records whose policy
    opted in (:mod:`~mmfdb.deposit.semantic_review`) -- a current, passing
    independent semantic review of the exported artifacts. For publishing,
    additionally a remote draft whose files match the package and an explicit
    publish approval. A passing semantic review never *clears* anything: it
    only satisfies its own requirement, never the owner approvals.
    """
    from .semantic_review import gate_findings

    out = []
    if not rec.items:
        out.append("record has no items (scan it first)")
    for i in rec.items:
        if i.errors:
            out.append(f"{i.id}: {len(i.errors)} error(s), e.g. {i.errors[0]}")
        if i.status != "approved":
            stale = i.review.status == "approved"
            out.append(f"{i.id}: {'changed since approval' if stale else i.status}")
    pkg = rec.package
    zp = Path(pkg.get("path", "")) if pkg.get("path") else None
    if zp is None:
        out.append("no package built")
    elif not zp.is_file():
        out.append(f"package missing: {zp}")
    elif zp.stat().st_size != int(pkg.get("bytes", -1)):
        out.append("package changed since it was built")
    elif pkg.get("items_digest") != archive_digest(rec):
        out.append("package predates the current item content (rebuild it)")
    out.extend(gate_findings(rec))
    from .curation_gate import gate_findings as curation_gate_findings

    out.extend(curation_gate_findings(rec))
    if for_publish:
        from .zenodo import remote_view
        r = remote_view(rec, host)
        files = {f.get("name"): f for f in r.get("files", [])}
        if not r.get("deposition_id"):
            out.append("not uploaded")
        elif zp is not None and files.get(zp.name, {}).get("md5") != pkg.get("md5"):
            out.append("remote file does not match the package")
        if rec.publish.status != "approved" or rec.publish.digest != pkg.get("md5"):
            out.append("publishing not approved for this package")
    return out


def items_digest(rec: DepositRecord) -> str:
    """One digest over all item digests: what a package was built from.

    The Zenodo metadata is not in the archive, so editing it does not ask for
    a new package -- only for its own review.
    """
    h = hashlib.sha256()
    for i in sorted((i for i in rec.items if i.id != METADATA_ITEM), key=lambda i: i.id):
        h.update(f"{i.id}\0{i.digest}\n".encode())
    return h.hexdigest()


def package_mode(rec: DepositRecord) -> str:
    """How this record's archive is built: :data:`BUNDLED` unless the package
    says otherwise (a package recorded before modes existed is bundled)."""
    return rec.package.get("mode") or BUNDLED


def archive_digest(rec: DepositRecord) -> str:
    """One digest over the items whose content the archive packs.

    In the bundled package mode that is every item but the Zenodo metadata
    (== :func:`items_digest`). In the metadata-separate mode every metadata
    file is left out as well -- the editable files, the provenance and the
    declared previews ride beside the archive as sidecars, so editing (or
    regenerating) them cannot invalidate (or re-send) the raw archive.
    """
    if package_mode(rec) != METADATA_SEPARATE:
        return items_digest(rec)
    skip = {METADATA_ITEM, *METADATA_FILES, *rec.previews}
    h = hashlib.sha256()
    for i in sorted((i for i in rec.items if i.id not in skip), key=lambda i: i.id):
        h.update(f"{i.id}\0{i.digest}\n".encode())
    return h.hexdigest()
