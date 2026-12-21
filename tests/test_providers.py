"""Tests for the canonical forecast model, Stormglass adapter and snapshot store."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from surf_pal.client import StormglassClient
from surf_pal.providers.base import ForecastHour, ForecastQuery, SwellComponent
from surf_pal.providers.openmeteo import OpenMeteoProvider
from surf_pal.providers.registry import create_provider
from surf_pal.providers.stormglass import StormglassProvider
from surf_pal.store import SNAPSHOT_VERSION, Snapshot, SnapshotStore


def _raw_hour(time: str = "2026-12-08T00:00:00+00:00") -> dict[str, Any]:
    return {
        "time": time,
        "waveHeight": {"sg": 1.6, "noaa": 1.4, "ecmwf": 2.2},
        "wavePeriod": {"sg": 9.0},
        "waveDirection": {"sg": 170.0},
        "swellHeight": {"sg": 1.4},
        "swellPeriod": {"sg": 12.0, "ecmwf": 14.0},
        "swellDirection": {"sg": 170.0},
        "secondarySwellHeight": {"sg": 0.3},
        "secondarySwellPeriod": {"sg": 7.0},
        "secondarySwellDirection": {"sg": 100.0},
        "windSpeed": {"sg": 4.0, "noaa": 3.0},
        "windDirection": {"sg": 350.0},
        "gust": {"sg": 6.0},
        "waterTemperature": {"sg": 22.0},
        "airTemperature": {"sg": 26.0},
        "cloudCover": {"sg": 40.0},
        "precipitation": {"sg": 0.0},
        "seaLevel": {"sg": 0.4},
    }


async def test_stormglass_provider_maps_payload_to_canonical_model() -> None:
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "hours": [_raw_hour()],
                "meta": {"dailyQuota": 10, "requestCount": 4},
            },
        )

    client = StormglassClient(api_key="test-key", transport=httpx.MockTransport(handler))
    provider = StormglassProvider(client)

    bundle = await provider.fetch_forecast(
        ForecastQuery(
            lat=-22.97,
            lng=-43.03,
            start=datetime(2026, 12, 8, 0, tzinfo=UTC),
            end=datetime(2026, 12, 8, 6, tzinfo=UTC),
            model="all",
        )
    )

    assert captured["lat"] == "-22.97"
    assert "source" not in captured
    assert "swellHeight" in captured["params"]

    assert len(bundle.hours) == 1
    hour = bundle.hours[0]
    assert hour.time == datetime(2026, 12, 8, 0, tzinfo=UTC)
    assert hour.wave_height_m == 1.6
    assert hour.wave_period_s == 9.0
    assert hour.swell_height_m == 1.4
    assert hour.swell_period_s == 12.0
    assert hour.secondary_swell == SwellComponent(height_m=0.3, period_s=7.0, direction_deg=100.0)
    assert hour.wind_speed_ms == 4.0
    assert hour.wind_gust_ms == 6.0
    assert hour.cloud_cover_pct == 40.0
    assert hour.model_values["wave_height"] == {"sg": 1.6, "noaa": 1.4, "ecmwf": 2.2}
    assert bundle.models == ["ecmwf", "noaa", "sg"]
    assert bundle.primary_model == "sg"
    assert bundle.requests_used == 1
    assert provider.quota_info() == {"daily": 10, "used": 4, "remaining": 6}


async def test_stormglass_provider_passes_explicit_source() -> None:
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.url.params))
        return httpx.Response(200, json={"hours": [_raw_hour()], "meta": {}})

    client = StormglassClient(api_key="test-key", transport=httpx.MockTransport(handler))
    provider = StormglassProvider(client)
    bundle = await provider.fetch_forecast(
        ForecastQuery(
            lat=0.0,
            lng=0.0,
            start=datetime(2026, 12, 8, 0, tzinfo=UTC),
            end=datetime(2026, 12, 8, 1, tzinfo=UTC),
            model="noaa",
        )
    )

    assert captured["source"] == "noaa"
    assert bundle.hours[0].wave_height_m == pytest.approx(1.4)


def test_forecast_hour_json_roundtrip() -> None:
    hour = ForecastHour(
        time=datetime(2026, 12, 8, 3, tzinfo=UTC),
        wave_height_m=1.5,
        wave_period_s=10.0,
        wave_direction_deg=160.0,
        swell_height_m=1.2,
        swell_period_s=12.0,
        swell_direction_deg=165.0,
        secondary_swell=SwellComponent(height_m=0.3, period_s=7.0, direction_deg=100.0),
        wind_speed_ms=4.0,
        wind_gust_ms=6.0,
        wind_direction_deg=350.0,
        water_temperature_c=22.0,
        air_temperature_c=26.0,
        cloud_cover_pct=40.0,
        precipitation_mm=0.0,
        sea_level_m=0.4,
        model_values={"wave_height": {"sg": 1.6, "noaa": 1.4}},
    )
    restored = ForecastHour.from_json(hour.to_json())
    assert restored == hour


def test_provider_registry_selects_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert create_provider().name == "stormglass"
    monkeypatch.setenv("SURF_PAL_PROVIDER", "openmeteo")
    assert isinstance(create_provider(), OpenMeteoProvider)
    monkeypatch.setenv("SURF_PAL_PROVIDER", "open-meteo")
    assert isinstance(create_provider(), OpenMeteoProvider)
    monkeypatch.setenv("SURF_PAL_PROVIDER", "nope")
    with pytest.raises(ValueError, match="Unknown provider"):
        create_provider()


def test_snapshot_store_roundtrip_separates_providers_and_ignores_v1(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    snapshot = Snapshot(
        lat=-22.97,
        lng=-43.03,
        source="all",
        fetched_at=datetime(2026, 12, 8, 0, tzinfo=UTC),
        hours=[ForecastHour(time=datetime(2026, 12, 8, 0, tzinfo=UTC), wave_height_m=1.5)],
        meta={},
        provider="stormglass",
        models=["sg"],
        primary_model="sg",
    )
    store.save(snapshot)

    loaded = store.load(-22.97, -43.03, "all", provider="stormglass")
    assert loaded is not None
    assert loaded.provider == "stormglass"
    assert loaded.models == ["sg"]
    assert loaded.hours == snapshot.hours
    assert store.load(-22.97, -43.03, "all", provider="openmeteo") is None

    legacy_path = tmp_path / "point_0.0000_0.0000_all.json"
    legacy_path.write_text(
        '{"version": 1, "lat": 0, "lng": 0, "source": "all", '
        '"fetched_at": "2026-12-08T00:00:00+00:00", "hours": [{"time": "x"}]}',
        encoding="utf-8",
    )
    assert SNAPSHOT_VERSION == 2
    assert Snapshot.from_json({"version": 1, "hours": [{"time": "x"}]}) is None
    assert store.load(0.0, 0.0, "all", provider="stormglass") is None
