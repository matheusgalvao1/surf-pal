"""End-to-end tool tests against a mocked Stormglass API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import httpx2 as httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import surf_pal.server as server
from surf_pal.client import StormglassClient
from surf_pal.osm import OsmClient
from surf_pal.providers.stormglass import StormglassProvider

BASE = "/v2"


def _hour(
    time: str,
    *,
    wave: float = 1.5,
    period: float = 12.0,
    direction: float = 160.0,
    wind: float = 3.0,
    wind_direction: float = 350.0,
    gust: float = 5.0,
) -> dict[str, Any]:
    return {
        "time": time,
        "waveHeight": {"sg": wave},
        "wavePeriod": {"sg": period},
        "waveDirection": {"sg": direction},
        "swellHeight": {"sg": round(wave * 0.8, 2)},
        "swellPeriod": {"sg": period},
        "swellDirection": {"sg": direction},
        "secondarySwellHeight": {"sg": 0.3},
        "secondarySwellPeriod": {"sg": 7.0},
        "secondarySwellDirection": {"sg": 100.0},
        "windSpeed": {"sg": wind},
        "windDirection": {"sg": wind_direction},
        "gust": {"sg": gust},
        "waterTemperature": {"sg": 22.0},
        "airTemperature": {"sg": 26.0},
        "cloudCover": {"sg": 40.0},
        "precipitation": {"sg": 0.0},
        "seaLevel": {"sg": 0.45},
    }


def _weather_payload() -> dict[str, Any]:
    hours = [_hour(f"2026-12-08T{hour:02d}:00:00+00:00") for hour in range(0, 7)]
    return {"hours": hours, "meta": {"dailyQuota": 10, "requestCount": 3}}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Point the server at a fake API and return the captured requests."""
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path.endswith("/weather/point"):
            return httpx.Response(200, json=_weather_payload())
        if path.endswith("/tide/extremes/point"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"time": "2026-12-08T03:00:00+00:00", "height": 1.2, "type": "high"},
                        {"time": "2026-12-08T09:30:00+00:00", "height": 0.2, "type": "low"},
                    ],
                    "meta": {
                        "station": {"name": "test-harbour", "distance": 61.0, "source": "sg"},
                        "dailyQuota": 10,
                        "requestCount": 4,
                    },
                },
            )
        if path.endswith("/tide/sea-level/point"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"time": "2026-12-08T00:00:00+00:00", "sg": 0.4},
                        {"time": "2026-12-08T01:00:00+00:00", "sg": 0.7},
                        {"time": "2026-12-08T02:00:00+00:00", "sg": 0.5},
                    ],
                    "meta": {"dailyQuota": 10, "requestCount": 5},
                },
            )
        if path.endswith("/astronomy/point"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "time": "2026-12-08T00:00:00+00:00",
                            "sunrise": "2026-12-08T08:00:00+00:00",
                            "sunset": "2026-12-08T21:30:00+00:00",
                            "civilDawn": "2026-12-08T07:35:00+00:00",
                            "moonFraction": 0.8,
                            "moonPhase": {
                                "current": {"text": "Waning gibbous"},
                                "closest": {"text": "Full moon"},
                            },
                        }
                    ],
                    "meta": {"dailyQuota": 10, "requestCount": 6},
                },
            )
        if path.endswith("/elevation/point"):
            return httpx.Response(
                200,
                json={
                    "data": {"elevation": -12.3},
                    "meta": {
                        "dailyQuota": 10,
                        "requestCount": 6,
                        "distance": 0.4,
                        "elevation": {"unit": "m", "source": "GEBCO"},
                    },
                },
            )
        if path.endswith("/tide/stations/area"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"name": "far", "lat": 0.9, "lng": 0.9, "source": "sg"},
                        {"name": "near", "lat": 0.01, "lng": 0.01, "source": "sg"},
                    ],
                    "meta": {"dailyQuota": 10, "requestCount": 7, "cost": 0},
                },
            )
        return httpx.Response(404, json={"errors": {"key": f"unexpected path {path}"}})

    client = StormglassClient(api_key="test-key", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_provider", StormglassProvider(client))
    return requests


SURF_CALL = {
    "lat": -22.97,
    "lng": -43.03,
    "start": "2026-12-08T00:00",
    "end": "2026-12-08T06:00",
    "interval_hours": 1,
    "timezone": "UTC",
    "units": "metric",
}


async def test_every_tool_is_registered_with_descriptions() -> None:
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    assert set(tools) == {
        "surf_forecast",
        "tide_extremes",
        "tide_sea_level",
        "astronomy",
        "fetch_point_data",
        "find_tide_stations",
        "get_elevation",
        "list_spots",
        "save_spot",
        "set_default_spot",
        "find_spot",
        "describe_spot",
        "check_api_key",
    }
    for tool in tools.values():
        assert tool.description, f"{tool.name} has no description"
        assert tool.input_schema.get("properties") is not None

    surf_props = tools["surf_forecast"].input_schema["properties"]
    assert "spot" in surf_props and "lat" in surf_props
    assert surf_props["lat"]["description"]
    assert surf_props["lat"]["anyOf"][0]["minimum"] == -90
    assert surf_props["lat"]["anyOf"][0]["maximum"] == 90


async def test_surf_forecast_builds_scored_hours(api: list[httpx.Request]) -> None:
    result = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    payload = result.structured_content
    assert payload is not None

    assert len(payload["hours"]) == 7
    first = payload["hours"][0]
    assert first["time"] == "2026-12-08T00:00:00+00:00"
    assert first["time_local"] == "2026-12-08T00:00+00:00"
    assert first["wave"]["height"] == 1.5
    assert first["wave"]["period_s"] == 12.0
    assert first["wave"]["direction"] == "SSE"
    assert first["sea_level"] == 0.5
    assert first["score"] is not None and 0 <= first["score"] <= 10
    assert first["rating"] in {"epic", "good", "fair", "poor", "flat", "blown out", "unknown"}
    assert payload["summary"]["best_window"] is not None
    assert payload["summary"]["best_window"]["samples"] == 2
    assert payload["summary"]["best_window"]["span_hours"] == 2.0
    assert len(payload["summary"]["days"]) == 1
    assert payload["quota"] == {"daily": 10, "used": 3, "remaining": 7}

    # One API request for the whole report.
    assert len(api) == 1
    query = api[0].url.params
    assert "swellHeight" in query["params"]
    assert "source" not in query  # 'all' = every model, same single credit
    assert payload["source"] == "all"
    assert payload["models"] == ["sg"]
    assert payload["primary_model"] == "sg"
    assert payload["data"]["requests_used"] == 1
    assert payload["data"]["cached"] is False


async def test_second_call_reuses_the_stored_snapshot(api: list[httpx.Request]) -> None:
    first = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    second = await server.mcp.call_tool("surf_forecast", SURF_CALL)

    first_payload = first.structured_content
    second_payload = second.structured_content
    assert first_payload is not None and second_payload is not None
    assert first_payload["data"]["requests_used"] == 1
    assert second_payload["data"]["requests_used"] == 0
    assert second_payload["data"]["cached"] is True
    assert second_payload["data"]["stale"] is False
    assert len(api) == 1


async def test_snapshot_covers_windows_narrower_than_the_fetch(
    api: list[httpx.Request],
) -> None:
    """The first call fetches wide; a different window of the same spot is free."""
    await server.mcp.call_tool("surf_forecast", SURF_CALL)
    narrow = await server.mcp.call_tool(
        "surf_forecast", {**SURF_CALL, "start": "2026-12-08T02:00", "end": "2026-12-08T04:00"}
    )
    payload = narrow.structured_content
    assert payload is not None
    assert payload["data"]["requests_used"] == 0
    assert [hour["time"][11:16] for hour in payload["hours"]] == ["02:00", "03:00", "04:00"]
    assert len(api) == 1


async def test_multi_model_spread_and_confidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Several models in one response become a spread plus a confidence label."""

    async def handler(request: httpx.Request) -> httpx.Response:
        hours = [
            {
                "time": f"2026-12-08T0{hour}:00:00+00:00",
                "waveHeight": {"sg": 1.6, "noaa": 1.4, "ecmwf": 2.2},
                "swellHeight": {"sg": 1.4},
                "swellPeriod": {"sg": 12.0, "ecmwf": 14.0},
                "swellDirection": {"sg": 170.0},
                "wavePeriod": {"sg": 9.0},
                "waveDirection": {"sg": 170.0},
                "windSpeed": {"sg": 4.0, "noaa": 3.0},
                "windDirection": {"sg": 350.0},
                "gust": {"sg": 6.0},
                "waterTemperature": {"sg": 22.0},
                "seaLevel": {"sg": 0.4},
            }
            for hour in range(3)
        ]
        return httpx.Response(
            200, json={"hours": hours, "meta": {"dailyQuota": 10, "requestCount": 1}}
        )

    client = StormglassClient(api_key="test-key", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_provider", StormglassProvider(client))

    result = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    payload = result.structured_content
    assert payload is not None
    hour = payload["hours"][0]
    assert payload["models"] == ["ecmwf", "noaa", "sg"]
    assert hour["wave"]["height"] == 1.6  # the sg blend is the primary value
    assert hour["model_spread"]["wave_height"] == [1.4, 2.2]
    assert hour["model_spread"]["swell_period"] == [12.0, 14.0]
    assert hour["confidence"] == "low"  # models disagree by 0.8 m


async def test_surf_forecast_supports_multiple_sources(
    api: list[httpx.Request],
) -> None:
    result = await server.mcp.call_tool("surf_forecast", {**SURF_CALL, "source": "noaa"})
    payload = result.structured_content
    assert payload is not None
    # Falls back to the mean of whatever sources the API returned.
    assert payload["hours"][0]["wave"]["height"] == 1.5
    assert api[0].url.params["source"] == "noaa"


async def test_surf_forecast_uses_saved_spot_geometry(
    api: list[httpx.Request],
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spots_file = tmp_path / "spots.json"
    spots_file.write_text(
        json.dumps(
            {
                "spots": {
                    "test-break": {
                        "name": "Test Break",
                        "aliases": ["tb"],
                        "lat": -22.97,
                        "lng": -43.03,
                        "facing_degrees": 170,
                        "offshore_wind_from": 350,
                        "ideal_swell_height_m": [1.0, 2.0],
                        "ideal_swell_period_s": [9, 15],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(spots_file))

    result = await server.mcp.call_tool(
        "surf_forecast", {**SURF_CALL, "spot": "tb", "lat": None, "lng": None}
    )
    payload = result.structured_content
    assert payload is not None

    assert payload["spot"]["name"] == "Test Break"
    assert payload["spot"]["lat"] == -22.97
    first = payload["hours"][0]
    assert first["wind"]["relation"] == "offshore"
    assert first["swell_alignment"] == "aligned"
    assert first["score"] >= 7.0
    assert first["rating"] in {"good", "epic"}


async def test_scoring_prefers_swell_period(monkeypatch: pytest.MonkeyPatch) -> None:
    """Combined wave period must not drag the score down when the swell is long."""

    async def handler(request: httpx.Request) -> httpx.Response:
        hour = _hour("2026-12-08T00:00:00+00:00", period=13.0)
        hour["wavePeriod"] = {"sg": 6.0}
        return httpx.Response(
            200, json={"hours": [hour], "meta": {"dailyQuota": 10, "requestCount": 1}}
        )

    client = StormglassClient(api_key="test-key", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_provider", StormglassProvider(client))

    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            **SURF_CALL,
            "start": "2026-12-08T00:00",
            "end": "2026-12-08T01:00",
            "interval_hours": 1,
        },
    )
    payload = result.structured_content
    assert payload is not None
    hour = payload["hours"][0]
    assert hour["wave"]["period_s"] == 6.0
    assert hour["swell"]["period_s"] == 13.0
    assert hour["score"] >= 7.0


async def test_hours_means_readings_not_end_offset(api: list[httpx.Request]) -> None:
    """hours=3 should return three hourly readings, not four."""
    result = await server.mcp.call_tool(
        "surf_forecast",
        {**SURF_CALL, "start": "2026-12-08T00:00", "end": None, "hours": 3},
    )
    payload = result.structured_content
    assert payload is not None
    assert [hour["time"][11:16] for hour in payload["hours"]] == ["00:00", "01:00", "02:00"]


async def test_quota_exhaustion_serves_stale_snapshot(
    api: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    assert first.structured_content is not None
    assert first.structured_content["data"]["requests_used"] == 1

    # Pretend the snapshot is old and today's quota is gone.
    monkeypatch.setattr(server, "SNAPSHOT_TTL_HOURS", 0.0)
    server.get_provider().client.quota = {"dailyQuota": 10, "requestCount": 10}

    second = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    payload = second.structured_content
    assert payload is not None
    assert payload["data"]["stale"] is True
    assert payload["data"]["requests_used"] == 0
    assert "note" in payload["data"]
    assert len(api) == 1


async def test_quota_exhausted_without_snapshot_is_a_clear_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made when the quota is gone")

    client = StormglassClient(api_key="test-key", transport=httpx.MockTransport(handler))
    client.quota = {"dailyQuota": 10, "requestCount": 10}
    monkeypatch.setattr(server, "_provider", StormglassProvider(client))

    with pytest.raises(ToolError, match="quota is exhausted"):
        await server.mcp.call_tool("surf_forecast", SURF_CALL)


async def test_tide_tools_always_use_the_station_endpoint(
    api: list[httpx.Request],
) -> None:
    """A cached forecast must not leak into tides: weather `seaLevel` is a residual."""
    await server.mcp.call_tool("surf_forecast", SURF_CALL)
    assert len(api) == 1

    extremes = await server.mcp.call_tool(
        "tide_extremes",
        {**SURF_CALL, "start": "2026-12-08T00:00", "end": "2026-12-08T23:00"},
    )
    levels = await server.mcp.call_tool(
        "tide_sea_level",
        {**SURF_CALL, "start": "2026-12-08T00:00", "end": "2026-12-08T03:00"},
    )
    assert extremes.structured_content is not None
    assert levels.structured_content is not None
    assert extremes.structured_content["basis"] == "api"
    assert levels.structured_content["basis"] == "api"
    assert len(api) == 3


async def test_naive_times_are_read_in_the_requested_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'2026-12-07T21:00' with a Sao Paulo timezone means 21:00 local, not UTC."""
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.url.params))
        return httpx.Response(200, json=_weather_payload())

    client = StormglassClient(api_key="test-key", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_provider", StormglassProvider(client))

    result = await server.mcp.call_tool(
        "surf_forecast",
        {
            "lat": -22.97,
            "lng": -43.03,
            "start": "2026-12-07T21:00",
            "hours": 4,
            "interval_hours": 1,
            "timezone": "America/Sao_Paulo",
            "units": "metric",
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["hours"][0]["time_local"] == "2026-12-07T21:00-03:00"
    assert payload["hours"][-1]["time_local"] == "2026-12-08T00:00-03:00"
    # The API is asked in UTC, and the snapshot is fetched wide (10 days).
    assert captured["start"].endswith("+00:00") and captured["end"].endswith("+00:00")
    asked_start = datetime.fromisoformat(captured["start"])
    asked_end = datetime.fromisoformat(captured["end"])
    assert asked_end - asked_start == timedelta(hours=239)


async def test_save_spot_persists_and_becomes_the_default(
    api: list[httpx.Request], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spots_file = tmp_path / "spots.json"
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(spots_file))

    result = await server.mcp.call_tool(
        "save_spot",
        {
            "name": "Praia do Rosa",
            "aliases": ["rosa"],
            "lat": -28.1265,
            "lng": -48.6477,
            "facing_degrees": 85,
            "ideal_swell_height_m": [1.0, 2.0],
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["saved"] is True
    assert payload["key"] == "praia-do-rosa"
    assert payload["default"] == "praia-do-rosa"  # first spot becomes the default
    assert payload["default_source"] == "spots.json"

    document = json.loads(spots_file.read_text())
    assert document["default"] == "praia-do-rosa"
    record = document["spots"]["praia-do-rosa"]
    assert record["name"] == "Praia do Rosa"
    assert record["facing_degrees"] == 85
    assert record["aliases"] == ["rosa"]
    assert "offshore_wind_from" not in record  # derived at read time, not stored

    # The saved default is picked up immediately, no restart.
    forecast = await server.mcp.call_tool(
        "surf_forecast", {"start": "2026-12-08T00:00", "hours": 4, "timezone": "UTC"}
    )
    assert forecast.structured_content is not None
    assert forecast.structured_content["spot"]["name"] == "Praia do Rosa"


async def test_set_default_spot_switches_the_spot(
    api: list[httpx.Request], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spots_file = tmp_path / "spots.json"
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(spots_file))

    for name in ("Home", "Joaquina"):
        await server.mcp.call_tool("save_spot", {"name": name, "lat": -22.97, "lng": -43.03})

    listing = await server.mcp.call_tool("list_spots", {})
    assert listing.structured_content is not None
    assert listing.structured_content["default"] == "home"  # first stays default

    result = await server.mcp.call_tool("set_default_spot", {"name": "joaquina"})
    payload = result.structured_content
    assert payload is not None
    assert payload["default"] == "joaquina"
    assert payload["key"] == "joaquina"

    forecast = await server.mcp.call_tool(
        "surf_forecast", {"start": "2026-12-08T00:00", "hours": 4, "timezone": "UTC"}
    )
    assert forecast.structured_content is not None
    assert forecast.structured_content["spot"]["name"] == "Joaquina"


async def test_set_default_spot_accepts_aliases(
    api: list[httpx.Request], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spots_file = tmp_path / "spots.json"
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(spots_file))
    await server.mcp.call_tool(
        "save_spot",
        {"name": "Itacoatiara", "aliases": ["ita"], "lat": -22.97, "lng": -43.03},
    )
    result = await server.mcp.call_tool("set_default_spot", {"name": "ita"})
    assert result.structured_content is not None
    assert result.structured_content["key"] == "itacoatiara"


async def test_set_default_spot_rejects_unknown_names(
    api: list[httpx.Request], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(tmp_path / "spots.json"))
    with pytest.raises(ToolError, match="Unknown spot"):
        await server.mcp.call_tool("set_default_spot", {"name": "nowhere"})


async def test_save_spot_rejects_bad_ideal_ranges(
    api: list[httpx.Request], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(tmp_path / "spots.json"))
    with pytest.raises(ToolError, match="min < max"):
        await server.mcp.call_tool(
            "save_spot",
            {"name": "X", "lat": -22.97, "lng": -43.03, "ideal_swell_height_m": [2.0, 1.0]},
        )


async def test_default_spot_answers_without_coordinates(
    api: list[httpx.Request], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spots_file = tmp_path / "spots.json"
    spots_file.write_text(
        json.dumps(
            {
                "spots": {
                    "home": {
                        "name": "Home Break",
                        "lat": -22.97,
                        "lng": -43.03,
                        "facing_degrees": 170,
                        "offshore_wind_from": 350,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(spots_file))
    monkeypatch.setenv("SURF_PAL_DEFAULT_SPOT", "home")

    result = await server.mcp.call_tool("surf_forecast", {"start": "2026-12-08T00:00", "hours": 4})
    payload = result.structured_content
    assert payload is not None
    assert payload["spot"]["name"] == "Home Break"
    assert payload["hours"][0]["wind"]["relation"] == "offshore"

    # The other location-taking tools fall back to the same spot.
    tides = await server.mcp.call_tool(
        "tide_extremes", {"start": "2026-12-08T00:00", "end": "2026-12-08T23:00"}
    )
    assert tides.structured_content is not None
    assert tides.structured_content["station"]["name"] == "test-harbour"


async def test_unknown_default_spot_names_the_variable(
    api: list[httpx.Request], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spots_file = tmp_path / "spots.json"
    spots_file.write_text('{"spots": {}}', encoding="utf-8")
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(spots_file))
    monkeypatch.setenv("SURF_PAL_DEFAULT_SPOT", "nowhere")

    with pytest.raises(ToolError, match="SURF_PAL_DEFAULT_SPOT"):
        await server.mcp.call_tool("surf_forecast", {})


def _osm_client(handler: Any) -> OsmClient:
    return OsmClient(transport=httpx.MockTransport(handler), min_interval=0.0, cache_ttl=0)


NOMINATIM_BEACH = {
    "lat": "-27.1580",
    "lon": "-48.4920",
    "display_name": "Praia do Mariscal, Bombinhas, Santa Catarina, Brasil",
    "name": "Praia do Mariscal",
    "class": "natural",
    "type": "beach",
    "importance": 0.31,
    "address": {"city": "Bombinhas", "state": "Santa Catarina", "country": "Brasil"},
}


def _coastline_elements(segments: int = 10) -> dict[str, Any]:
    points = [{"lat": -27.18 + index * 0.001, "lon": -48.49} for index in range(segments + 1)]
    return {"elements": [{"type": "way", "geometry": points}]}


async def test_find_spot_prefers_saved_spots_without_network(
    api: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    await server.mcp.call_tool(
        "save_spot",
        {"name": "Mariscal", "aliases": ["maris"], "lat": -27.16, "lng": -48.492},
    )

    async def forbidden(request: httpx.Request) -> httpx.Response:
        raise AssertionError("the geocoder must not be called for a saved spot")

    monkeypatch.setattr(server, "_osm", _osm_client(forbidden))

    result = await server.mcp.call_tool("find_spot", {"query": "maris"})
    payload = result.structured_content
    assert payload is not None
    assert payload["found"] is True
    assert payload["source"] == "spots.json"
    assert payload["candidates"][0]["saved_as"] == "mariscal"
    assert payload["candidates"][0]["name"] == "Mariscal"


async def test_find_spot_uses_the_geocoder(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[NOMINATIM_BEACH])

    monkeypatch.setattr(server, "_osm", _osm_client(handler))

    result = await server.mcp.call_tool("find_spot", {"query": "Mariscal, Bombinhas"})
    payload = result.structured_content
    assert payload is not None
    assert payload["found"] is True
    assert payload["source"] == "nominatim"
    candidate = payload["candidates"][0]
    assert candidate["name"] == "Praia do Mariscal"
    assert candidate["lat"] == pytest.approx(-27.158)
    assert candidate["region"] == "Bombinhas, Santa Catarina, Brasil"


async def test_find_spot_reports_no_match(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    monkeypatch.setattr(server, "_osm", _osm_client(handler))

    result = await server.mcp.call_tool("find_spot", {"query": "Nowhere At All"})
    payload = result.structured_content
    assert payload is not None
    assert payload["found"] is False
    assert payload["candidates"] == []
    assert "Do not guess" in payload["hint"]


async def test_find_spot_respects_the_offline_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURF_PAL_DISABLE_GEOCODER", "1")

    result = await server.mcp.call_tool("find_spot", {"query": "Mariscal"})
    payload = result.structured_content
    assert payload is not None
    assert payload["found"] is False
    assert "disabled" in payload["hint"]


async def test_describe_spot_proposes_orientation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/reverse"):
            return httpx.Response(200, json=NOMINATIM_BEACH)
        return httpx.Response(200, json=_coastline_elements())

    monkeypatch.setattr(server, "_osm", _osm_client(handler))

    result = await server.mcp.call_tool("describe_spot", {"lat": -27.17, "lng": -48.50})
    payload = result.structured_content
    assert payload is not None

    assert payload["nearby"]["name"] == "Praia do Mariscal"
    assert payload["proposal"]["facing_degrees"] == 90
    assert payload["proposal"]["offshore_wind_from"] == 270
    assert payload["proposal"]["name"] == "Praia do Mariscal"
    assert payload["orientation"]["confidence"] == "high"
    assert payload["orientation"]["evidence"]["segments"] == 10
    assert any(source.startswith("osm:") for source in payload["sources"])


async def test_describe_spot_keeps_the_confirmed_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    river = {**NOMINATIM_BEACH, "name": "Rio Pardo", "type": "river"}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/reverse"):
            return httpx.Response(200, json=river)
        return httpx.Response(200, json=_coastline_elements())

    monkeypatch.setattr(server, "_osm", _osm_client(handler))

    result = await server.mcp.call_tool(
        "describe_spot",
        {"lat": -27.1733, "lng": -48.5064, "name": "Mariscal"},
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["proposal"]["name"] == "Mariscal"
    assert any("Rio Pardo" in note for note in payload["notes"])


async def test_describe_spot_notes_an_inland_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Coastline ~1.5 km away: the coordinates are probably not on the sand.
    points = [{"lat": -27.19 + index * 0.001, "lon": -48.49} for index in range(8)]

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/reverse"):
            return httpx.Response(200, json=NOMINATIM_BEACH)
        return httpx.Response(200, json={"elements": [{"type": "way", "geometry": points}]})

    monkeypatch.setattr(server, "_osm", _osm_client(handler))

    result = await server.mcp.call_tool("describe_spot", {"lat": -27.175, "lng": -48.505})
    payload = result.structured_content
    assert payload is not None
    assert any("inland" in note for note in payload["notes"])


async def test_describe_spot_survives_osm_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    monkeypatch.setattr(server, "_osm", _osm_client(handler))

    result = await server.mcp.call_tool("describe_spot", {"lat": -27.17, "lng": -48.50})
    payload = result.structured_content
    assert payload is not None
    assert payload["proposal"] == {"lat": -27.17, "lng": -48.5}
    assert payload["orientation"] is None
    assert payload["notes"]


async def test_describe_spot_can_fetch_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    async def osm_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/reverse"):
            return httpx.Response(200, json=NOMINATIM_BEACH)
        return httpx.Response(200, json=_coastline_elements())

    async def stormglass_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/elevation/point")
        return httpx.Response(
            200,
            json={
                "data": {"elevation": -12.3},
                "meta": {"dailyQuota": 10, "requestCount": 1},
            },
        )

    monkeypatch.setattr(server, "_osm", _osm_client(osm_handler))
    client = StormglassClient(api_key="test-key", transport=httpx.MockTransport(stormglass_handler))
    monkeypatch.setattr(server, "_provider", StormglassProvider(client))

    result = await server.mcp.call_tool(
        "describe_spot", {"lat": -27.17, "lng": -48.50, "include_elevation": True}
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["elevation"]["meters"] == -12.3
    assert payload["elevation"]["meaning"] == "depth below sea level"
    assert "stormglass:elevation" in payload["sources"]


async def test_unknown_spot_is_a_readable_error(api: list[httpx.Request]) -> None:
    with pytest.raises(ToolError, match="Unknown spot"):
        await server.mcp.call_tool(
            "surf_forecast", {**SURF_CALL, "spot": "nowhere", "lat": None, "lng": None}
        )


async def test_spot_and_coordinates_conflict(api: list[httpx.Request]) -> None:
    with pytest.raises(ToolError, match="not both"):
        await server.mcp.call_tool("surf_forecast", {**SURF_CALL, "spot": "anything"})


async def test_missing_coordinates_is_a_readable_error(api: list[httpx.Request]) -> None:
    with pytest.raises(ToolError, match="Provide `lat` and `lng`"):
        await server.mcp.call_tool("surf_forecast", {"start": "2026-12-08T00:00"})


async def test_quota_error_is_surfaced(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            402,
            json={
                "errors": {"key": "API Quota Exceeded"},
                "meta": {"dailyQuota": 10, "requestCount": 11},
            },
        )

    client = StormglassClient(api_key="test-key", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_provider", StormglassProvider(client))

    with pytest.raises(ToolError, match="quota exhausted"):
        await server.mcp.call_tool("surf_forecast", SURF_CALL)


async def test_bad_api_key_is_surfaced(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"errors": {"key": "API Key is invalid"}})

    client = StormglassClient(api_key="wrong", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_provider", StormglassProvider(client))

    with pytest.raises(ToolError, match="rejected the API key"):
        await server.mcp.call_tool("surf_forecast", SURF_CALL)


async def test_missing_api_key_is_surfaced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STORMGLASS_API_KEY", raising=False)
    monkeypatch.setattr(server, "_provider", StormglassProvider(StormglassClient(api_key="")))

    with pytest.raises(ToolError, match="STORMGLASS_API_KEY is not set"):
        await server.mcp.call_tool("surf_forecast", SURF_CALL)


async def test_tide_extremes_converts_and_warns(api: list[httpx.Request]) -> None:
    result = await server.mcp.call_tool(
        "tide_extremes",
        {
            "lat": -22.97,
            "lng": -43.03,
            "start": "2026-12-08T00:00",
            "end": "2026-12-09T00:00",
            "timezone": "America/Sao_Paulo",
            "units": "metric",
        },
    )
    payload = result.structured_content
    assert payload is not None

    assert [row["type"] for row in payload["extremes"]] == ["high", "low"]
    assert payload["extremes"][0]["height"] == 1.2
    assert payload["extremes"][0]["time_local"] == "2026-12-08T00:00-03:00"
    assert payload["station"]["distance_km"] == 61.0
    assert "caveat" in payload


async def test_tide_sea_level_tracks_trend(api: list[httpx.Request]) -> None:
    result = await server.mcp.call_tool(
        "tide_sea_level",
        {
            "lat": -22.97,
            "lng": -43.03,
            "start": "2026-12-08T00:00",
            "end": "2026-12-08T02:00",
            "units": "metric",
            "timezone": "UTC",
        },
    )
    payload = result.structured_content
    assert payload is not None
    trends = [row["trend"] for row in payload["sea_level"]]
    assert trends == [None, "rising", "falling"]
    # Regression: Stormglass serves sea level at /tide/sea-level/point, not the
    # tide-extremes path.
    assert any(request.url.path.endswith("/v2/tide/sea-level/point") for request in api)
    assert all("/extremes/sea-level" not in request.url.path for request in api)


async def test_astronomy_localises_daylight(api: list[httpx.Request]) -> None:
    result = await server.mcp.call_tool(
        "astronomy",
        {
            "lat": -22.97,
            "lng": -43.03,
            "start": "2026-12-08T00:00",
            "timezone": "America/Sao_Paulo",
        },
    )
    payload = result.structured_content
    assert payload is not None
    day = payload["days"][0]
    assert day["date"] == "2026-12-07"  # 00:00 UTC is the previous evening locally
    assert day["sunrise"] == "2026-12-08T05:00-03:00"
    assert day["daylight_hours"] == 13.5
    assert day["moon_phase"]["closest"] == "Full moon"


async def test_fetch_point_data_keeps_raw_sources(api: list[httpx.Request]) -> None:
    result = await server.mcp.call_tool(
        "fetch_point_data",
        {
            "lat": -22.97,
            "lng": -43.03,
            "params": ["waveHeight", "windSpeed"],
            "start": "2026-12-08T00:00",
            "end": "2026-12-08T02:00",
            "interval_hours": 1,
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["endpoint"] == "weather"
    assert payload["hours"][0]["waveHeight"] == {"sg": 1.5}
    assert "swellHeight" not in payload["hours"][0]


async def test_fetch_point_data_requires_params(api: list[httpx.Request]) -> None:
    with pytest.raises(ToolError, match="`params` is required"):
        await server.mcp.call_tool("fetch_point_data", {"lat": -22.97, "lng": -43.03})


async def test_historical_needs_explicit_start(api: list[httpx.Request]) -> None:
    with pytest.raises(ToolError, match="historical"):
        await server.mcp.call_tool(
            "fetch_point_data",
            {"lat": -22.97, "lng": -43.03, "params": ["waveHeight"], "endpoint": "historical"},
        )


async def test_elevation_reports_depth(api: list[httpx.Request]) -> None:
    result = await server.mcp.call_tool(
        "get_elevation", {"lat": -22.97, "lng": -43.03, "units": "metric"}
    )
    payload = result.structured_content
    assert payload is not None
    assert payload["elevation"]["value"] == -12.3
    assert payload["elevation"]["meaning"] == "depth below sea level"
    assert payload["dataset"] == "GEBCO"


async def test_find_tide_stations_sorts_by_distance(api: list[httpx.Request]) -> None:
    result = await server.mcp.call_tool(
        "find_tide_stations", {"lat": 0.0, "lng": 0.0, "radius_km": 200}
    )
    payload = result.structured_content
    assert payload is not None
    assert [station["name"] for station in payload["stations"]] == ["near", "far"]
    assert payload["stations"][0]["distance_km"] < 5


async def test_check_api_key_reports_quota(api: list[httpx.Request]) -> None:
    result = await server.mcp.call_tool("check_api_key", {})
    payload = result.structured_content
    assert payload is not None
    assert payload["ok"] is True
    assert payload["quota"]["remaining"] == 3


async def test_list_spots_without_file(
    api: list[httpx.Request], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(tmp_path / "missing.json"))
    result = await server.mcp.call_tool("list_spots", {})
    payload = result.structured_content
    assert payload is not None
    assert payload["spots"] == []
    assert "hint" in payload
