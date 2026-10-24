"""_mmfdb_artifact.checksum_scope: what byte stream the checksum digests.

A digest column that does not say what it hashes is not an integrity
guarantee.  For a ``local_file`` artifact the answer is the stored bytes
themselves; for a ``local_directory`` artifact there is no single byte
stream, so the digest must be taken over a canonical manifest of the member
files and the row must say so explicitly -- otherwise a reader mistakes a
directory aggregate for an ordinary file digest.

These tests pin the dictionary term (description, enumeration, default),
its database binding (fresh schema and the v52 -> v53 migration), and that
the CIF validator enforces the enumeration.
"""

from __future__ import annotations

import sqlite3

import pytest

from mmfdb.schema import schema
from mmfdb.schema.cif_validate import validate_cif
from mmfdb.schema.dictionary_schema_map import build_dictionary_schema_map
from mmfdb.schema.pdbx_metadata import MmcifDictionary
from mmfdb.repository import MFDatabase

ITEM = "_mmfdb_artifact.checksum_scope"


@pytest.fixture(scope="module")
def dic() -> MmcifDictionary:
    MmcifDictionary._cached_dict = None
    return MmcifDictionary.load_bundled()


# -- the dictionary term ------------------------------------------------------


def test_the_item_exists_and_is_documented(dic: MmcifDictionary) -> None:
    item = dic.get_item(ITEM)
    assert item is not None, "checksum_scope is missing from mmfdb_flr_ext.dic"
    assert item.description.strip(), "checksum_scope carries no description"


def test_the_description_defines_the_directory_manifest_scheme(
    dic: MmcifDictionary,
) -> None:
    """The scheme must be recomputable from the description alone: sorted
    member paths, per-member digest and size, newline-terminated UTF-8
    lines, and no mutable metadata in the hashed input."""
    text = dic.get_item(ITEM).description.lower()
    for required in (
        "directory_manifest",
        "sorted",
        "newline",
        "checksum_algorithm",
        "size",
        "member path",
        "timestamps",
    ):
        assert required in text, f"description does not mention {required!r}"


def test_the_enumeration_and_default(dic: MmcifDictionary) -> None:
    item = dic.get_item(ITEM)
    assert sorted(item.enumerations) == ["directory_manifest", "file_bytes"]
    assert item.default_value == "file_bytes"


def test_the_checksum_item_points_at_the_scope(dic: MmcifDictionary) -> None:
    """A reader of _mmfdb_artifact.checksum must be sent to the scope item,
    or the directory convention stays undiscoverable."""
    assert "checksum_scope" in dic.get_item("_mmfdb_artifact.checksum").description


# -- the database binding -----------------------------------------------------


def test_fresh_schema_carries_the_column(tmp_path) -> None:
    path = tmp_path / "fresh.db"
    MFDatabase(str(path)).close()
    with sqlite3.connect(path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(mmfdb_artifact)")}
    assert "checksum_scope" in cols


def _v52_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE mmfdb_schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO mmfdb_schema_version VALUES (52)")
    conn.execute(
        """CREATE TABLE mmfdb_artifact (
            artifact_id TEXT PRIMARY KEY,
            artifact_kind TEXT NOT NULL,
            data_format TEXT,
            experiment_id TEXT,
            storage_mode TEXT NOT NULL,
            file_path TEXT,
            url TEXT,
            folder_path TEXT,
            mime_type TEXT,
            size_bytes INTEGER,
            checksum TEXT,
            checksum_algorithm TEXT DEFAULT 'sha256',
            row_count INTEGER,
            validation_status TEXT DEFAULT 'unvalidated',
            validation_message TEXT,
            metadata_json TEXT,
            data_json TEXT,
            data_blob BLOB,
            object_uuid TEXT,
            created_by_user_id TEXT,
            is_public INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            deleted_at TEXT
        )"""
    )
    return conn


def test_migration_adds_the_column_to_a_v52_database() -> None:
    conn = _v52_connection()
    assert schema.SCHEMA_VERSION == 53, "bump this test with the migration"
    schema.migrate_schema(conn)
    assert schema.get_schema_version(conn) == 53
    cols = {row[1] for row in conn.execute("PRAGMA table_info(mmfdb_artifact)")}
    assert "checksum_scope" in cols
    default = conn.execute(
        "SELECT dflt_value FROM pragma_table_info('mmfdb_artifact') "
        "WHERE name = 'checksum_scope'"
    ).fetchone()
    assert default is not None and "file_bytes" in str(default[0])


# -- the schema mapping -------------------------------------------------------


def test_the_item_maps_to_the_live_column(tmp_path) -> None:
    path = tmp_path / "mapped.db"
    MFDatabase(str(path)).close()
    mapped = build_dictionary_schema_map(path).map_dictionary_item(ITEM)
    assert mapped is not None, "checksum_scope does not map to the live schema"
    assert (mapped.table_name, mapped.column_name) == ("mmfdb_artifact", "checksum_scope")


# -- the validator ------------------------------------------------------------


def _cif(scope_a: str, scope_b: str) -> str:
    sha = "aa" * 32
    return (
        "data_probe\n"
        "loop_\n"
        "_mmfdb_artifact.artifact_id\n"
        "_mmfdb_artifact.artifact_kind\n"
        "_mmfdb_artifact.storage_mode\n"
        "_mmfdb_artifact.file_path\n"
        "_mmfdb_artifact.size_bytes\n"
        "_mmfdb_artifact.checksum\n"
        "_mmfdb_artifact.checksum_algorithm\n"
        "_mmfdb_artifact.checksum_scope\n"
        f"rec:measurements/x/f.dat raw_measurement local_file measurements/x/f.dat 12 {sha} sha256 {scope_a}\n"
        f"rec:measurements/x raw_measurement local_directory measurements/x 12 {sha} sha256 {scope_b}\n"
        "\n"
    )


def test_valid_scope_values_validate() -> None:
    assert not validate_cif(_cif("file_bytes", "directory_manifest"))


def test_an_unknown_scope_is_rejected() -> None:
    problems = validate_cif(_cif("file_bytes", "tree_hash"))
    assert problems, "an undefined scope value must not validate"
    assert any("checksum_scope" in str(p) for p in problems)


def test_a_scope_omitted_falls_back_to_the_default() -> None:
    """A row without the item is a file-bytes digest: the 1.16 vocabulary
    (checksum + algorithm only) must keep validating unchanged."""
    sha = "aa" * 32
    text = (
        "data_probe\n"
        "loop_\n"
        "_mmfdb_artifact.artifact_id\n"
        "_mmfdb_artifact.artifact_kind\n"
        "_mmfdb_artifact.storage_mode\n"
        "_mmfdb_artifact.file_path\n"
        "_mmfdb_artifact.checksum\n"
        "_mmfdb_artifact.checksum_algorithm\n"
        f"rec:measurements/x/f.dat raw_measurement local_file measurements/x/f.dat {sha} sha256\n"
        "\n"
    )
    assert not validate_cif(text)
