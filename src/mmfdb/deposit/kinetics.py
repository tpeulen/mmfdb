"""Kinetic schemes in mmCIF, the way Supplementary Note 7 of the flrCIF
paper prescribes (10.1038/s41592-024-02428-x).

The kinetics vocabulary lives in IHMCIF (method-agnostic) with the
fluorescence-specific analysis links in flrCIF:

- ``_ihm_dataset_group`` -- the measurements a result was derived from
- ``_ihm_multi_state_modeling`` -- states (nodes), with population fractions
- ``_ihm_multi_state_scheme`` -- a kinetic scheme (one per condition)
- ``_ihm_multi_state_scheme_connectivity`` -- directed edges between states
- ``_ihm_kinetic_rate`` -- transition rate constants (and equilibrium
  constants) per edge
- ``_ihm_relaxation_time`` -- system-level relaxation times, optionally
  without state assignment
- ``_ihm_relaxation_time_multi_state_scheme`` -- relaxation times of a scheme
- ``_flr_kinetic_rate_analysis`` / ``_flr_relaxation_time_analysis`` --
  link a rate / relaxation time to the FRET analysis that derived it

``kinetics_cif`` composes these loops from a plain dict so deposit builders
(record README pipelines, analysis deposits) emit exactly this encoding, and
``validate_cif`` (the bundled dictionaries are the published ones) accepts it.
"""

from __future__ import annotations

from typing import Any


def _quote(value: Any) -> str:
    text = str(value)
    if text == "" or text == "?" or text == ".":
        return text
    if any(c in text for c in " \t';#") or text.startswith("_") or text.startswith("$"):
        return "'" + text.replace("'", "''") + "'"
    return text


def _loop(category: str, items: list[str], rows: list[list[Any]]) -> str:
    if not rows:
        return ""
    out = ["loop_"]
    out += [f"_{category}.{item}" for item in items]
    out += [" ".join(_quote(v) for v in row) for row in rows]
    out += ["#", ""]
    return "\n".join(out)


#: units _ihm_relaxation_time.unit allows (the dictionary enumerates them)
RELAXATION_TIME_UNITS = ("seconds", "milliseconds", "microseconds")


def kinetics_cif(spec: dict[str, Any]) -> str:
    """Render the kinetic part of a metadata.cif from *spec*.

    spec keys (all optional, empty parts render nothing)::

        dataset_group      {id, details?}
        datasets           [{id, data_type?, database_hosted?, details?}]
        states             [{id, name?, type?, population_fraction?,
                             population_fraction_sd?}]
        schemes            [{id, name?, details?, connections=[{
                             id, begin, end, k, keq?, keq_unit?,
                             keq_method?, details?}]}]
        relaxation_times   [{id, value, unit, amplitude?, details?}]
        relaxation_time_schemes [{id, relaxation_time, scheme,
                             connection?, details?}]
        fret_analysis      {id, experiment_id, type, probe_1, probe_2,
                             forster_radius?={id, donor?, acceptor?, r0?,
                                               r0_reduced?},
                             dataset_list?, external_file?}
        kinetic_rate_analyses   [{id, kinetic_rate, fret_analysis, details?}]
        relaxation_time_analyses [{id, relaxation_time, fret_analysis, details?}]
    """
    parts: list[str] = []

    group = spec.get("dataset_group") or {}
    if group:
        parts.append(_loop(
            "ihm_dataset_list", ["id", "data_type", "database_hosted", "details"],
            [[d["id"], d.get("data_type", "?"), d.get("database_hosted", "no"),
              d.get("details", "?")]
             for d in spec.get("datasets", [])]))
        parts.append(_loop(
            "ihm_dataset_group", ["id", "details"],
            [[group["id"], group.get("details", "?")]]))
        if spec.get("datasets"):
            parts.append(_loop(
                "ihm_dataset_group_link", ["group_id", "dataset_list_id"],
                [[group["id"], d["id"]] for d in spec.get("datasets", [])]))

    parts.append(_loop(
        "ihm_multi_state_modeling",
        ["state_id", "state_name", "state_type",
         "population_fraction", "population_fraction_sd"],
        [[s["id"], s.get("name", "?"), s.get("type", "?"),
          s.get("population_fraction", "?"), s.get("population_fraction_sd", "?")]
         for s in spec.get("states", [])]))

    parts.append(_loop(
        "ihm_multi_state_scheme", ["id", "name", "details"],
        [[s["id"], s.get("name", "?"), s.get("details", "?")]
         for s in spec.get("schemes", [])]))

    connections: list[list[Any]] = []
    rates: list[list[Any]] = []
    for scheme in spec.get("schemes", []):
        for c in scheme.get("connections", []):
            connections.append([c["id"], scheme["id"], c["begin"], c["end"],
                                c.get("dataset_group", spec.get("dataset_group", {}).get("id", "?")),
                                c.get("details", "?")])
            rates.append([c["id"], c["id"], c.get("k", "?"),
                          c.get("keq", "?"), c.get("keq_unit", "?"),
                          c.get("keq_method", "?"),
                          c.get("dataset_group", spec.get("dataset_group", {}).get("id", "?")),
                          c.get("rate_details", "?")])
    parts.append(_loop(
        "ihm_multi_state_scheme_connectivity",
        ["id", "scheme_id", "begin_state_id", "end_state_id",
         "dataset_group_id", "details"], connections))
    parts.append(_loop(
        "ihm_kinetic_rate",
        ["id", "scheme_connectivity_id", "transition_rate_constant",
         "equilibrium_constant", "equilibrium_constant_unit",
         "equilibrium_constant_determination_method", "dataset_group_id",
         "details"], rates))

    parts.append(_loop(
        "ihm_relaxation_time",
        ["id", "value", "unit", "amplitude", "dataset_group_id", "details"],
        [[t["id"], t["value"], t["unit"], t.get("amplitude", "?"),
          t.get("dataset_group", group.get("id", "?")), t.get("details", "?")]
         for t in spec.get("relaxation_times", [])]))

    parts.append(_loop(
        "ihm_relaxation_time_multi_state_scheme",
        ["id", "relaxation_time_id", "scheme_id", "scheme_connectivity_id",
         "details"],
        [[r["id"], r["relaxation_time"], r["scheme"], r.get("connection", "?"),
          r.get("details", "?")]
         for r in spec.get("relaxation_time_schemes", [])]))

    analysis = spec.get("fret_analysis")
    if analysis:
        fr = analysis.get("forster_radius") or {}
        parts.append(_loop(
            "flr_fret_forster_radius",
            ["id", "donor_probe_id", "acceptor_probe_id",
             "forster_radius", "reduced_forster_radius"],
            [[fr.get("id", analysis["id"]), fr.get("donor", analysis.get("probe_1", "?")),
              fr.get("acceptor", analysis.get("probe_2", "?")),
              fr.get("r0", "?"), fr.get("r0_reduced", "?")]]
             if fr or analysis.get("probe_1") else []))
        parts.append(_loop(
            "flr_fret_analysis",
            ["id", "experiment_id", "type", "sample_probe_id_1",
             "sample_probe_id_2", "forster_radius_id", "dataset_list_id",
             "external_file_id"],
            [[analysis["id"], analysis["experiment_id"],
              analysis.get("type", "?"),
              analysis.get("probe_1", "?"), analysis.get("probe_2", "?"),
              fr.get("id", analysis["id"]) if (fr or analysis.get("probe_1")) else "?",
              analysis.get("dataset_list", spec.get("datasets", [{}])[0].get("id", "?")
                            if spec.get("datasets") else "?"),
              analysis.get("external_file", "?")]]))
        parts.append(_loop(
            "flr_kinetic_rate_analysis", ["id", "kinetic_rate_id", "fret_analysis_id", "details"],
            [[a["id"], a["kinetic_rate"], a["fret_analysis"], a.get("details", "?")]
             for a in spec.get("kinetic_rate_analyses", [])]))
        parts.append(_loop(
            "flr_relaxation_time_analysis", ["id", "relaxation_time_id", "fret_analysis_id", "details"],
            [[a["id"], a["relaxation_time"], a["fret_analysis"], a.get("details", "?")]
             for a in spec.get("relaxation_time_analyses", [])]))

    return "\n".join(p for p in parts if p)
