"""A standalone curation adapter for the synthetic RuBisCO sample project.

Deliberately NOT T4 lysozyme and not a deposition record: this is the proof
that the curation pipeline core is project-agnostic.  The adapter imports only
``mmfdb.curation`` (never the deposit module) and knows three things: how to
read its project's run header, which header fields it does not trust, and how
to apply an owner briefing when one applies.
"""

from __future__ import annotations

import json

from mmfdb.curation.adapter import Adapter, AdapterResult, fact, observation

PH_ENTRY = "buffer-ph-is-8.0"
CONSTRUCT_ENTRY = "batch-is-rbcl-c470a"


class SampleSheetAdapter(Adapter):
    id = "rubisco-sample-sheet"
    version = "1.0"
    #: The run header's pH and construct columns are manual entries; a laser
    #: --- sorry, a buffer-cart swap need not update them.  Structural policy,
    #: not prose.
    correction_policy = {"buffer_pH": {"header_trusted": False},
                         "construct": {"header_trusted": False}}

    def observe(self, ctx) -> AdapterResult:
        r = AdapterResult(adapter_id=self.id, adapter_version=self.version,
                          correction_policy=dict(self.correction_policy))
        header = json.loads(ctx.inputs["header"].data)
        r.observations.append(observation("buffer_pH", header["buffer_pH"],
                                          "header", "run header", ref="header.json"))
        r.observations.append(observation("construct", header["construct"],
                                          "header", "run header", ref="header.json"))
        for entry in ctx.store.effective():
            if entry["entry_id"] == PH_ENTRY:
                ph = float(str(entry.get("accepted_interpretation", "")).rsplit(" ", 1)[-1])
                r.selected_facts.append(fact("buffer_pH", ph, "corrected", "correction",
                                             "owner briefing",
                                             briefing_entry_ids=[PH_ENTRY]))
                r.effects[PH_ENTRY] = {
                    "applied": True, "fields": ["buffer_pH"],
                    "how": f"buffer_pH taken from the briefing ({ph}), not the header"}
                r.constraints.append(PH_ENTRY)
            elif entry["entry_id"] == CONSTRUCT_ENTRY:
                r.selected_facts.append(fact("construct", entry["accepted_interpretation"],
                                             "corrected", "correction", "owner briefing",
                                             briefing_entry_ids=[CONSTRUCT_ENTRY]))
                r.effects[CONSTRUCT_ENTRY] = {
                    "applied": True, "fields": ["construct"],
                    "how": "construct taken from the owner briefing; the header name "
                           "is a stale shelf label"}
                r.constraints.append(CONSTRUCT_ENTRY)
        if not any(f["field"] == "construct" for f in r.selected_facts):
            # no briefing corrects the construct: the header value goes forward
            # as a header-only fact -- the pipeline will not let it pass as verified
            r.selected_facts.append(fact("construct", header["construct"],
                                         "verified", "header", "run header"))
        r.evidence["logbook.md"] = (ctx.project / "logbook.md").read_bytes()
        r.outputs["summary.json"] = json.dumps({
            "project": ctx.project.name,
            "header": header,
            "briefing_digest": ctx.store.context_digest(),
        }, sort_keys=True).encode()
        return r
