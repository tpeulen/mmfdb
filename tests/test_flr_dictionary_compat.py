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


# -- kinetic schemes, Supplementary Note 7 of the same paper ---------------

from mmfdb.deposit.kinetics import kinetics_cif  # noqa: E402

#: the three-state example of Fig. S7.2: C1 <-> C2 <-> C3 with rates
#: k12/k21/k23/k32 and two system-level relaxation times tr1, tr2
SUPPLEMENT_SCHEME = {
    "dataset_group": {"id": 1, "details": "T4L eTCSPC unfolding analysis"},
    "datasets": [
        {"id": 1, "data_type": "Ensemble FRET data",
         "details": "eTCSPC decays this analysis was derived from"},
        {"id": 2, "data_type": "Other", "details": "calibrations of the analysis days"},
    ],
    "states": [
        {"id": 1, "name": "C1", "type": "folded"},
        {"id": 2, "name": "C2", "type": "intermediate"},
        {"id": 3, "name": "C3", "type": "unfolded"},
    ],
    "schemes": [{
        "id": 1, "name": "T4L three-state unfolding",
        "connections": [
            {"id": 1, "begin": 1, "end": 2, "k": 12000.0, "details": "k12"},
            {"id": 2, "begin": 2, "end": 1, "k": 3400.0, "details": "k21"},
            {"id": 3, "begin": 2, "end": 3, "k": 510.0, "details": "k23"},
            {"id": 4, "begin": 3, "end": 2, "k": 2100.0, "details": "k32"},
        ]}],
    "relaxation_times": [
        {"id": 1, "value": 1.5e-4, "unit": "seconds", "amplitude": 0.7,
         "details": "tr1, system level"},
        {"id": 2, "value": 4.2e-3, "unit": "seconds", "amplitude": 0.3,
         "details": "tr2, system level"},
    ],
    "relaxation_time_schemes": [
        {"id": 1, "relaxation_time": 1, "scheme": 1,
         "details": "not assigned to a specific exchange"},
        {"id": 2, "relaxation_time": 2, "scheme": 1},
    ],
}


def test_the_supplements_kinetic_scheme_validates():
    cif = FIXTURE.read_text() + kinetics_cif(SUPPLEMENT_SCHEME)
    problems = validate_cif(cif)
    assert problems == [], f"kinetic scheme not compatible: {problems}"


def test_kinetic_rates_link_to_the_fret_analysis_that_derived_them():
    spec = dict(SUPPLEMENT_SCHEME)
    spec["fret_analysis"] = {"id": 1, "experiment_id": 1,
                             "type": "lifetime-based",
                             "probe_1": 1, "probe_2": 2, "dataset_list": 1,
                             "forster_radius": {"id": 1, "donor": 1, "acceptor": 2,
                                                "r0": 5.4, "r0_reduced": 5.9}}
    spec["kinetic_rate_analyses"] = [{"id": 1, "kinetic_rate": 1, "fret_analysis": 1}]
    spec["relaxation_time_analyses"] = [{"id": 1, "relaxation_time": 1, "fret_analysis": 1}]
    cif = FIXTURE.read_text() + kinetics_cif(spec)
    assert validate_cif(cif) == []


def test_relaxation_time_units_are_enforced():
    spec = dict(SUPPLEMENT_SCHEME)
    spec = {**SUPPLEMENT_SCHEME,
            "relaxation_times": [{"id": 1, "value": 150.0, "unit": "lightyears"}]}
    problems = validate_cif(FIXTURE.read_text() + kinetics_cif(spec))
    assert any(p.kind == "enumeration" and p.tag == "_ihm_relaxation_time.unit"
               for p in problems)
