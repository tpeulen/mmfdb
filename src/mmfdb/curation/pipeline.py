"""The pipeline: one ``run()`` for the API and the CLI alike.

:func:`run` is the whole curation contract in one call:

1. load the project's briefing store (empty if the project has none),
2. hash the inputs,
3. let the adapter produce observations and selected facts,
4. enforce the correction policy against the briefing -- structurally, so a
   header-only value under an owner correction never becomes a verified fact,
5. turn each acknowledged briefing into a receipt (citing the exact briefing
   digest, entry digests, the claimed effect and its evidence),
6. assemble, machine-validate and route the candidate packet
   (``semantic_review_required``, or ``owner_review_required`` when fields
   are unresolved or the briefing itself holds contradictions),
7. persist the packet beside the project folder and return it.

:func:`check_status` is the read side the CLI, the deposit gate and any
caller share: it says whether the newest packet acknowledges the CURRENT
briefing, which fields are unresolved and which briefings went
unacknowledged.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .adapter import Adapter, InputFile, RunContext, enforce_corrections
from .candidate import (advance, build_packet, load_packet, machine_findings,
                        newest_packet, packets_dir, route, save_packet)
from .scientific_context import ContextStore, acknowledge, digest_obj


def _input_entry(name: str, src) -> tuple[dict, bytes]:
    if isinstance(src, (bytes, bytearray)):
        data = bytes(src)
        entry = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                 "path": name}
        return entry, data
    path = Path(src)
    data = path.read_bytes()
    return ({"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
             "path": str(path)}, data)


def declared_conflicts(store: ContextStore) -> list[dict]:
    return store.declared_conflicts()


def applicable_entries(store: ContextStore, project_name: str) -> list[dict]:
    """The effective briefings that apply to this project: every entry whose
    record selector is empty (project-wide) or names this project."""
    out = []
    for e in store.effective():
        records = (e.get("applies_to") or {}).get("records") or []
        if not records or project_name in records:
            out.append(e)
    return out


def run(adapter: Adapter, project: str | Path, inputs: dict | None = None,
        *, out_dir: str | Path | None = None, by: str = "") -> dict:
    """Run one candidate and persist its packet.  Returns the packet dict."""
    project = Path(project)
    store = ContextStore.load(project)
    opened, inputs_meta = {}, {}
    for name, src in (inputs or {}).items():
        entry, data = _input_entry(name, src)
        inputs_meta[name] = entry
        opened[name] = InputFile(
            name, None if isinstance(src, (bytes, bytearray)) else Path(src), data)
    result = adapter.observe(RunContext(inputs=opened, store=store, project=project))

    unresolved = enforce_corrections(result, store, project.name)

    evidence_links = [{"ref": name, "sha256": hashlib.sha256(data).hexdigest()}
                      for name, data in result.evidence.items()]
    receipts = []
    for entry_id, effect in result.effects.items():
        receipts.append(acknowledge(store, [entry_id], effect=effect,
                                    evidence=evidence_links or [{"ref": "adapter run"}],
                                    by=by or result.adapter_id))

    packet = build_packet(result, store, inputs_meta, receipts, by=by or result.adapter_id)
    packet["unresolved_fields"] = unresolved
    findings = machine_findings(packet, store)
    if findings:
        advance(packet, "rejected", findings[0], by)
    else:
        advance(packet, "machine_valid", "structural checks pass", by)
        advance(packet, route(packet, store),
                "unresolved fields or briefing conflicts need a person"
                if packet["unresolved_fields"] or store.conflicts()
                else "awaiting independent semantic review", by)
    save_packet(packet, out_dir or packets_dir(project))
    return packet


def check_status(project: str | Path, packet_path: str | Path | None = None) -> dict:
    """Read-side contract: is the newest candidate current, acknowledged and clean?

    ``ok`` is true only when nothing stands out: no contradiction left in the
    briefing, the newest packet matches the CURRENT briefing digest, its
    receipts validate, every applicable briefing is acknowledged, and nothing
    is unresolved or rejected.  Anything else is a finding, never a PASS.
    """
    project = Path(project)
    store = ContextStore.load(project)
    findings: list[str] = []
    conflicts = store.conflicts()  # unresolved contradictions: blocking
    declared = store.declared_conflicts()  # documented-and-adjudicated: visible
    for c in conflicts:
        findings.append(f"unresolved contradiction in the briefing ({c['kind']}): "
                        f"{c['description']}")
    packet = load_packet(packet_path) if packet_path else newest_packet(project)
    packets = []
    if packet is None:
        findings.append("no candidate packet: run the curation pipeline first")
    else:
        packets.append({"candidate_id": packet["candidate_id"],
                        "stage": packet["stage"],
                        "digest": digest_obj(packet),
                        "context_digest": packet["context"]["digest"]})
        if packet["context"]["digest"] != store.context_digest():
            findings.append("stale: the briefing changed since this packet was assembled "
                            f"({packet['context']['digest'][:12]} -> "
                            f"{store.context_digest()[:12]}); run the pipeline again")
        try:
            findings.extend(machine_findings(packet, store))
        except (KeyError, TypeError) as exc:
            findings.append(f"packet unreadable: {exc}")
        acknowledged = {list(r.get("entries", {}))[0] for r in packet.get("receipts", [])
                        if r.get("entries")}
        for e in applicable_entries(store, project.name):
            if e["entry_id"] not in acknowledged:
                findings.append(f"unacknowledged briefing {e['entry_id']!r} applies to "
                                "this project -- the adapter must acknowledge it with a "
                                "receipt stating its effect")
        if packet.get("unresolved_fields"):
            fields = ", ".join(sorted({u["field"] for u in packet["unresolved_fields"]}))
            findings.append(f"unresolved fields ({fields}) -- owner review required, "
                            "the values are not established")
        if packet["stage"] == "rejected":
            findings.append(f"rejected: {packet['stage_log'][-1].get('reason', '')}")
    return {"project": project.name,
            "context_digest": store.context_digest(),
            "context_entries": len(store.entries),
            "conflicts": conflicts,
            "declared_conflicts": declared,
            "packets": packets,
            "ok": not findings,
            "findings": findings}
