"""The scientific context: immutable, versioned briefing entries and receipts.

What matters: an owner's words are stored verbatim and never rewritten or
downgraded; a revision is an explicit new version that supersedes an exact
digest (the old one stays); a source contradiction keeps BOTH readings and
routes them to review; and an acknowledgement receipt cites the exact briefing
digest, the applicable entries, and the effect it claims -- a receipt records
a claim, it never proves the behavior happened.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mmfdb.curation.scientific_context import (
    RECEIPT_SCHEMA,
    ContextError,
    ContextStore,
    acknowledge,
    entry_digest,
    validate_receipt,
)


OWNER_LASER = {
    "entry_id": "laser-swap-655-640",
    "statement": ("The 655 nm diode was replaced by a 640 nm diode on 2026-02-18; "
                  "acquisition headers written after the swap still say 655. "
                  "Excitation for every session from 2026-02-18 on is 640 nm."),
    "source": {"kind": "owner", "by": "M. Okafor", "ref": "logbook p. 42"},
    "applies_to": {"fields": ["excitation_nm"], "records": ["phyb2-unfolding"]},
    "accepted_interpretation": ("Header excitation entries after the swap date are stale "
                                "instrument labels, not measurements."),
    "prohibited_inference": ["Do not infer the excitation wavelength from the header entry."],
    "evidence_refs": [{"path": "logbook/2026-02-18.md", "sha256": "a" * 64}],
}


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    p = tmp_path / "phyb2-unfolding"
    p.mkdir()
    return p


def test_empty_project_has_an_empty_store_and_saving_creates_the_sidecar(project: Path):
    store = ContextStore.load(project)
    assert store.effective() == [] and store.context_digest()
    p = store.save()
    assert p == project.parent / "phyb2-unfolding.curation-context.json"
    assert ContextStore.load(project).effective() == []


def test_an_entry_is_stored_verbatim_with_version_and_digest(project: Path):
    store = ContextStore.load(project)
    weird = OWNER_LASER | {"statement": "  kept exactly,  tabs\tand ünïcode ✓\n"}
    stored = store.add(dict(weird))
    assert stored["version"] == 1
    assert stored["statement"] == weird["statement"]  # byte-exact, never normalized
    assert stored["source"] == OWNER_LASER["source"]  # owner input never downgraded
    assert stored["digest"] == entry_digest(stored)
    assert ContextStore.load(project).effective()[0]["statement"] == weird["statement"]


def test_applicability_interpretation_prohibitions_conflicts_and_evidence_round_trip(project: Path):
    store = ContextStore.load(project)
    stored = store.add(OWNER_LASER | {
        "unresolved_conflicts": [{"with": "header-entries", "description": "headers say 655"}],
    })
    loaded = ContextStore.load(project)
    back = loaded.effective()[0]
    for key in ("applies_to", "accepted_interpretation", "prohibited_inference",
                "unresolved_conflicts", "evidence_refs"):
        assert back[key] == stored[key]
    assert loaded.context_digest() == store.context_digest()


def test_a_revision_is_explicit_and_appends_never_overwrites(project: Path):
    store = ContextStore.load(project)
    first = store.add(dict(OWNER_LASER))
    with pytest.raises(ContextError, match="supersedes"):
        store.add(dict(OWNER_LASER, statement="a corrected statement"))
    with pytest.raises(ContextError, match="supersedes"):
        store.add(dict(OWNER_LASER, statement="a corrected statement",
                       supersedes="0" * 64))
    second = store.add(dict(OWNER_LASER, statement="a corrected statement",
                            supersedes=first["digest"]))
    assert second["version"] == 2
    history = ContextStore.load(project).history("laser-swap-655-640")
    assert [e["version"] for e in history] == [1, 2]
    assert history[0]["statement"] == OWNER_LASER["statement"]  # both stay
    assert ContextStore.load(project).effective()[0]["digest"] == second["digest"]


def test_revision_of_an_unknown_entry_and_supersedes_without_history_are_refused(project: Path):
    store = ContextStore.load(project)
    with pytest.raises(ContextError, match="unknown"):
        store.add({"entry_id": "fresh", "statement": "s", "source": {"kind": "owner", "by": "x"},
                   "supersedes": "0" * 64})


def test_context_digest_tracks_the_whole_history(project: Path):
    store = ContextStore.load(project)
    d0 = store.context_digest()
    first = store.add(dict(OWNER_LASER))
    d1 = store.context_digest()
    second = store.add(dict(OWNER_LASER, statement="corrected", supersedes=first["digest"]))
    d2 = store.context_digest()
    assert len({d0, d1, d2}) == 3
    fresh = ContextStore(project.parent / "fresh.curation-context.json")
    fresh.add(dict(OWNER_LASER))
    assert fresh.context_digest() == d1  # same content, same digest


def test_unknown_keys_round_trip_for_forward_compatibility(project: Path):
    p = project.parent / "phyb2-unfolding.curation-context.json"
    p.write_text(json.dumps({"schema": "mmfdb.curation-context/1", "entries": [
        dict(OWNER_LASER, brand_new_future_field={"nested": True})]}))
    store = ContextStore.load(project)
    assert store.effective()[0]["brand_new_future_field"] == {"nested": True}
    store.save()
    assert ContextStore.load(project).effective()[0]["brand_new_future_field"] == {"nested": True}


def test_an_entry_without_statement_id_or_source_is_refused(project: Path):
    store = ContextStore.load(project)
    for bad in ({"statement": "s", "source": {"kind": "owner", "by": "x"}},
                {"entry_id": "e", "source": {"kind": "owner", "by": "x"}},
                {"entry_id": "e", "statement": "s"}):
        with pytest.raises(ContextError):
            store.add(bad)


def test_declared_conflicts_are_surfaced_and_preserved_both_sides(project: Path):
    store = ContextStore.load(project)
    store.add(dict(OWNER_LASER, unresolved_conflicts=[
        {"with": "manuscript-2019", "description": "the 2019 supplement says 660 nm"}]))
    store.add({"entry_id": "manuscript-2019", "statement": "excitation is 660 nm",
               "source": {"kind": "document", "by": "supplement 2019"}})
    declared = store.declared_conflicts()
    assert len(declared) == 1
    assert declared[0]["description"] == "the 2019 supplement says 660 nm"
    # BOTH entries stay effective -- a contradiction is routed, never resolved silently
    ids = {e["entry_id"] for e in store.effective()}
    assert {"laser-swap-655-640", "manuscript-2019"} <= ids


def test_two_readings_of_one_field_are_flagged_structurally(project: Path):
    store = ContextStore.load(project)
    store.add(dict(OWNER_LASER, accepted_interpretation="excitation is 640 nm"))
    store.add({"entry_id": "old-protocol", "statement": "the protocol says 655 nm",
               "source": {"kind": "document", "by": "protocol v3"},
               "applies_to": {"fields": ["excitation_nm"]},
               "accepted_interpretation": "excitation is 655 nm"})
    flagged = store.conflicts()
    assert any(f["field"] == "excitation_nm" and set(f["entries"]) ==
               {"laser-swap-655-640", "old-protocol"} for f in flagged)
    # ... but agreement is not a conflict
    agree = project.parent / "agree"
    agree.mkdir()
    store2 = ContextStore.load(agree)
    store2.add(dict(OWNER_LASER, accepted_interpretation="excitation is 640 nm"))
    store2.add({"entry_id": "old-protocol", "statement": "the protocol agrees",
                "source": {"kind": "document", "by": "protocol v4"},
                "applies_to": {"fields": ["excitation_nm"]},
                "accepted_interpretation": "excitation is 640 nm"})
    assert store2.conflicts() == []
    # ... and a pure prohibition without a reading of its own conflicts with nothing
    solo = project.parent / "pure-prohibition"
    solo.mkdir()
    store3 = ContextStore.load(solo)
    store3.add(dict(OWNER_LASER))
    store3.add({"entry_id": "no-inference", "statement": "never trust headers",
                "source": {"kind": "owner", "by": "M. Okafor"},
                "applies_to": {"fields": ["excitation_nm"]},
                "accepted_interpretation": ""})
    assert store3.conflicts() == []


def test_superseded_entries_no_longer_conflict(project: Path):
    store = ContextStore.load(project)
    first = store.add(dict(OWNER_LASER, accepted_interpretation="excitation is 640 nm"))
    store.add({"entry_id": "old-protocol", "statement": "the protocol says 655 nm",
               "source": {"kind": "document", "by": "protocol v3"},
               "applies_to": {"fields": ["excitation_nm"]},
               "accepted_interpretation": "excitation is 655 nm"})
    assert store.conflicts()
    store.add(dict(OWNER_LASER, accepted_interpretation="excitation is 655 nm",
                   supersedes=first["digest"]))
    assert store.conflicts() == []


# -- receipts --------------------------------------------------------------------

def _receipt(store, **kw):
    return acknowledge(store, ["laser-swap-655-640"],
                       effect={"applied": True, "fields": ["excitation_nm"],
                               "how": "selected excitation_nm from the briefing, not the header"},
                       evidence=[{"path": "facts.json", "sha256": "b" * 64}], by="adapter-v2", **kw)


def test_a_receipt_cites_the_exact_briefing_digest_and_entries(project: Path):
    store = ContextStore.load(project)
    store.add(dict(OWNER_LASER))
    r = _receipt(store)
    assert r["schema"] == RECEIPT_SCHEMA
    assert r["briefing_digest"] == store.context_digest()
    assert r["entries"]["laser-swap-655-640"] == store.latest("laser-swap-655-640")["digest"]
    assert r["effect"]["how"] and r["evidence"]
    validate_receipt(store, r)


def test_a_receipt_is_void_once_the_briefing_changes(project: Path):
    store = ContextStore.load(project)
    first = store.add(dict(OWNER_LASER))
    r = _receipt(store)
    store.add(dict(OWNER_LASER, statement="corrected by the owner", supersedes=first["digest"]))
    with pytest.raises(ContextError, match="briefing digest"):
        validate_receipt(store, r)


def test_a_receipt_without_an_effect_or_evidence_is_refused(project: Path):
    store = ContextStore.load(project)
    store.add(dict(OWNER_LASER))
    with pytest.raises(ContextError, match="effect"):
        acknowledge(store, ["laser-swap-655-640"],
                    effect={"applied": True, "fields": ["excitation_nm"], "how": ""},
                    evidence=[], by="adapter-v2")
    with pytest.raises(ContextError, match="unknown"):
        acknowledge(store, ["no-such-entry"],
                    effect={"applied": False, "fields": [], "how": "nothing"},
                    evidence=[], by="adapter-v2")


def test_a_receipt_states_its_own_limits(project: Path):
    store = ContextStore.load(project)
    store.add(dict(OWNER_LASER))
    r = _receipt(store)
    assert any("does not prove" in line for line in r["limitations"])
    with pytest.raises(ContextError, match="limitations"):
        validate_receipt(store, r | {"limitations": ["i promise it worked"]})
