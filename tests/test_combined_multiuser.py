"""Combined integration: profiles + inferred timezone + refresh guard."""

from __future__ import annotations

from pathlib import Path

import pytest
from fake_provider import FakeProvider

import surf_pal.server as server


async def test_scoped_profiles_inferred_timezone_and_refresh_guard_together(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profiles = tmp_path / "profiles"
    monkeypatch.setenv("SURF_PAL_PROFILES_DIR", str(profiles))
    monkeypatch.setenv("SURF_PAL_ALLOW_REFRESH", "0")
    provider = FakeProvider()
    monkeypatch.setattr(server, "_provider", provider)

    await server.mcp.call_tool(
        "save_spot",
        {
            "name": "Bombinhas",
            "lat": -27.158,
            "lng": -48.492,
            "facing_degrees": 90,
            "profile_id": "111",
        },
    )
    await server.mcp.call_tool(
        "save_spot",
        {
            "name": "Lisbon",
            "lat": 38.72,
            "lng": -9.14,
            "facing_degrees": 180,
            "profile_id": "222",
        },
    )

    args = {
        "start": "2026-12-08T00:00",
        "hours": 1,
        "interval_hours": 1,
        "units": "metric",
    }
    first = await server.mcp.call_tool("surf_forecast", {**args, "profile_id": "111"})
    first_payload = first.structured_content
    assert first_payload is not None
    assert first_payload["spot"]["name"] == "Bombinhas"
    assert first_payload["timezone"] == "America/Sao_Paulo"
    assert first_payload["window"]["start_local"] == "2026-12-08T00:00-03:00"
    assert first_payload["hours"][0]["time"] == "2026-12-08T03:00:00+00:00"
    assert first_payload["data"]["requests_used"] == 1

    cached = await server.mcp.call_tool(
        "surf_forecast", {**args, "profile_id": "111", "refresh": True}
    )
    cached_payload = cached.structured_content
    assert cached_payload is not None
    assert cached_payload["timezone"] == "America/Sao_Paulo"
    assert cached_payload["data"]["cached"] is True
    assert cached_payload["data"]["requests_used"] == 0
    assert len(provider.calls) == 1

    other = await server.mcp.call_tool("surf_forecast", {**args, "profile_id": "222"})
    other_payload = other.structured_content
    assert other_payload is not None
    assert other_payload["spot"]["name"] == "Lisbon"
    assert other_payload["timezone"] == "Europe/Lisbon"
    assert other_payload["window"]["start_local"] == "2026-12-08T00:00+00:00"
    assert other_payload["hours"][0]["time"] == "2026-12-08T00:00:00+00:00"
    assert other_payload["data"]["requests_used"] == 1
    assert len(provider.calls) == 2
