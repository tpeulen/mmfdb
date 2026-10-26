"""The authoritative JSON Schema of the briefing contract.

The briefing entry is the unit of scientific context.  This module DESCRIBES
the contract that :func:`mmfdb.curation.scientific_context.validate_entry`
enforces; :func:`briefing_json_schema` materializes it as a JSON Schema
(2020-12) document, and the test suite asserts the checked-in copy under
``docs/curation/briefing.schema.json`` never drifts from it.  External
producers (ELNs, pipelines, reviewers) read the schema; the store validates
with the same rules the schema states.
"""

from __future__ import annotations

from .scientific_context import APPLIES_KEYS, REQUIRED_KEYS

_ENTRY_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://mmfdb.dev/schemas/curation-briefing-entry.json",
    "title": "Briefing entry",
    "type": "object",
    "description": (
        "One immutable, versioned entry of a project's scientific context. "
        "Statements are stored verbatim -- never normalized, summarized or "
        "downgraded. A revision is a NEW version that must cite 'supersedes': "
        "the exact digest of the version it replaces; the framework never "
        "replaces a statement on its own."),
    "required": list(REQUIRED_KEYS),
    "additionalProperties": True,
    "properties": {
        "entry_id": {
            "type": "string", "minLength": 1,
            "description": "Stable identity of the briefing. Revisions keep "
                           "the entry_id and bump the version.",
        },
        "statement": {
            "type": "string", "minLength": 1,
            "description": "The EXACT statement (the user's or the document's "
                           "own words). Stored and returned verbatim.",
        },
        "source": {
            "type": "object",
            "required": ["kind"],
            "properties": {
                "kind": {"type": "string", "minLength": 1,
                         "description": "e.g. 'owner', 'document', "
                                        "'instrument_log' -- who is speaking"},
                "by": {"type": "string", "description": "who said it"},
                "ref": {"type": "string", "description": "where it is recorded"},
            },
        },
        "applies_to": {
            "type": "object",
            "additionalProperties": False,
            "description": "Applicability selectors; an absent or empty axis "
                           "means 'no restriction along this axis'.",
            "properties": {axis: {"type": "array", "items": {"type": "string"}}
                           for axis in APPLIES_KEYS},
        },
        "accepted_interpretation": {
            "type": "string",
            "description": "How the statement is to be read. Two effective "
                           "entries reading the same field differently are an "
                           "UNRESOLVED contradiction: both stay, candidates "
                           "route to review, only an explicit revision settles it.",
        },
        "prohibited_inference": {
            "type": "array", "items": {"type": "string"},
            "description": "What must NOT be inferred (quoted into unresolved-"
                           "field reports when enforcement demotes a value).",
        },
        "unresolved_conflicts": {
            "type": "array",
            "items": {
                "type": "object", "required": ["description"],
                "properties": {
                    "with": {"type": "string",
                             "description": "what the statement contradicts"},
                    "description": {"type": "string"},
                },
            },
            "description": "Contradictions this entry DECLARES (documents and "
                           "adjudicates -- the owner's word supersedes the "
                           "source it contradicts). Visible to every reviewer; "
                           "never silently dropped.",
        },
        "evidence_refs": {
            "type": "array",
            "items": {
                "type": "object",
                "anyOf": [{"required": ["path"]}, {"required": ["ref"]}],
                "properties": {
                    "path": {"type": "string"},
                    "ref": {"type": "string"},
                    "sha256": {"type": "string"},
                },
            },
        },
        "supersedes": {
            "type": "string",
            "description": "EXPLICIT revision: the entry digest of the version "
                           "this one replaces. Required for any revision; "
                           "refused unless it names the newest version.",
        },
        "version": {"type": "integer",
                    "description": "Assigned by the store (1 for a first "
                                   "version); never supplied by the author."},
        "digest": {"type": "string",
                   "description": "Content digest over the entry (without "
                                  "'digest' and 'created_at'); assigned by "
                                  "the store."},
        "created_at": {"type": "string",
                       "description": "UTC ISO-8601 write timestamp; assigned "
                                      "by the store, excluded from the digest."},
    },
}

_RECEIPT_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://mmfdb.dev/schemas/curation-receipt.json",
    "title": "Acknowledgement receipt",
    "type": "object",
    "description": (
        "A receipt acknowledges briefing entries: it cites the exact briefing "
        "digest, the digest of every acknowledged entry, the effect it claims "
        "and its evidence links. A receipt records a claim of acknowledgement "
        "and its stated effect; it does NOT prove the acknowledged behavior "
        "happened. Validation fails closed once the briefing changes."),
    "required": ["schema", "briefing_digest", "entries", "effect", "limitations"],
    "properties": {
        "schema": {"const": "mmfdb.curation-receipt/1"},
        "briefing_digest": {"type": "string",
                            "description": "the store's context_digest at "
                                           "acknowledgement time"},
        "entries": {
            "type": "object",
            "description": "entry_id -> the digest acknowledged",
            "additionalProperties": {"type": "string"},
        },
        "effect": {
            "type": "object",
            "required": ["applied", "how"],
            "properties": {
                "applied": {"type": "boolean"},
                "fields": {"type": "array", "items": {"type": "string"}},
                "how": {"type": "string", "minLength": 1},
            },
        },
        "evidence": {"type": "array", "items": {"type": "object"}},
        "acknowledged_by": {"type": "string"},
        "at": {"type": "string"},
        "limitations": {
            "type": "array", "items": {"type": "string"},
            "description": "The format's limits, verbatim; installers refuse "
                           "a receipt that states different ones.",
        },
    },
}


def briefing_json_schema() -> dict:
    """The authoritative briefing entry contract as JSON Schema."""
    return _ENTRY_SCHEMA


def receipt_json_schema() -> dict:
    """The acknowledgement receipt contract as JSON Schema."""
    return _RECEIPT_SCHEMA
