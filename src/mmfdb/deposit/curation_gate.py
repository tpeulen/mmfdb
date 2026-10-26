"""The curation gate: opt-in evidence-context blocking for deposit records.

A record whose policy sets ``curation_context: required`` (``review-policy
--require-curation-context``) may not leave the machine while its *scientific
context* is not in order: while briefing entries are missing receipts,
contradict each other, or were revised after the candidate ran.  The gate
reads the SAME state the curation pipeline produces beside the record folder
(the ``<folder>.curation-context.json`` briefing store and the packets in
``<folder>.curation/``), through :func:`mmfdb.curation.pipeline.check_status`
-- one contract for the CLI, the API and this gate.

Like the semantic review gate it only ADDS requirements: a clean packet never
clears an owner approval, a machine check or the publish approval, and it is
not a PASS of anything.
"""

from __future__ import annotations

from datetime import datetime, timezone

POLICY_KEY = "curation_context"
POLICY_SCHEMA = "mmfdb.curation-policy/1"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def required(rec) -> bool:
    """Whether this record's policy demands curation context."""
    return rec.review_policy.get(POLICY_KEY) == "required"


def require_curation_context(rec, campaign: str = "", by: str = "", note: str = "") -> dict:
    """Opt this record in: readiness and transfer need current, acknowledged
    briefing context.  Explicit by design -- nothing here switches it off
    again, and the policy binds the record (both hosts alike).  Merges with
    an existing review policy instead of replacing it."""
    policy = {"schema": POLICY_SCHEMA, POLICY_KEY: "required",
              "campaign": campaign,
              "curation_set_by": by or "", "curation_set_at": _now(),
              "curation_note": note}
    rec.review_policy.update(policy)
    rec._note("curation context required", campaign=campaign, note=note)
    return policy


def gate_findings(rec) -> list[str]:
    """Why the curation gate is not satisfied (empty = it is).

    No-op for records whose policy does not require curation context.
    Everything fails closed: no packet, a stale packet, an unacknowledged or
    contradicted briefing, unresolved fields or a rejected candidate are all
    blockers, never passes.
    """
    if not required(rec):
        return []
    from mmfdb.curation.pipeline import check_status

    campaign = rec.review_policy.get("campaign") or "this campaign"
    status = check_status(rec.folder)
    return [f"curation context ({campaign}): {f}" for f in status["findings"]]
