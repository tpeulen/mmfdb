"""Pack a reviewed record folder into the single archive that is uploaded."""

from __future__ import annotations

import hashlib
import re
import zipfile
from collections.abc import Iterable
from pathlib import Path

from .record import (
    BUNDLED,
    EDITABLE_METADATA_FILES,
    METADATA_FILES,
    METADATA_SEPARATE,
    DepositRecord,
    _now,
    archive_digest,
    content_files,
    package_mode,
)

# uploaded next to the zip so the record is readable without downloading it
SIDECAR_FILES = ("README.md", "metadata.cif")


def sidecar_names(separate: bool, previews: Iterable[str] = ()) -> tuple[str, ...]:
    """The files uploaded BESIDE the zip: the editable metadata -- plus, in
    the metadata-separate mode, the provenance and the checksum manifest
    (:data:`~mmfdb.deposit.record.PROVENANCE_METADATA_FILES`), so provenance
    stays editable and a regeneration never re-sends the raw archive -- and,
    in either mode, the record's declared *previews* (folder-relative paths;
    uploaded under their file names)."""
    return (tuple(METADATA_FILES) if separate else SIDECAR_FILES) + tuple(previews)

_MERMAID_HEADER = re.compile(r"^\s*graph\s+(TD|LR)\s*$", re.I)
_MERMAID_NODE = re.compile(r'^(\w+)(?:\[([^\]]*)\]|\(([^)]*)\)|\{([^}]*)\})?$')


def _parse_mermaid(text: str):
    """The subset the record layouts use: ``graph TD`` with ``A[Label] --> B``
    and ``A -.label.-> B`` edges. ``None`` when the text is beyond it."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not _MERMAID_HEADER.match(lines[0]):
        return None
    edge_re = re.compile(
        r"^(?P<a>\w+)(?P<as>\[[^\]]*\])?\s*"
        r"(?:(?P<arrow>-->)|(?P<darrow>-\.\s*(?P<dlab>.*?)\s*\.->))\s*"
        r"(?P<b>\w+)(?P<bs>\[[^\]]*\])?$")
    nodes, by_id = [], {}

    def node_of(nid, label=None):
        label = (label or "").strip().strip('[](){}\"\' ').replace("<br/>", "\n").replace("<br>", "\n").strip()
        if nid not in by_id:
            by_id[nid] = [nid, label or nid]
            nodes.append(by_id[nid])
        elif label:
            by_id[nid][1] = label
        return nid

    edges = []
    for ln in lines[1:]:
        m = edge_re.match(ln)
        if m:
            a = node_of(m.group("a"), m.group("as"))
            b = node_of(m.group("b"), m.group("bs"))
            edges.append((a, b, "dotted" if m.group("darrow") else "solid",
                          (m.group("dlab") or "").strip()))
            continue
        n = _MERMAID_NODE.match(ln)
        if n is None or (n.group(2) is None and n.group(3) is None and n.group(4) is None):
            return None
        node_of(n.group(1), n.group(2) or n.group(3) or n.group(4))
    if not edges:
        return None
    return {n[0]: n[1] for n in nodes}, edges


def _mermaid_ascii(text: str) -> str | None:
    """A CLI-style box-drawing tree: solid edges as the tree, dotted edges as
    ``└─▶ label: target`` cross-links. ``None`` when not renderable."""
    parsed = _parse_mermaid(text)
    if parsed is None:
        return None
    label_of, edges = parsed
    label_of = {k: v.replace("\n", " · ") for k, v in label_of.items()}
    children: dict[str, list[str]] = {}
    parent_of: dict[str, str] = {}
    cross: dict[str, list[tuple[str, str]]] = {}
    for s, d, st, lab in edges:
        if st == "dotted":
            cross.setdefault(s, []).append((d, lab))
        elif d not in parent_of:
            parent_of[d] = s
            children.setdefault(s, []).append(d)
        else:
            cross.setdefault(d, []).append((s, lab))
    roots = [n for n in label_of if n not in parent_of]
    if not roots:
        return None
    out: list[str] = []

    def emit(nid: str, my_prefix: str, connector: str, kids_prefix: str) -> None:
        out.append(my_prefix + connector + label_of.get(nid, nid))
        for dst, lab in cross.get(nid, []):
            tag = (lab or "uses").split(":")[0].strip()
            target = label_of.get(dst, dst).split(" · ")[0]
            out.append(kids_prefix + "└─▶ " + tag + ": " + target)
        kids = children.get(nid, [])
        for k, child in enumerate(kids):
            last = k == len(kids) - 1
            emit(child, kids_prefix, "└── " if last else "├── ",
                 kids_prefix + ("    " if last else "│   "))

    for k, r in enumerate(roots):
        if k:
            out.append("")
        emit(r, "", "", "")
    return "\n".join(out)


def refresh_sidecars(rec: DepositRecord, out_dir: str | Path | None = None,
                     separate: bool | None = None) -> list[dict]:
    """Re-read the sidecar files (their staged copies, bytes and md5s) without
    touching the archive.

    The sidecars are what is uploaded BESIDE the zip; in the metadata-separate
    package mode they carry the editable metadata AND the provenance
    (origins.json, manifest_sha256.csv), so a corrected README.md -- or a
    regeneration that rewrites provenance and manifest -- must reach the plan
    (and the draft) without a rebuild. Derived state only: the archive's own
    checksums and digest binding are unchanged. A sidecar whose file is gone
    is dropped; the external README is re-staged beside the archive (ASCII
    layout, no mermaid).

    *separate* selects the sidecar set (all metadata files vs. the editable
    two); ``None`` derives it from the package's recorded mode. The record's
    declared previews follow in either mode, each under its file name.
    """
    if separate is None:
        separate = package_mode(rec) == METADATA_SEPARATE
    if out_dir is None:
        out_dir = Path(rec.package["path"]).parent if rec.package.get("path") else None
        if out_dir is None:
            return []
    out_dir = Path(out_dir)
    sidecars = []
    for rel in sidecar_names(separate, rec.previews):
        sc = rec.folder / rel
        if not sc.is_file():
            continue
        name = sc.name
        if rel == "README.md" and out_dir is not None:
            staged = out_dir / f"{rec.name}.README.md"
            staged.write_text(external_readme_text(sc.read_text(encoding="utf-8")),
                              encoding="utf-8")
            data, path = staged.read_bytes(), staged
        else:
            data, path = sc.read_bytes(), sc
        sidecars.append({"name": name, "bytes": len(data),
                         "md5": hashlib.md5(data).hexdigest(), "path": str(path)})
    rec.package["sidecars"] = sidecars
    return sidecars


def external_readme_text(source: str) -> str:
    """The README as uploaded OUTSIDE the zip: repository pages do not render
    mermaid, so every mermaid block becomes an ASCII tree (the zip's README
    keeps the mermaid source)."""
    def swap(m: "re.Match[str]") -> str:
        tree = _mermaid_ascii(m.group(1))
        return "```\n" + tree + "\n```" if tree else m.group(0)
    return re.sub(r"```mermaid\n(.*?)```", swap, source, flags=re.S)


def build_package(rec: DepositRecord, out_dir: str | Path,
                  separate_metadata: bool = False) -> Path:
    """Write ``<out_dir>/<record>.zip`` (stored, one top folder) and record it.

    Stored rather than deflated: the payload is photon data that does not
    compress, and a stored archive can be checked and read member by member
    without inflating. The archive is tested after writing (every member's
    CRC); its size, MD5 (what the repository reports) and SHA-256 go into
    ``rec.package`` together with the item digest it was built from, so a
    later change to any item invalidates it.

    With *separate_metadata* the archive is built in the
    :data:`~mmfdb.deposit.record.METADATA_SEPARATE` mode: every metadata file
    stays OUT of the archive -- the editable metadata
    (:data:`~mmfdb.deposit.record.EDITABLE_METADATA_FILES`, README.md and
    metadata.cif) AND the provenance (``origins.json`` and the checksum
    manifest, :data:`~mmfdb.deposit.record.PROVENANCE_METADATA_FILES`) are
    uploaded beside it as sidecars. The manifest hashes the editable files, so
    regenerating metadata rewrites it; keeping it out of the archive is what
    makes a metadata-only regeneration never invalidate (or re-send) the raw
    archive. The record's declared previews
    (:attr:`~mmfdb.deposit.record.DepositRecord.previews`) stay out of it too
    and ride beside it: the package's digest binding covers the archive content only,
    the record's measurements and calibrations. The default builds the
    ``"bundled"`` archive every file goes into, as records always have.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{rec.name}.zip"
    tmp = target.with_suffix(".zip.tmp")
    skip = {*METADATA_FILES, *rec.previews} if separate_metadata else set()
    files = [p for p in content_files(rec.folder)
             if p.relative_to(rec.folder).as_posix() not in skip]
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
        for p in files:
            z.write(p, f"{rec.name}/{p.relative_to(rec.folder).as_posix()}")
    with zipfile.ZipFile(tmp) as z:
        bad = z.testzip()
        if bad is not None:
            raise RuntimeError(f"{tmp}: member {bad} failed its CRC check")
    tmp.replace(target)
    md5, sha = hashlib.md5(), hashlib.sha256()
    with open(target, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            md5.update(block)
            sha.update(block)
    sidecars = refresh_sidecars(rec, out_dir, separate=separate_metadata)
    mode = METADATA_SEPARATE if separate_metadata else BUNDLED
    rec.package = {"path": str(target), "bytes": target.stat().st_size, "files": len(files),
                   "md5": md5.hexdigest(), "sha256": sha.hexdigest(),
                   "built_at": _now(), "mode": mode, "sidecars": sidecars}
    rec.package["items_digest"] = archive_digest(rec)  # the mode counts: what the archive holds
    rec._note("package", path=str(target), md5=rec.package["md5"])
    return target
