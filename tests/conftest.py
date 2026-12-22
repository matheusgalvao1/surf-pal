"""Shared test setup."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORMGLASS_API_KEY", "test-key")
    # Snapshots must never leak between tests (or into the user's real cache).
    monkeypatch.setenv("SURF_PAL_CACHE_DIR", str(tmp_path / "cache"))
    # Never read or write the developer's real spots.json.
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(tmp_path / "spots.json"))
    for name in (
        "SURF_PAL_ALLOW_REFRESH",
        "SURF_PAL_DAILY_CALL_BUDGET",
        "SURF_PAL_DEFAULT_SPOT",
        "SURF_PAL_PROFILES_DIR",
        "SURF_PAL_PROVIDER",
        "SURF_PAL_TIMEZONE",
        "SURF_PAL_UNITS",
        "SURF_PAL_SOURCE",
        "SURF_PAL_DISABLE_GEOCODER",
    ):
        monkeypatch.delenv(name, raising=False)
