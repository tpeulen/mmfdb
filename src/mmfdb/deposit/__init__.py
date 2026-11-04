"""Deposition of reviewed records to a data repository (Zenodo).

Every record passes one fixed path, and a person signs off every step that
leaves the machine::

    scan(folder)            -> <folder>.deposit.json: items, digests, flags
    approve / reject items  -> each decision bound to the item's content digest
                               (the Zenodo metadata is one of them; compose.py
                               makes a record by hand: new -> add data -> metadata)
    build_package(rec, out) -> the single archive, bound to the item content
                               (separate_metadata=True keeps every metadata
                               file OUT of the archive: README.md,
                               metadata.cif, origins.json and the checksum
                               manifest ride beside it as sidecars, so
                               correcting or regenerating them later never
                               re-sends the raw data)
    upload(rec, client)     -> a DRAFT, refused while anything blocks; md5 checked
    upload_metadata(rec, c) -> a metadata-only swap of the DRAFT: the changed
                               sidecars and the reviewed Zenodo metadata, never
                               the raw archive (metadata_plan says what it
                               would send; refused for a published record and
                               when the draft does not hold the archive unchanged)
    approve_publish(...)    -> bound to the package md5
    publish(rec, client)    -> refused unless the draft matches and publish is approved

Records that opted in (``review-policy --require-semantic``, e.g. the T4L
campaign: production AND sandbox) additionally pass through the digest-bound
semantic review gate (:mod:`.semantic_review`): an independent reviewer reads
the actual exported artifacts -- the rendered external README, metadata.cif,
origins.json, manifest_sha256.csv, the Zenodo metadata -- and a written
report (``review-report --scaffold`` / ``--install``) is bound to their exact
bytes. Missing, stale or negative reports block every external step; a
passing report never replaces the owner approvals above.

Records that opted into curation context (``review-policy
--require-curation-context``) ALSO pass through the curation gate
(:mod:`.curation_gate`): the record's scientific context -- briefing entries,
acknowledgement receipts, candidate packets, all in :mod:`mmfdb.curation` --
must be current and acknowledged, and a briefing revision re-blocks the
record (the semantic review's evidence bundle carries the briefing digest,
so it goes stale with it).

:func:`blockers` says what stands in the way at any point. The CLI is
``python -m mmfdb.deposit``; chisurf's *Zenodo deposit* tool is the GUI.
"""

from .package import build_package, refresh_sidecars, sidecar_names
from .record import (
    SCHEMA,
    DepositRecord,
    Item,
    METADATA_SEPARATE,
    PREVIEW_GROUP,
    PROVENANCE_METADATA_FILES,
    Review,
    archive_digest,
    blockers,
    check_previews,
    items_digest,
    migrate_remote,
    origins_describer,
    refresh_metadata_item,
    scan,
)
from .semantic_review import (
    REPORT_SCHEMA,
    bundle_digest,
    current_report,
    effective_verdict,
    evidence_bundle,
    gate_findings,
    install_report,
    report_path,
    require_semantic_review,
    required,
    scaffold,
)
from .zenodo import (GateError, ZenodoClient, compare, host_of, metadata_plan, publish,
                     refresh_remote, record_status, remote_view, reserve_doi, upload,
                     upload_history, upload_kind, upload_metadata, upload_plan)

__all__ = [
    "REPORT_SCHEMA",
    "SCHEMA",
    "DepositRecord",
    "GateError",
    "Item",
    "METADATA_SEPARATE",
    "PREVIEW_GROUP",
    "PROVENANCE_METADATA_FILES",
    "Review",
    "ZenodoClient",
    "archive_digest",
    "blockers",
    "build_package",
    "check_previews",
    "bundle_digest",
    "compare",
    "current_report",
    "effective_verdict",
    "evidence_bundle",
    "gate_findings",
    "install_report",
    "items_digest",
    "migrate_remote",
    "metadata_plan",
    "refresh_metadata_item",
    "refresh_sidecars",
    "report_path",
    "require_semantic_review",
    "required",
    "scaffold",
    "sidecar_names",
    "origins_describer",
    "publish",
    "refresh_remote",
    "scan",
    "record_status",
    "reserve_doi",
    "upload",
    "upload_history",
    "upload_kind",
    "upload_metadata",
    "upload_plan",
    "remote_view",
    "host_of",
]
