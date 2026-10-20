"""This package is MIT, and its metadata declares MIT as a PEP 639 string.

A table-form ``license = {file = ...}`` or ``{text = ...}`` leaves the wheel's
``License-Expression`` empty, and recipes that read the field from pyproject
then publish an empty conda licence (ndXplorer did). The string form is what
ChiSurf's licensing table (docs/licensing.md) checks against.
"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_declares_mit_like_the_licence_file():
    assert (ROOT / "LICENSE").read_text(encoding="utf-8").lstrip().startswith("MIT License")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["license"] == "MIT"
    assert "LICENSE" in project["license-files"]
