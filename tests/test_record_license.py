"""A record-wide default license is said once, not repeated per artifact row.

``_mmfdb_artifact.license`` sits in a looped category, so stating the same
``CC-BY-4.0`` on every row is the only encoding the artifact category itself
allows -- one fact repeated N times, inviting rows that drift apart.  DDL2 has
no data-file default for a looped column (``_item_default`` in the dictionary
is a fixed constant, and a record's license is record data, not vocabulary).
The standards way to say a thing once per data block is a single-instance
category -- the upstream ``_entry`` / ``_struct`` precedent -- so the
``mmfdb_record`` category carries the record's default terms of use and the
artifact row remains the per-artifact override.

The inheritance rule lives in the dictionary prose, not in reader intuition:
an explicit artifact value overrides the record default; ``.`` on an artifact
row means the record default governs that row; ``?`` means *unknown* and must
never be read as inheritance.  Files written before the category existed carry
the license on every row and stay valid unchanged.
"""

from __future__ import annotations

import pytest

from mmfdb.schema.cif_validate import DdlDictionary, validate_cif


@pytest.fixture(scope="module")
def dic() -> DdlDictionary:
    return DdlDictionary.bundled()


RECORD_DEFAULT_ONLY = """data_demo
_mmfdb_record.record_id  demo-record
_mmfdb_record.license    CC-BY-4.0
loop_
_mmfdb_artifact.artifact_id
_mmfdb_artifact.artifact_kind
_mmfdb_artifact.file_path
'demo:units/a' raw_measurement measurements/a
'demo:units/b' raw_measurement measurements/b
"""


def test_a_record_default_license_is_said_once_and_validates(dic):
    """The common case: every artifact under one license, stated once."""
    assert validate_cif(RECORD_DEFAULT_ONLY, dic) == []


def test_an_explicit_per_artifact_license_still_validates(dic):
    """Backwards: pre-``mmfdb_record`` files carry the license on every row."""
    old_style = """data_demo
loop_
_mmfdb_artifact.artifact_id
_mmfdb_artifact.artifact_kind
_mmfdb_artifact.license
'demo:units/a' raw_measurement CC-BY-4.0
'demo:units/b' raw_measurement CC-BY-4.0
"""
    assert validate_cif(old_style, dic) == []


def test_an_artifact_override_wins_without_a_record_default(dic):
    """The mixed case stays legal: one artifact under different terms states
    them itself, per row, next to rows governed by the record default (``.``)
    or of unknown terms (``?``)."""
    mixed = """data_demo
_mmfdb_record.record_id  demo-record
_mmfdb_record.license    CC-BY-4.0
loop_
_mmfdb_artifact.artifact_id
_mmfdb_artifact.artifact_kind
_mmfdb_artifact.license
'demo:units/a' raw_measurement .
'demo:units/b' raw_measurement CC-BY-NC-4.0
'demo:units/c' raw_measurement ?
"""
    assert validate_cif(mixed, dic) == []


def test_the_record_category_demands_its_key(dic):
    """A record statement without the record it belongs to is not a statement."""
    keyless = """data_demo
_mmfdb_record.license    CC-BY-4.0
"""
    kinds = {p.kind for p in validate_cif(keyless, dic)}
    assert "missing-mandatory" in kinds


def test_a_typoed_record_item_is_rejected(dic):
    bad = RECORD_DEFAULT_ONLY.replace("_mmfdb_record.license", "_mmfdb_record.licence")
    kinds = {p.kind for p in validate_cif(bad, dic)}
    assert "unknown-item" in kinds


# -- the store side: the category is dictionary-declared, reconcile creates
#    the table; the migration only has to advance the version stamp ----------


def test_an_existing_database_gains_the_record_table_on_open(tmp_path):
    """A database that predates the category gains the table on open.

    Simulated the honest way: a store built by current code, then stripped of
    the table and stamped at the previous shipped version -- exactly the state
    of a real database created before the category was declared.  Only the new
    migration's reconciliation can bring the table back.
    """
    from mmfdb.repository import MFDatabase
    from mmfdb.schema import schema

    path = tmp_path / "record-terms.sqlite"
    with MFDatabase(path) as db:
        db.conn.execute("DROP TABLE mmfdb_record")
        schema.set_schema_version(db.conn, schema.SCHEMA_VERSION - 1)
        db.conn.commit()

    with MFDatabase(path) as db:
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(mmfdb_record)")}
        assert {"record_id", "license", "terms", "terms_url"} <= cols
        assert schema.get_schema_version(db.conn) == schema.SCHEMA_VERSION


def test_a_fresh_database_has_the_record_table(tmp_path):
    from mmfdb.repository import MFDatabase

    with MFDatabase(tmp_path / "fresh.sqlite") as db:
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(mmfdb_record)")}
        assert {"record_id", "license", "terms", "terms_url"} <= cols
