"""The authoritative briefing schema and the shipped JSON examples.

The schema lives in ONE place (``mmfdb.curation.schema``) and is materialized
to ``docs/curation/briefing.schema.json``; the test makes drift impossible.
The examples are synthetic (RuBisCO, not T4 lysozyme) and must validate.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mmfdb.curation.schema import briefing_json_schema, receipt_json_schema
from mmfdb.curation.scientific_context import ContextError, validate_entry

DOCS_SCHEMA = Path(__file__).parent.parent / "docs" / "curation" / "briefing.schema.json"
EXAMPLES = Path(__file__).parent.parent / "examples" / "curation"


def test_the_schema_file_is_the_materialized_module_schema():
    assert DOCS_SCHEMA.is_file(), "docs/curation/briefing.schema.json is missing"
    assert json.loads(DOCS_SCHEMA.read_text(encoding="utf-8")) == briefing_json_schema()


def test_the_receipt_schema_documents_its_own_limits():
    schema = receipt_json_schema()
    assert "does not prove" in " ".join(schema["description"].split()).lower()


def test_every_shipped_example_is_a_valid_briefing_entry_and_not_t4l():
    examples = sorted(EXAMPLES.glob("*.json"))
    assert examples, "no briefing examples shipped"
    for p in examples:
        entries = json.loads(p.read_text(encoding="utf-8"))
        for entry in (entries if isinstance(entries, list) else [entries]):
            validate_entry(entry)  # raises ContextError on any contract breach
            assert "t4l" not in json.dumps(entry).lower(), p


def test_the_schema_states_the_explicit_revision_rule():
    schema = briefing_json_schema()
    assert "supersedes" in schema["properties"]
    assert "explicit" in schema["properties"]["supersedes"]["description"].lower()


def test_validation_refuses_entries_that_break_the_contract():
    with pytest.raises(ContextError):
        validate_entry({"entry_id": "x", "statement": "s"})  # no source
    with pytest.raises(ContextError):
        validate_entry({"entry_id": "x", "statement": "s", "source": {"kind": "owner"},
                        "applies_to": {"feilds": ["x"]}})  # typo'd selector axis
