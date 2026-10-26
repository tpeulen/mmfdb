"""The adapter contract: observations and selected facts with field provenance.

An adapter is the only place where project-specific knowledge lives: it reads
raw inputs (acquisition headers, logs, documents) and produces

* **observations** -- what the inputs literally say, each with its field
  provenance (where the value was read from), and
* **selected facts** -- the values the adapter puts forward for the record,
  each with a status (``verified``, ``unverified``, ``corrected``,
  ``unresolved``) and provenance that names its source and, when a fact
  follows a briefing correction, the exact briefing entries it followed.

The adapter also declares its **correction policy** per field.  The policy is
structural data, consumed by :func:`enforce_corrections` -- the framework
mechanism that keeps a header-only value from becoming a verified fact where
an owner briefing corrects that field.  Nothing anywhere scans phrases: the
enforcement reads provenance kinds, briefing applicability and citations, so
it works for any project and any wording.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .scientific_context import ContextStore

#: Where a value may come from.  ``header`` is an acquisition-time label --
#: exactly the kind of entry that may be stale (a laser swap, a relabeled
#: batch); ``correction`` marks a value taken from a briefing.
PROVENANCE_KINDS = ("header", "instrument_log", "document", "correction",
                    "derived", "adapter")

#: The lifecycle of a selected fact.
FACT_STATUSES = ("verified", "unverified", "corrected", "unresolved")


class AdapterError(ValueError):
    """An adapter produced a malformed observation, fact or policy."""


def observation(field: str, value: Any, kind: str, source: str, ref: str = "") -> dict:
    """What the input literally says.  No status: an observation is a quote."""
    provenance = _provenance(kind, source, ref)
    return {"field": field, "value": value, "provenance": provenance}


def fact(field: str, value: Any, status: str, kind: str, source: str, ref: str = "",
         briefing_entry_ids: list[str] | None = None) -> dict:
    """A selected fact with its status and full provenance."""
    if status not in FACT_STATUSES:
        raise AdapterError(f"fact status must be one of {FACT_STATUSES}, not {status!r}")
    provenance = _provenance(kind, source, ref)
    if briefing_entry_ids:
        provenance["briefing_entry_ids"] = list(briefing_entry_ids)
    return {"field": field, "value": value, "status": status, "provenance": provenance}


def _provenance(kind: str, source: str, ref: str = "") -> dict:
    if kind not in PROVENANCE_KINDS:
        raise AdapterError(f"provenance kind must be one of {PROVENANCE_KINDS}, not {kind!r}")
    if not str(source).strip():
        raise AdapterError("provenance needs a nonempty source")
    provenance = {"kind": kind, "source": source}
    if ref:
        provenance["ref"] = ref
    return provenance


class InputFile:
    """One named input as the pipeline opened it: raw bytes plus its origin."""

    def __init__(self, name: str, path: Path | None, data: bytes) -> None:
        self.name = name
        self.path = path
        self.data = data


@dataclass
class RunContext:
    """Everything an adapter may read: its inputs, the project's briefing
    store (the same briefing the reviewer later receives) and the project."""

    inputs: dict[str, InputFile]
    store: ContextStore
    project: Path


@dataclass
class AdapterResult:
    """What an adapter produces, before the pipeline enforces corrections."""

    adapter_id: str = ""
    adapter_version: str = ""
    #: What the inputs literally say (each with provenance).
    observations: list[dict] = field(default_factory=list)
    #: What the adapter puts forward (each with status and provenance).
    selected_facts: list[dict] = field(default_factory=list)
    #: Per field: ``{"header_trusted": bool}`` -- structural, not prose.
    correction_policy: dict[str, dict] = field(default_factory=dict)
    #: entry_id -> the effect the adapter claims applying that briefing had;
    #: the pipeline turns each into an acknowledgement receipt.
    effects: dict[str, dict] = field(default_factory=dict)
    #: Briefing entry ids that constrained the run (recorded on the packet).
    constraints: list[str] = field(default_factory=list)
    #: Evidence the run read (name -> bytes), hashed into the packet.
    evidence: dict[str, bytes] = field(default_factory=dict)
    #: Artifacts the run produced (name -> bytes), hashed into the packet.
    outputs: dict[str, bytes] = field(default_factory=dict)
    #: Unresolved fields the adapter itself declares.
    unresolved_fields: list[dict] = field(default_factory=list)


class Adapter:
    """Base class every project adapter implements.  Subclasses set ``id``,
    ``version`` and ``correction_policy``, and implement :meth:`observe`."""

    id: str = ""
    version: str = ""
    correction_policy: dict[str, dict] = {}

    def observe(self, ctx: RunContext) -> AdapterResult:
        raise NotImplementedError("an adapter must implement observe()")


def _applicable_owner_corrections(store: ContextStore,
                                  project: str = "") -> dict[str, list[dict]]:
    """Effective owner briefings per corrected field -- the corrections the
    mechanism enforces.  Owner input is authoritative; document readings are
    context the reviewer sees, not automatic overrides.

    Scope: an entry whose ``applies_to.records`` names records applies only to
    those records; an empty list is project-wide.  When the caller cannot name
    the project, a records-scoped entry stays applicable (fail closed: a
    possibly-applicable correction must not silently vanish).  The ``items``
    axis has no structural counterpart on a selected fact, so an items-scoped
    entry also stays applicable here -- the demotion routes the field to a
    person who can tie facts to items.  The schema has no date axis.
    """
    by_field: dict[str, list[dict]] = {}
    for e in store.effective():
        if (e.get("source") or {}).get("kind") != "owner":
            continue
        records = (e.get("applies_to") or {}).get("records") or []
        if records and project and project not in records:
            continue
        for f in (e.get("applies_to") or {}).get("fields") or []:
            by_field.setdefault(f, []).append(e)
    return by_field


def enforce_corrections(result: AdapterResult, store: ContextStore,
                        project: str = "") -> list[dict]:
    """Keep header-only values from becoming verified facts where a briefing
    corrects the field -- and report every field left unresolved.

    The mechanism is structural: for each selected fact, compare its
    provenance kind against the applicable owner corrections and the
    adapter's declared policy for that field.  A header-kind fact for a field
    an applicable owner briefing corrects is ALWAYS demoted to ``unresolved``
    -- citing the briefing does not make the header value itself trustworthy;
    the corrected value must be put forward as a ``correction``-kind fact that
    cites the correcting entries.  That is the one fact that survives, because
    its source is the briefing (independent evidence), not the unreliable
    header.  A ``correction``-kind fact must cite the entries too, or it is an
    untraceable claim.  Returns the unresolved field reports (also folded into
    ``result.unresolved_fields``).
    """
    corrections = _applicable_owner_corrections(store, project)
    unresolved: list[dict] = list(result.unresolved_fields)

    def demote(f: dict, reason: str, entry_ids: list[str]) -> None:
        f["status"] = "unresolved"
        unresolved.append({"field": f["field"], "value": f.get("value"),
                           "reason": reason, "entry_ids": entry_ids})

    for f in result.selected_facts:
        prov = f.get("provenance") or {}
        entries = corrections.get(f.get("field") or "", [])
        entry_ids = [e["entry_id"] for e in entries]
        cites = set(prov.get("briefing_entry_ids") or ())
        if prov.get("kind") == "header":
            if entries:
                prohibited = "; ".join(
                    (entries[0].get("prohibited_inference") or [])[:1])
                demote(f, "header-only value for a field corrected by briefing "
                          f"{', '.join(entry_ids)} -- citing the briefing does "
                          "not make the header value verified"
                          + (f" -- {prohibited}" if prohibited else ""), entry_ids)
            elif result.correction_policy.get(f["field"], {}).get("header_trusted") is False:
                demote(f, "the adapter's policy marks this header untrusted and no "
                          "owner briefing corrects the field", [])
        elif prov.get("kind") == "correction":
            if entries and not cites & set(entry_ids):
                demote(f, "correction provenance without a briefing reference -- "
                          "the citation is what makes the correction traceable", entry_ids)
    result.unresolved_fields = unresolved
    return unresolved
