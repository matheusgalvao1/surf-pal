"""Spot-derived timezone resolution and relative-window handling."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from fake_provider import FakeProvider, default_hours

import surf_pal.server as server
import surf_pal.timeutil as timeutil

BOMBINHAS = {"lat": -27.158, "lng": -48.492}
LISBON = {"lat": 38.72, "lng": -9.14}


def test_timezone_for_coords_resolves_offline() -> None:
    assert timeutil.timezone_for_coords(-27.158, -48.492) == ZoneInfo("America/Sao_Paulo")
    assert timeutil.timezone_for_coords(38.72, -9.14) == ZoneInfo("Europe/Lisbon")
    # Open water must not yield a synthetic Etc/GMT zone; it falls back to env.
    assert timeutil.timezone_for_coords(38.5, -10.5) is None


async def test_surf_forecast_infers_timezone_from_coordinates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_provider", FakeProvider())
    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            **BOMBINHAS,
            "start": "2026-12-08T03:00",
            "hours": 1,
            "interval_hours": 1,
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["timezone"] == "America/Sao_Paulo"
    assert payload["window"]["start_local"] == "2026-12-08T03:00-03:00"
    assert payload["window"]["start_utc"] == "2026-12-08T06:00:00+00:00"
    assert payload["hours"][0]["time"] == "2026-12-08T06:00:00+00:00"
    assert payload["hours"][0]["time_local"] == "2026-12-08T03:00-03:00"


async def test_surf_forecast_infers_other_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_provider", FakeProvider())
    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            **LISBON,
            "start": "2026-12-08T00:00",
            "hours": 1,
            "interval_hours": 1,
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["timezone"] == "Europe/Lisbon"
    assert payload["hours"][0]["time_local"] == "2026-12-08T00:00+00:00"


async def test_explicit_timezone_wins_over_spot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_provider", FakeProvider())
    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            **BOMBINHAS,
            "start": "2026-12-08T00:00",
            "hours": 1,
            "interval_hours": 1,
            "timezone": "UTC",
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["timezone"] == "UTC"
    assert payload["window"]["start_local"] == "2026-12-08T00:00+00:00"
    assert payload["hours"][0]["time"] == "2026-12-08T00:00:00+00:00"


async def test_offshore_coordinates_fall_back_to_env_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_provider", FakeProvider())
    monkeypatch.setenv("SURF_PAL_TIMEZONE", "Europe/Lisbon")
    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            "lat": 38.5,
            "lng": -10.5,
            "start": "2026-12-08T00:00",
            "hours": 1,
            "interval_hours": 1,
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["timezone"] == "Europe/Lisbon"


async def test_fallback_to_env_timezone_when_coords_have_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_provider", FakeProvider())
    monkeypatch.setattr(server, "timezone_for_coords", lambda lat, lng: None)
    monkeypatch.setenv("SURF_PAL_TIMEZONE", "Europe/Lisbon")
    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            **BOMBINHAS,
            "start": "2026-12-08T00:00",
            "hours": 1,
            "interval_hours": 1,
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["timezone"] == "Europe/Lisbon"


async def test_relative_window_today_uses_spot_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_utc = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)
    monkeypatch.setattr(timeutil, "now_utc", lambda: fixed_utc)
    monkeypatch.setattr(server, "now_utc", lambda: fixed_utc)
    provider = FakeProvider(
        hours=default_hours(start=datetime(2026, 12, 8, 3, tzinfo=UTC), count=6)
    )
    monkeypatch.setattr(server, "_provider", provider)

    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            **BOMBINHAS,
            "start": "today",
            "hours": 2,
            "interval_hours": 1,
        },
    )
    payload = result.structured_content
    assert payload is not None
    # At 02:00Z on Dec 9 it is still Dec 8 in Sao Paulo, so "today" is the 8th.
    assert payload["timezone"] == "America/Sao_Paulo"
    assert payload["window"]["start_local"] == "2026-12-08T00:00-03:00"
    assert payload["window"]["start_utc"] == "2026-12-08T03:00:00+00:00"
    assert payload["hours"][0]["time"] == "2026-12-08T03:00:00+00:00"


async def test_relative_window_today_with_explicit_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_utc = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)
    monkeypatch.setattr(timeutil, "now_utc", lambda: fixed_utc)
    monkeypatch.setattr(server, "now_utc", lambda: fixed_utc)
    provider = FakeProvider(
        hours=default_hours(start=datetime(2026, 12, 9, 0, tzinfo=UTC), count=3)
    )
    monkeypatch.setattr(server, "_provider", provider)

    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            **BOMBINHAS,
            "start": "today",
            "hours": 2,
            "interval_hours": 1,
            "timezone": "UTC",
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["timezone"] == "UTC"
    assert payload["window"]["start_local"] == "2026-12-09T00:00+00:00"
    assert payload["hours"][0]["time"] == "2026-12-09T00:00:00+00:00"


@pytest.mark.parametrize("tool", ["tide_extremes", "tide_sea_level", "astronomy"])
async def test_other_timezone_tools_infer_spot_timezone(
    tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_provider", FakeProvider())
    args = {**BOMBINHAS}
    if tool != "astronomy":
        args.update({"start": "2026-12-08T00:00", "end": "2026-12-08T23:00"})
    result = await server.mcp.call_tool(tool, args)
    payload = result.structured_content
    assert payload is not None
    assert payload["timezone"] == "America/Sao_Paulo"


async def test_saved_spot_coordinates_drive_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_provider", FakeProvider())
    await server.mcp.call_tool(
        "save_spot",
        {
            "name": "Bombinhas",
            "lat": -27.158,
            "lng": -48.492,
            "facing_degrees": 90,
        },
    )
    result = await server.mcp.call_tool(
        "surf_forecast",
        {"spot": "Bombinhas", "start": "2026-12-08T03:00", "hours": 1, "interval_hours": 1},
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["timezone"] == "America/Sao_Paulo"
    assert payload["spot"]["name"] == "Bombinhas"
