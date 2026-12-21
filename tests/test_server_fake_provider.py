"""Provider-agnostic server tests driven by the canonical FakeProvider."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fake_provider import FakeProvider
from mcp.server.mcpserver.exceptions import ToolError

import surf_pal.server as server
from surf_pal.providers.base import Capability, ForecastHour, ProviderRequestError

SURF_CALL = {
    "lat": -22.97,
    "lng": -43.03,
    "start": "2026-12-08T00:00",
    "end": "2026-12-08T06:00",
    "interval_hours": 1,
    "timezone": "UTC",
    "units": "metric",
}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    provider = FakeProvider()
    monkeypatch.setattr(server, "_provider", provider)
    return provider


async def test_surf_forecast_uses_any_canonical_provider(fake: FakeProvider) -> None:
    result = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    payload = result.structured_content
    assert payload is not None

    assert len(payload["hours"]) == 7
    assert payload["hours"][0]["wave"]["height"] == 1.5
    assert payload["hours"][0]["wave"]["period_s"] == 12.0
    assert payload["models"] == ["sg"]
    assert payload["primary_model"] == "sg"
    assert payload["data"]["requests_used"] == 1
    assert payload["data"]["cached"] is False
    assert payload["quota"] is None
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == "fetch_forecast"

    # Same window is answered from the canonical snapshot without another fetch.
    second = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    assert second.structured_content is not None
    assert second.structured_content["data"]["requests_used"] == 0
    assert second.structured_content["data"]["cached"] is True
    assert len(fake.calls) == 1

    refreshed = await server.mcp.call_tool("surf_forecast", {**SURF_CALL, "refresh": True})
    assert refreshed.structured_content is not None
    assert refreshed.structured_content["data"]["requests_used"] == 1
    assert len(fake.calls) == 2


async def test_fake_provider_quota_exhaustion_serves_stale(
    fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    assert first.structured_content is not None

    monkeypatch.setattr(server, "SNAPSHOT_TTL_HOURS", 0.0)
    fake.quota_exhausted_value = True
    second = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    payload = second.structured_content
    assert payload is not None
    assert payload["data"]["stale"] is True
    assert payload["data"]["requests_used"] == 0
    assert len(fake.calls) == 1


async def test_fake_provider_quota_exhausted_without_snapshot(fake: FakeProvider) -> None:
    fake.quota_exhausted_value = True
    with pytest.raises(ToolError, match="quota is exhausted"):
        await server.mcp.call_tool("surf_forecast", SURF_CALL)


async def test_provider_error_becomes_a_readable_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeProvider(errors={"fetch_forecast": ProviderRequestError("provider unavailable")})
    monkeypatch.setattr(server, "_provider", provider)
    with pytest.raises(ToolError, match="provider unavailable"):
        await server.mcp.call_tool("surf_forecast", SURF_CALL)


async def test_missing_capability_is_a_readable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = FakeProvider(capabilities=frozenset({Capability.FORECAST}))
    monkeypatch.setattr(server, "_provider", provider)

    with pytest.raises(ToolError, match="does not support elevation"):
        await server.mcp.call_tool("get_elevation", {"lat": -22.97, "lng": -43.03})
    with pytest.raises(ToolError, match="does not support tide extremes"):
        await server.mcp.call_tool(
            "tide_extremes", {"lat": -22.97, "lng": -43.03, "start": "2026-12-08T00:00"}
        )
    with pytest.raises(ToolError, match="does not support raw point data"):
        await server.mcp.call_tool(
            "fetch_point_data",
            {"lat": -22.97, "lng": -43.03, "params": ["waveHeight"]},
        )


async def test_other_tools_render_canonical_provider_data(fake: FakeProvider) -> None:
    extremes = await server.mcp.call_tool(
        "tide_extremes",
        {
            "lat": -22.97,
            "lng": -43.03,
            "start": "2026-12-08T00:00",
            "end": "2026-12-08T23:00",
            "timezone": "UTC",
            "units": "metric",
        },
    )
    extremes_payload = extremes.structured_content
    assert extremes_payload is not None
    assert extremes_payload["basis"] == "api"
    assert [row["type"] for row in extremes_payload["extremes"]] == ["high", "low"]
    assert extremes_payload["station"]["name"] == "test-harbour"
    assert "caveat" in extremes_payload

    levels = await server.mcp.call_tool(
        "tide_sea_level",
        {
            "lat": -22.97,
            "lng": -43.03,
            "start": "2026-12-08T00:00",
            "end": "2026-12-08T02:00",
            "timezone": "UTC",
        },
    )
    levels_payload = levels.structured_content
    assert levels_payload is not None
    assert [row["trend"] for row in levels_payload["sea_level"]] == [None, "rising", "falling"]

    astronomy = await server.mcp.call_tool(
        "astronomy",
        {
            "lat": -22.97,
            "lng": -43.03,
            "start": "2026-12-08T00:00",
            "timezone": "America/Sao_Paulo",
        },
    )
    astronomy_payload = astronomy.structured_content
    assert astronomy_payload is not None
    assert astronomy_payload["days"][0]["sunrise"] == "2026-12-08T05:00-03:00"
    assert astronomy_payload["days"][0]["daylight_hours"] == 13.5

    elevation = await server.mcp.call_tool(
        "get_elevation", {"lat": -22.97, "lng": -43.03, "units": "metric"}
    )
    elevation_payload = elevation.structured_content
    assert elevation_payload is not None
    assert elevation_payload["elevation"]["meters"] == -12.3
    assert elevation_payload["dataset"] == "GEBCO"

    stations = await server.mcp.call_tool(
        "find_tide_stations", {"lat": 0.0, "lng": 0.0, "radius_km": 200}
    )
    stations_payload = stations.structured_content
    assert stations_payload is not None
    assert [row["name"] for row in stations_payload["stations"]] == ["near", "far"]

    raw = await server.mcp.call_tool(
        "fetch_point_data",
        {
            "lat": -22.97,
            "lng": -43.03,
            "params": ["waveHeight"],
            "start": "2026-12-08T00:00",
            "end": "2026-12-08T02:00",
            "interval_hours": 1,
            "timezone": "UTC",
        },
    )
    raw_payload = raw.structured_content
    assert raw_payload is not None
    assert raw_payload["hours"][0]["waveHeight"] == {"sg": 1.5}

    check = await server.mcp.call_tool("check_api_key", {})
    check_payload = check.structured_content
    assert check_payload is not None
    assert check_payload["ok"] is True
    assert check_payload["message"] == "API key works."


async def test_provider_horizon_is_respected(fake: FakeProvider) -> None:
    fake.max_forecast_hours = 48
    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            "lat": -22.97,
            "lng": -43.03,
            "start": "2026-12-08T00:00",
            "hours": 100,
            "interval_hours": 1,
            "timezone": "UTC",
            "units": "metric",
        },
    )
    payload = result.structured_content
    assert payload is not None
    # The default FakeProvider has 7 hours of data; the fetch window itself is
    # clamped to the provider's horizon (asserted through the recorded query).
    query = fake.calls[0][1]
    assert (query.end - query.start).total_seconds() / 3600 == 47


async def test_fake_provider_custom_canonical_data(fake: FakeProvider) -> None:
    fake.hours = [
        ForecastHour(
            time=datetime(2026, 12, 8, 0, tzinfo=UTC),
            wave_height_m=2.4,
            wave_period_s=16.0,
            swell_height_m=2.0,
            swell_period_s=16.0,
            swell_direction_deg=180.0,
            wind_speed_ms=1.0,
            wind_gust_ms=2.0,
            wind_direction_deg=0.0,
            water_temperature_c=18.0,
        )
    ]
    fake.models = ["sg", "noaa"]
    fake.primary_model = "sg"

    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            "lat": -22.97,
            "lng": -43.03,
            "start": "2026-12-08T00:00",
            "end": "2026-12-08T01:00",
            "interval_hours": 1,
            "timezone": "UTC",
            "units": "metric",
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["hours"][0]["wave"]["height"] == 2.4
    assert payload["hours"][0]["swell"]["period_s"] == 16.0
    assert payload["models"] == ["sg", "noaa"]
