"""The published version must follow pyproject, which is the only place it lives."""

from __future__ import annotations

import tomllib
from pathlib import Path

import surf_pal

ROOT = Path(__file__).resolve().parents[1]


def test_version_comes_from_pyproject() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert surf_pal.__version__ == data["project"]["version"]
