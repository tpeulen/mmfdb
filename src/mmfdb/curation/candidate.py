"""The candidate execution packet: what a curation run did, hash-bound.

The packet is the durable record of one candidate run.  It persists, in one
canonical document:

* the exact **inputs**, **evidence** and **output** artifacts as sha256/bytes,
* the **context**: the briefing digest and the identity of every entry the run
  saw (a later revision therefore makes the packet detectably stale),
* the **receipts** acknowledging the applicable briefings, each citing the
  exact briefing digest, the entry digests and the claimed effect,
* the **adapter** id and version, the **applied constraints** (the briefing
  entries that constrained the run), the **unresolved fields**, and the
  **stage log**.

Stages (fail-closed, forward only)::

    generated -> machine_valid -> semantic_review_required -> (owner review)
                              \\-> owner_review_required
    any non-terminal stage -> rejected            rejected is terminal

``machine_valid`` says the packet is structurally sound (facts carry
provenance, receipts validate against the current briefing).  It never says
the content is scientifically right: that is what the semantic review stage
and the owner are for.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from .adapter import FACT_STATUSES, PROVENANCE_KINDS, AdapterResult
from .scientific_context import ContextStore, digest_obj, validate_receipt

PACKET_SCHEMA = "mmfdb.curation-candidate/1"

STAGES = ("generated", "machine_valid", "semantic_review_required",
          "rejected", "owner_review_required")

#: Which stage may follow which.  ``rejected`` is terminal; a human decision
#: moves a packet from ``owner_review_required`` back into review, never the
#: framework.
TRANSITIONS: dict[str, set[str]] = {
    "generated": {"machine_valid", "rejected"},
    "machine_valid": {"semantic_review_required", "owner_review_required", "rejected"},
    "semantic_review_required": {"owner_review_required", "rejected"},
    "owner_review_required": {"semantic_review_required", "rejected"},
    "rejected": set(),
}


class CandidateError(ValueError):
    """A stage transition or packet operation is not allowed."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _hash_bytes(data: bytes) -> dict:
    return {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def build_packet(result: AdapterResult, store: ContextStore, inputs: dict[str, dict],
                 receipts: list[dict], by: str = "") -> dict:
    """Assemble the packet for one run.  Stage ``generated``; the caller
    validates and advances."""
    return {
        "schema": PACKET_SCHEMA,
        "candidate_id": uuid.uuid4().hex[:12],
        "created_at": _now(),
        "created_by": by,
        "adapter": {"id": result.adapter_id, "version": result.adapter_version},
        "inputs": dict(inputs),
        "context": {"digest": store.context_digest(),
                    "entries": [{"entry_id": e["entry_id"], "version": e["version"],
                                 "digest": e["digest"]} for e in store.entries]},
        "receipts": list(receipts),
        "evidence": {k: _hash_bytes(v) for k, v in result.evidence.items()},
        "output": {k: _hash_bytes(v) for k, v in result.outputs.items()},
        "observations": list(result.observations),
        "selected_facts": list(result.selected_facts),
        "applied_constraints": list(result.constraints),
        "unresolved_fields": list(result.unresolved_fields),
        "stage": "generated",
        "stage_log": [{"at": _now(), "from": None, "to": "generated",
                       "reason": "packet assembled", "by": by}],
    }


def advance(packet: dict, stage: str, reason: str = "", by: str = "") -> None:
    """Move the packet to ``stage`` (a legal forward transition only)."""
    if stage not in STAGES:
        raise CandidateError(f"unknown stage {stage!r}")
    current = packet.get("stage")
    if current == "rejected":
        raise CandidateError("rejected is terminal: a rejected packet is never advanced")
    if stage not in TRANSITIONS.get(current or "", set()):
        raise CandidateError(f"illegal stage transition {current!r} -> {stage!r}")
    packet["stage"] = stage
    packet["stage_log"].append({"at": _now(), "from": current, "to": stage,
                                "reason": reason, "by": by})


def route(packet: dict, store: ContextStore) -> str:
    """Where the packet goes after machine validation: anything unresolved --
    an unresolved field or an unrevied contradiction in the briefing -- goes
    to a person; a clean packet waits for independent semantic review."""
    if packet.get("unresolved_fields") or store.conflicts():
        return "owner_review_required"
    return "semantic_review_required"


def machine_findings(packet: dict, store: ContextStore) -> list[str]:
    """Structural problems that keep a packet from ``machine_valid`` (empty =
    none).  Fails closed: an unknown provenance kind, a missing source, a
    receipt that does not validate against the CURRENT briefing, a packet
    assembled against a briefing that has since changed -- all are findings."""
    out: list[str] = []
    if packet.get("schema") != PACKET_SCHEMA:
        out.append(f"schema must be {PACKET_SCHEMA!r}")
    if packet.get("context", {}).get("digest") != store.context_digest():
        out.append("stale: the briefing changed since this packet was assembled "
                   f"(packet {str(packet.get('context', {}).get('digest'))[:12]}, "
                   f"current {store.context_digest()[:12]})")
    for kind, group in (("fact", packet.get("selected_facts") or []),
                        ("observation", packet.get("observations") or [])):
        for item in group:
            prov = item.get("provenance") or {}
            if prov.get("kind") not in PROVENANCE_KINDS:
                out.append(f"{kind} {item.get('field')!r}: provenance kind "
                           f"{prov.get('kind')!r} is not one of {PROVENANCE_KINDS}")
            if not str(prov.get("source", "")).strip():
                out.append(f"{kind} {item.get('field')!r}: provenance has no source")
            if kind == "fact" and item.get("status") not in FACT_STATUSES:
                out.append(f"fact {item.get('field')!r}: status "
                           f"{item.get('status')!r} is not one of {FACT_STATUSES}")
    for receipt in packet.get("receipts") or []:
        try:
            validate_receipt(store, receipt)
        except ValueError as exc:
            out.append(str(exc))
    return out


def packet_digest(packet: dict) -> str:
    """The canonical digest of the exact packet document."""
    return digest_obj(packet)


def save_packet(packet: dict, out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    p = out / f"{packet['candidate_id']}.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(packet, indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    tmp.replace(p)
    return p


def load_packet(path: str | Path) -> dict:
    packet = json.loads(Path(path).read_text(encoding="utf-8"))
    if packet.get("schema") != PACKET_SCHEMA:
        raise CandidateError(f"{path}: not a {PACKET_SCHEMA} packet "
                             f"({packet.get('schema')!r})")
    return packet


def packets_dir(project: str | Path) -> Path:
    """Where a project's packets live: beside the folder, never inside it."""
    project = Path(project)
    return project.parent / f"{project.name}.curation"


def newest_packet(project: str | Path) -> dict | None:
    """The newest packet of a project: by creation timestamp, ties broken by
    file mtime (two runs can land in the same second)."""
    candidates = []
    for p in sorted(packets_dir(project).glob("*.json")):
        try:
            candidates.append((p.stat().st_mtime_ns, load_packet(p)))
        except (CandidateError, ValueError, OSError):
            continue
    if not candidates:
        return None
    return max(candidates, key=lambda pair: pair[0])[1]
