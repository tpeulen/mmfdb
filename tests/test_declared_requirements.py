"""Every package that mmfdb imports is named in pyproject.toml.

``pdbx`` was not: where it was missing, the import of a CIF file left out dye properties, spectra
and sequence references, with a warning nobody saw.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Import name -> name in pyproject.toml, where they differ.
DISTRIBUTIONS = {"yaml": "pyyaml"}
#: Not a requirement of mmfdb, and why.
HOSTS = {
    "IMP": "the host program that computes ports brings it",
    "ndxplorer": "the admin page of the host program opens it",
    "tttrlib": "the host program that reads photons brings it",
    "pyodide": "exists in a browser only",
    "pandas": "names a type; a data frame comes from the caller",
}


def _imports() -> dict[str, str]:
    found = {}
    for path in sorted((ROOT / "src" / "mmfdb").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                found.setdefault(name.split(".")[0], f"{path.relative_to(ROOT)}:{node.lineno}")
    return found


def test_every_imported_package_is_declared():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = list(project["dependencies"])
    for extra in project["optional-dependencies"].values():
        declared += extra
    names = {re.split(r"[<>=\\[ ;!~]", line)[0].lower() for line in declared}
    unknown = {
        name: place
        for name, place in _imports().items()
        if name not in sys.stdlib_module_names
        and name != "mmfdb"
        and name not in HOSTS
        and DISTRIBUTIONS.get(name, name).lower() not in names
    }
    assert not unknown
