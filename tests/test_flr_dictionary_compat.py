"""The FLR dictionaries must stay the published ones.

Hanke, Westbrook, Webb, Peulen, Lawson, Sali, Berman, Seidel & Vallat,
"Making fluorescence-based integrative structures and associated kinetic
information accessible", Nature Methods 21, 1970-1972 (2024),
doi:10.1038/s41592-024-02428-x -- the FLR extension dictionary is
dist/mmcif_ihm_flr_ext.dic of https://github.com/ihmwg/flrCIF (master).
The bundled copy must stay byte-identical to it, and a metadata.cif of a
raw-data deposition (built with only items of the published dictionaries)
must validate without problems.
"""

import hashlib
from pathlib import Path

from mmfdb.schema.cif_validate import validate_cif

#: md5 of dist/mmcif_ihm_flr_ext.dic, ihmwg/flrCIF@master (2024 dictionary)
PUBLISHED_EXT_MD5 = "0b47eb87bbd0f10865856aa76bc680ce"

DATA = Path(__file__).parents[1] / "src" / "mmfdb" / "data"
FIXTURE = Path(__file__).parent / "fixtures" / "t4l_raw_metadata.cif"


def test_bundled_flr_dictionary_is_the_published_one():
    dic = DATA / "mmcif_ihm_flr_ext.dic"
    assert dic.is_file(), "the FLR extension dictionary is bundled"
    md5 = hashlib.md5(dic.read_bytes()).hexdigest()
    assert md5 == PUBLISHED_EXT_MD5, (
        f"bundled FLR dictionary changed (md5 {md5}): either restore the "
        "published dist dictionary of 10.1038/s41592-024-02428-x or update "
        "this pin deliberately (a new dictionary release of ihmwg/flrCIF)"
    )


def test_the_paper_flr_categories_are_defined():
    text = (DATA / "mmcif_ihm_flr_ext.dic").read_text(errors="ignore")
    for category in (
        "flr_experiment", "flr_sample", "flr_sample_condition",
        "flr_probe_list", "flr_poly_probe_position", "flr_entity_assembly",
        "flr_inst_setting", "flr_fret_distance_restraint",
        "flr_reference_measurement", "flr_lifetime_fit_model",
    ):
        assert f"save_{category}\n" in text or f"_{category}." in text, (
            f"the paper's category _{category} is missing from the "
            "bundled FLR dictionary"
        )


def test_a_raw_data_record_passes_the_paper_dictionaries():
    problems = validate_cif(FIXTURE.read_text())
    assert problems == [], f"raw-data metadata.cif not compatible: {problems}"
