"""Every item save frame of the bundled dictionaries is an item the parser knows.

DDL2 writes a parent item (``_chem_comp.id``, ``_entity.id``, ``_atom_site.id``) with its own
name and its children's in one looped ``_item.name`` table, and puts the description *before*
that table. The parser used to read only the scalar ``_item.name "..."`` form, so about sixty
key items of the PDBx family did not exist for :meth:`MmcifDictionary.get_item`, and every
description written before ``_item.name`` (the PDBx order) was dropped. A declaration that
anchored a column in ``_chem_comp.id`` was then rejected as an unknown term.
"""

from __future__ import annotations

import re

import pytest

from mmfdb.schema.pdbx_metadata import MmcifDictionary


@pytest.fixture(scope="module")
def dictionary() -> MmcifDictionary:
    return MmcifDictionary(*[MmcifDictionary.DATA_DIR / n for n in MmcifDictionary.BUNDLED_DICTS])


@pytest.mark.parametrize("name", MmcifDictionary.BUNDLED_DICTS)
def test_every_item_frame_resolves(dictionary, name):
    text = (MmcifDictionary.DATA_DIR / name).read_text(encoding="utf-8", errors="replace")
    frames = re.findall(r"^save_(_\S+)", text, re.M)
    missing = [f for f in frames if dictionary.get_item(f) is None]
    assert not missing, f"{name}: item frames the parser drops: {missing[:10]}"


def test_looped_parent_item_is_read_whole(dictionary):
    item = dictionary.get_item("_chem_comp.id")
    assert item is not None
    assert item.category == "chem_comp"
    assert item.mandatory is True
    assert item.type_code == "ucode"
    assert item.description.startswith("The value of _chem_comp.id must uniquely identify")


def test_a_child_frame_keeps_its_own_definition(dictionary):
    """The parent's loop lists ``_atom_site.label_comp_id``; its own frame still defines it."""
    item = dictionary.get_item("_atom_site.label_comp_id")
    assert item.category == "atom_site"
    assert item.description.startswith("A component of the identifier for this atom site")


def test_a_frame_with_a_linked_loop_is_registered(dictionary):
    """``save__entity.id`` ends in an ``_item_linked`` loop; the item is still registered."""
    item = dictionary.get_item("_entity.id")
    assert item is not None and item.type_code == "code" and item.mandatory is True


def test_descriptions_written_before_the_name_are_kept(dictionary):
    item = dictionary.get_item("_atom_site.Cartn_x")
    assert item.description.startswith("The x atom-site coordinate in angstroms")
