"""The scientific context: immutable, versioned briefing entries and receipts.

Curation decisions rest on context that no acquisition header carries: what an
owner said, what a document says, what may not be inferred.  This module keeps
that context as **briefing entries** in an append-only store beside a project
folder (``<folder>.curation-context.json`` -- curation state, never shipped
with the data).

Design rules, each enforced where the decision is made:

* **Verbatim, never rewritten.**  An entry stores the exact statement and the
  exact source it was given.  Nothing here normalizes, summarizes or
  re-classifies a human statement; a curator's input is never downgraded to a
  weaker note.
* **Immutable and versioned.**  Stored entries are never edited.  A revision
  is a NEW version that must cite ``supersedes: <digest of the version it
  replaces>``; the whole history stays resolvable, and the context digest
  covers it, so any revision invalidates everything downstream.
* **Contradictions are kept, not resolved.**  Declared conflicts surface as
  they were written, and two effective entries that read the same field
  differently are flagged structurally (same field, differing accepted
  readings -- no phrase scanning).  Both entries stay effective; a human
  revises explicitly.
* **Receipts are claims, not proof.**  An acknowledgement receipt cites the
  exact briefing digest, the applicable entry digests, the effect it claims
  and its evidence links, and states its own limits: it does not prove the
  acknowledged behavior happened.  Receipt validation fails closed once the
  briefing changes.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
from pathlib import Path
from typing import Any

CONTEXT_SCHEMA = "mmfdb.curation-context/1"
RECEIPT_SCHEMA = "mmfdb.curation-receipt/1"

#: What an entry must carry.  Everything else is optional and round-trips
#: untouched (forward compatibility: unknown keys are never dropped).
REQUIRED_KEYS = ("entry_id", "statement", "source")

#: Applicability selectors; a selector list that is empty or absent means
#: "no restriction along this axis".
APPLIES_KEYS = ("records", "items", "fields")

RECEIPT_LIMITATIONS = (
    "A receipt records a claim of acknowledgement, the briefing digest it was "
    "made against and the effect it states; it does not prove the acknowledged "
    "behavior happened.",
    "Receipt validity is checked against the current briefing digest and entry "
    "digests only; it says nothing about the correctness of the claimed effect.",
)


def canonical_json(obj: Any) -> bytes:
    """The one canonical serialization every digest here is computed over
    (sorted keys, UTF-8, no escaped unicode) -- the same canonicalization the
    deposit semantic review uses over its evidence bundles."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")


def digest_obj(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def sidecar_path(folder: str | Path) -> Path:
    """Where a project's context lives: beside the folder, never inside it."""
    folder = Path(folder)
    return folder.parent / f"{folder.name}.curation-context.json"


class ContextError(ValueError):
    """A briefing entry, revision or receipt is malformed or inconsistent."""


def entry_digest(entry: dict) -> str:
    """The content digest of one entry version: everything but the stored
    digest and the volatile write timestamp (identical content, identical
    digest -- whoever wrote it down and when does not change the briefing)."""
    return digest_obj({k: v for k, v in entry.items() if k not in ("digest", "created_at")})


def validate_entry(entry: Any) -> None:
    """Validate one briefing entry against the contract (raises ContextError).

    The same rules :mod:`mmfdb.curation.schema` documents as JSON Schema --
    one contract, two renderings."""
    _check_entry(entry)


def _check_entry(entry: Any) -> None:
    if not isinstance(entry, dict):
        raise ContextError("a briefing entry must be a mapping")
    for key in REQUIRED_KEYS:
        if key not in entry or entry[key] is None:
            raise ContextError(f"a briefing entry needs a nonempty {key!r}")
    if not isinstance(entry["statement"], str) or not entry["statement"].strip():
        raise ContextError("a briefing entry needs a nonempty 'statement'")
    source = entry["source"]
    if not isinstance(source, dict) or not str(source.get("kind", "")).strip():
        raise ContextError("a briefing entry's source needs a nonempty 'kind'")
    applies = entry.get("applies_to")
    if applies is not None:
        if not isinstance(applies, dict) or set(applies) - set(APPLIES_KEYS):
            raise ContextError(f"applies_to must be a mapping over {APPLIES_KEYS}")
        for axis, values in applies.items():
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise ContextError(f"applies_to.{axis} must be a list of strings")
    for key in ("prohibited_inference", "unresolved_conflicts", "evidence_refs"):
        if key in entry and not isinstance(entry[key], list):
            raise ContextError(f"{key} must be a list")
    for ref in entry.get("evidence_refs") or []:
        if not isinstance(ref, dict) or not (ref.get("path") or ref.get("ref")):
            raise ContextError("an evidence_refs item needs a 'path' or a 'ref'")
    for conflict in entry.get("unresolved_conflicts") or []:
        if not isinstance(conflict, dict) or not str(conflict.get("description", "")).strip():
            raise ContextError("an unresolved_conflicts item needs a 'description'")


class ContextStore:
    """The append-only briefing store of one project folder."""

    def __init__(self, path: Path, entries: list[dict] | None = None) -> None:
        self._path = Path(path)
        self.entries: list[dict] = list(entries or [])

    # -- persistence -------------------------------------------------------------

    @classmethod
    def load(cls, folder: str | Path) -> "ContextStore":
        """Load the store of ``folder``; a folder without context is empty, not
        broken (records that never opted in keep working unchanged)."""
        p = sidecar_path(folder)
        if not p.is_file():
            return cls(p)
        d = json.loads(p.read_text(encoding="utf-8"))
        if d.get("schema") != CONTEXT_SCHEMA:
            raise ContextError(f"{p}: not a {CONTEXT_SCHEMA} store ({d.get('schema')!r})")
        if not isinstance(d.get("entries"), list):
            raise ContextError(f"{p}: 'entries' must be a list")
        return cls(p, d["entries"])

    @property
    def path(self) -> Path:
        return self._path

    def save(self) -> Path:
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"schema": CONTEXT_SCHEMA, "entries": self.entries},
                                  indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self._path)
        return self._path

    # -- the entries ---------------------------------------------------------------

    def add(self, entry: dict) -> dict:
        """Append one entry (or one explicit revision of an existing one).

        A revision MUST carry ``supersedes: <digest of the newest version>``
        -- human supersession is always explicit; the framework never replaces
        a statement on its own.
        """
        _check_entry(entry)
        entry_id = entry["entry_id"]
        supersedes = entry.get("supersedes")
        latest = self.latest(entry_id)
        if latest is None:
            if supersedes:
                raise ContextError(f"{entry_id}: supersedes names an unknown entry "
                                   "(a first version supersedes nothing)")
            version = 1
        else:
            if not supersedes:
                raise ContextError(
                    f"{entry_id}: revision without 'supersedes' -- state the exact digest "
                    f"of the version being replaced ({latest['digest'][:12]})")
            if supersedes != latest["digest"]:
                raise ContextError(
                    f"{entry_id}: supersedes {str(supersedes)[:12]} but the newest version "
                    f"is {latest['digest'][:12]} -- revise the current one, explicitly")
            version = int(latest["version"]) + 1
        stored = dict(entry)
        stored.pop("digest", None)
        stored["version"] = version
        stored["created_at"] = _now()
        stored["digest"] = entry_digest(stored)
        self.entries.append(stored)
        self.save()
        return stored

    def latest(self, entry_id: str) -> dict | None:
        found = None
        for e in self.entries:
            if e.get("entry_id") == entry_id:
                found = e
        return found

    def history(self, entry_id: str) -> list[dict]:
        return [e for e in self.entries if e.get("entry_id") == entry_id]

    def effective(self) -> list[dict]:
        """The newest version of every entry, in first-appearance order."""
        out: list[dict] = []
        seen: set[str] = set()
        for e in self.entries:
            if e.get("entry_id") not in seen:
                seen.add(e["entry_id"])
                out.append(e)
            else:
                out[[i for i, x in enumerate(out) if x["entry_id"] == e["entry_id"]][0]] = e
        return out

    def context_digest(self) -> str:
        """One digest over the identity chain of the WHOLE history: any append
        or revision changes it, so every receipt and report bound to it is
        invalidated together.  Identical histories give identical digests."""
        return digest_obj([{"entry_id": e["entry_id"], "version": e["version"],
                            "digest": e["digest"]} for e in self.entries])

    # -- contradictions ---------------------------------------------------------------

    def declared_conflicts(self) -> list[dict]:
        """The contradictions entries DECLARE (against headers, documents, shelf
        labels...).  Declaring one is how a briefing documents and adjudicates
        it: the owner's word supersedes the source it contradicts.  These ride
        with the briefing for the reviewer to see -- they are preserved
        verbatim -- but they do not block: there is nothing unresolved here.
        Blocking is for contradictions BETWEEN briefing entries
        (:meth:`conflicts`)."""
        out: list[dict] = []
        for e in self.effective():
            for c in e.get("unresolved_conflicts") or []:
                out.append({"kind": "declared", "entry": e["entry_id"],
                            "with": c.get("with", ""), "description": c["description"]})
        return out

    def conflicts(self) -> list[dict]:
        """The UNRESOLVED contradictions: two effective entries that read the
        same field with differing accepted interpretations.  Nothing here
        resolves anything -- both sides stay, the candidate routes to a person,
        and only an explicit revision settles it."""
        out: list[dict] = []
        readings: dict[str, list[dict]] = {}
        for e in self.effective():
            reading = str(e.get("accepted_interpretation") or "").strip()
            if not reading:
                continue
            for field in (e.get("applies_to") or {}).get("fields") or []:
                readings.setdefault(field, []).append(e)
        for field, entries in readings.items():
            if len(entries) < 2:
                continue
            if len({canonical_json(e["accepted_interpretation"]) for e in entries}) > 1:
                out.append({"kind": "readings", "field": field,
                            "entries": [e["entry_id"] for e in entries],
                            "description": f"differing accepted readings of {field!r}"})
        return out


# -- acknowledgement receipts ------------------------------------------------------

def acknowledge(store: ContextStore, entry_ids: list[str], *, effect: dict,
                evidence: list[dict], by: str) -> dict:
    """Build a receipt: the acknowledgment of the applicable briefings.

    It cites the exact briefing digest and the digest of every entry it
    acknowledges, and states the effect the acknowledger claims.  It is a
    record, not a proof -- the limitations travel inside it.
    """
    _check_effect(effect)
    if not isinstance(evidence, list) or not all(isinstance(e, dict) for e in evidence):
        raise ContextError("receipt evidence must be a list of mappings")
    if effect.get("applied") and not evidence:
        raise ContextError("a receipt claiming an effect must link its evidence")
    entries: dict[str, str] = {}
    for entry_id in entry_ids:
        e = store.latest(entry_id)
        if e is None:
            raise ContextError(f"receipt names unknown briefing entry {entry_id!r}")
        entries[entry_id] = e["digest"]
    return {"schema": RECEIPT_SCHEMA,
            "briefing_digest": store.context_digest(),
            "entries": entries,
            "effect": dict(effect),
            "evidence": list(evidence),
            "acknowledged_by": by,
            "at": _now(),
            "limitations": list(RECEIPT_LIMITATIONS)}


def _check_effect(effect: Any) -> None:
    if not isinstance(effect, dict) or not isinstance(effect.get("applied"), bool):
        raise ContextError("a receipt effect needs an 'applied' boolean")
    if not effect.get("how"):
        raise ContextError("a receipt effect needs a nonempty 'how'")
    if effect["applied"] and not effect.get("fields"):
        raise ContextError("a receipt claiming an effect must name the fields it touched")


def validate_receipt(store: ContextStore, receipt: dict) -> None:
    """Refuse any receipt that does not acknowledge exactly the CURRENT briefing.

    Fails closed: once the briefing changes (a new entry, an explicit
    revision), every receipt made against the old digest is void.
    """
    def bad(why: str) -> None:
        raise ContextError(f"refusing this receipt: {why}")

    if receipt.get("schema") != RECEIPT_SCHEMA:
        bad(f"schema must be {RECEIPT_SCHEMA!r}")
    if receipt.get("briefing_digest") != store.context_digest():
        bad("it acknowledges briefing digest "
            f"{str(receipt.get('briefing_digest'))[:12]}, the current one is "
            f"{store.context_digest()[:12]} -- acknowledge the CURRENT briefing")
    entries = receipt.get("entries")
    if not isinstance(entries, dict) or not entries:
        bad("it names no briefing entries")
    for entry_id, digest in entries.items():
        e = store.latest(entry_id)
        if e is None or e["digest"] != digest:
            bad(f"entry {entry_id!r} does not match the store (revised or unknown)")
    _check_effect(receipt.get("effect"))
    if not isinstance(receipt.get("evidence"), list):
        bad("receipt evidence must be a list")
    if list(receipt.get("limitations") or ()) != list(RECEIPT_LIMITATIONS):
        bad("limitations must state the format's limits verbatim (a receipt that "
            "claims more than a claim can prove is not installable)")
