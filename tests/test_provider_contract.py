"""Provider contract tests.

Every adapter is run through the same canonical assertions. Adding a provider
means adding a case to ``ADAPTERS`` with its endpoint fixtures and handler; the
suite checks unit/timestamp conventions, capabilities and shared error mapping.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from surf_pal.client import StormglassClient
from surf_pal.providers.base import (
    AstronomyQuery,
    Capability,
    ForecastQuery,
    Provider,
    ProviderRequestError,
    RawPointQuery,
    TideQuery,
    UnsupportedCapability,
)
from surf_pal.providers.openmeteo import OpenMeteoClient, OpenMeteoProvider
from surf_pal.providers.registry import PROVIDER_FACTORIES, create_provider
from surf_pal.providers.stormglass import StormglassProvider

FIXTURES = Path(__file__).parent / "fixtures" / "providers"
Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]


def _fixture(provider: str, name: str) -> Any:
    return json.loads((FIXTURES / provider / f"{name}.json").read_text(encoding="utf-8"))


@dataclass(frozen=True)
class AdapterCase:
    name: str
    capabilities: frozenset[Capability]
    build_provider: Callable[[Handler], Provider]
    handler: Handler
    expected_models: tuple[str, ...]
    expected_primary_model: str
    #: Sea state every adapter's fixture must express in canonical units.
    expected_wave_height_m: float = 1.6
    expected_swell_period_s: float = 12.0
    expected_wind_speed_ms: float = 4.0
    expected_requests_used: int = 1
    expected_tide_extremes: tuple[tuple[str, float], ...] = (("high", 1.2), ("low", 0.2))
    expected_sea_level: tuple[float, ...] = (0.4, 0.7, 0.5)
    expected_moon_closest: str | None = "Full moon"
    expected_elevation_dataset: str = "GEBCO"
    expected_elevation_distance_km: float | None = 0.4
    has_tide_station: bool = True
    has_model_values: bool = True


def _stormglass_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    routes = {
        "/weather/point": "forecast",
        "/tide/extremes/point": "tide_extremes",
        "/tide/sea-level/point": "tide_sea_level",
        "/astronomy/point": "astronomy",
        "/elevation/point": "elevation",
        "/tide/stations/area": "stations",
    }
    for suffix, fixture in routes.items():
        if path.endswith(suffix):
            return httpx.Response(200, json=_fixture("stormglass", fixture))
    return httpx.Response(404, json={"errors": {"key": f"unexpected path {path}"}})


async def _stormglass_handler_async(request: httpx.Request) -> httpx.Response:
    return _stormglass_handler(request)


def _stormglass_provider(handler: Handler) -> Provider:
    return StormglassProvider(
        StormglassClient(api_key="test-key", transport=httpx.MockTransport(handler))
    )


def _openmeteo_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    params = request.url.params
    if path.endswith("/marine"):
        fixture = (
            "sea_level" if params.get("hourly", "") == "sea_level_height_msl" else "marine_forecast"
        )
        return httpx.Response(200, json=_fixture("openmeteo", fixture))
    if path.endswith("/forecast"):
        fixture = "astronomy" if "daily" in params else "weather_forecast"
        return httpx.Response(200, json=_fixture("openmeteo", fixture))
    if path.endswith("/elevation"):
        return httpx.Response(200, json=_fixture("openmeteo", "elevation"))
    return httpx.Response(404, json={"error": True, "reason": f"unexpected path {path}"})


async def _openmeteo_handler_async(request: httpx.Request) -> httpx.Response:
    return _openmeteo_handler(request)


def _openmeteo_provider(handler: Handler) -> Provider:
    return OpenMeteoProvider(
        OpenMeteoClient(
            transport=httpx.MockTransport(handler),
            cache_ttl=0,
            backoff_seconds=0,
            cooldown_seconds=0,
        )
    )


STORMGLASS_CAPABILITIES = frozenset(
    {
        Capability.FORECAST,
        Capability.TIDE_EXTREMES,
        Capability.SEA_LEVEL,
        Capability.ASTRONOMY,
        Capability.ELEVATION,
        Capability.TIDE_STATIONS,
        Capability.RAW_POINT,
        Capability.MULTI_MODEL,
    }
)

OPENMETEO_CAPABILITIES = frozenset(
    {
        Capability.FORECAST,
        Capability.TIDE_EXTREMES,
        Capability.SEA_LEVEL,
        Capability.ASTRONOMY,
        Capability.ELEVATION,
    }
)

ADAPTERS = [
    AdapterCase(
        name="stormglass",
        capabilities=STORMGLASS_CAPABILITIES,
        build_provider=_stormglass_provider,
        handler=_stormglass_handler_async,
        expected_models=("ecmwf", "noaa", "sg"),
        expected_primary_model="sg",
    ),
    AdapterCase(
        name="openmeteo",
        capabilities=OPENMETEO_CAPABILITIES,
        build_provider=_openmeteo_provider,
        handler=_openmeteo_handler_async,
        expected_models=("best_match",),
        expected_primary_model="best_match",
        expected_requests_used=2,
        expected_tide_extremes=(("high", 0.7), ("low", 0.1)),
        expected_sea_level=(0.2, 0.7, 0.4, 0.1, 0.5),
        expected_moon_closest=None,
        expected_elevation_dataset="Copernicus DEM GLO-90",
        expected_elevation_distance_km=None,
        has_tide_station=False,
        has_model_values=False,
    ),
]

IDS = [case.name for case in ADAPTERS]


def _provider(case: AdapterCase, handler: Handler | None = None) -> Provider:
    return case.build_provider(handler or case.handler)


async def _exercise(case: AdapterCase, capability: Capability, call: Any) -> Any:
    provider = _provider(case)
    if capability in case.capabilities:
        return await call(provider)
    with pytest.raises(UnsupportedCapability):
        await call(provider)
    return None


def test_every_registered_provider_has_a_contract_case() -> None:
    assert {case.name for case in ADAPTERS} == set(PROVIDER_FACTORIES)
    assert create_provider().name == "stormglass"


@pytest.mark.parametrize("case", ADAPTERS, ids=IDS)
async def test_forecast_maps_to_canonical_units_and_timestamps(case: AdapterCase) -> None:
    provider = _provider(case)
    assert Capability.FORECAST in provider.capabilities
    bundle = await provider.fetch_forecast(
        ForecastQuery(
            lat=-22.97,
            lng=-43.03,
            start=datetime(2026, 12, 8, 0, tzinfo=UTC),
            end=datetime(2026, 12, 8, 6, tzinfo=UTC),
            model="all",
        )
    )

    assert bundle.requests_used == case.expected_requests_used
    assert len(bundle.hours) == 2
    assert [hour.time for hour in bundle.hours] == [
        datetime(2026, 12, 8, 0, tzinfo=UTC),
        datetime(2026, 12, 8, 1, tzinfo=UTC),
    ]
    first = bundle.hours[0]
    assert first.wave_height_m == pytest.approx(case.expected_wave_height_m)
    assert first.wave_period_s == pytest.approx(9.0)
    assert first.swell_height_m == pytest.approx(1.4)
    assert first.swell_period_s == pytest.approx(case.expected_swell_period_s)
    assert first.wind_speed_ms == pytest.approx(case.expected_wind_speed_ms)
    assert first.wind_gust_ms == pytest.approx(6.0)
    assert first.wind_direction_deg == pytest.approx(350.0)
    assert first.water_temperature_c == pytest.approx(22.0)
    assert first.air_temperature_c == pytest.approx(26.0)
    assert first.cloud_cover_pct == pytest.approx(40.0)
    assert first.secondary_swell is not None
    assert first.secondary_swell.height_m == pytest.approx(0.3)
    assert tuple(bundle.models) == case.expected_models
    assert bundle.primary_model == case.expected_primary_model
    if case.has_model_values:
        assert first.model_values["wave_height"]["sg"] == pytest.approx(1.6)
    else:
        assert first.model_values == {}


@pytest.mark.parametrize("case", ADAPTERS, ids=IDS)
async def test_tide_extremes_contract(case: AdapterCase) -> None:
    result = await _exercise(
        case,
        Capability.TIDE_EXTREMES,
        lambda provider: provider.fetch_tide_extremes(
            TideQuery(
                lat=-22.97,
                lng=-43.03,
                start=datetime(2026, 12, 8, 0, tzinfo=UTC),
                end=datetime(2026, 12, 9, 0, tzinfo=UTC),
            )
        ),
    )
    if result is None:
        return
    assert result.basis
    assert [(item.type, item.height_m) for item in result.extremes] == [
        (kind, pytest.approx(height)) for kind, height in case.expected_tide_extremes
    ]
    assert all(item.time.tzinfo is not None for item in result.extremes)
    if case.has_tide_station:
        assert result.station is not None
        assert result.station.name == "test-harbour"
        assert result.station.distance_km == pytest.approx(61.0)
    else:
        assert result.station is None


@pytest.mark.parametrize("case", ADAPTERS, ids=IDS)
async def test_sea_level_contract(case: AdapterCase) -> None:
    result = await _exercise(
        case,
        Capability.SEA_LEVEL,
        lambda provider: provider.fetch_sea_level(
            TideQuery(
                lat=-22.97,
                lng=-43.03,
                start=datetime(2026, 12, 8, 0, tzinfo=UTC),
                end=datetime(2026, 12, 8, 3, tzinfo=UTC),
            )
        ),
    )
    if result is None:
        return
    assert result.basis
    assert tuple(point.height_m for point in result.points) == pytest.approx(
        case.expected_sea_level
    )
    assert all(point.time.tzinfo is not None for point in result.points)


@pytest.mark.parametrize("case", ADAPTERS, ids=IDS)
async def test_astronomy_contract(case: AdapterCase) -> None:
    result = await _exercise(
        case,
        Capability.ASTRONOMY,
        lambda provider: provider.fetch_astronomy(
            AstronomyQuery(
                lat=-22.97,
                lng=-43.03,
                start=datetime(2026, 12, 8, 0, tzinfo=UTC),
                end=datetime(2026, 12, 11, 0, tzinfo=UTC),
            )
        ),
    )
    if result is None:
        return
    assert len(result) == 1
    day = result[0]
    assert day.sunrise == datetime(2026, 12, 8, 8, tzinfo=UTC)
    assert day.sunset == datetime(2026, 12, 8, 21, 30, tzinfo=UTC)
    assert day.moon_phase_closest == case.expected_moon_closest


@pytest.mark.parametrize("case", ADAPTERS, ids=IDS)
async def test_elevation_contract(case: AdapterCase) -> None:
    result = await _exercise(
        case,
        Capability.ELEVATION,
        lambda provider: provider.fetch_elevation(-22.97, -43.03),
    )
    if result is None:
        return
    assert result.meters == pytest.approx(-12.3)
    assert result.dataset == case.expected_elevation_dataset
    if case.expected_elevation_distance_km is None:
        assert result.distance_km is None
    else:
        assert result.distance_km == pytest.approx(case.expected_elevation_distance_km)


@pytest.mark.parametrize("case", ADAPTERS, ids=IDS)
async def test_tide_stations_contract(case: AdapterCase) -> None:
    result = await _exercise(
        case,
        Capability.TIDE_STATIONS,
        lambda provider: provider.list_tide_stations("1,1:0,0"),
    )
    if result is None:
        return
    assert {station.name for station in result} == {"near", "far"}
    assert all(station.lat is not None and station.lng is not None for station in result)


@pytest.mark.parametrize("case", ADAPTERS, ids=IDS)
async def test_raw_point_contract(case: AdapterCase) -> None:
    result = await _exercise(
        case,
        Capability.RAW_POINT,
        lambda provider: provider.fetch_raw_point(
            RawPointQuery(
                lat=-22.97,
                lng=-43.03,
                endpoint="weather",
                params=["waveHeight"],
                start=datetime(2026, 12, 8, 0, tzinfo=UTC),
                end=datetime(2026, 12, 8, 2, tzinfo=UTC),
                model="all",
            )
        ),
    )
    if result is not None:
        assert result.hours
        assert all("time" in row for row in result.hours)

    elevation = await _exercise(
        case,
        Capability.RAW_POINT,
        lambda provider: provider.fetch_raw_point(
            RawPointQuery(
                lat=-22.97,
                lng=-43.03,
                endpoint="elevation",
                params=[],
                start=datetime(2026, 12, 8, 0, tzinfo=UTC),
                end=datetime(2026, 12, 8, 1, tzinfo=UTC),
                model="all",
            )
        ),
    )
    if elevation is not None:
        assert elevation.elevation_m == pytest.approx(-12.3)


@pytest.mark.parametrize("case", ADAPTERS, ids=IDS)
async def test_check_returns_a_result(case: AdapterCase) -> None:
    result = await _provider(case).check()
    assert result.ok is True
    assert result.message


@pytest.mark.parametrize("case", ADAPTERS, ids=IDS)
async def test_http_errors_become_shared_provider_errors(case: AdapterCase) -> None:
    async def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream down")

    provider = _provider(case, failing)
    with pytest.raises(ProviderRequestError):
        await provider.fetch_forecast(
            ForecastQuery(
                lat=-22.97,
                lng=-43.03,
                start=datetime(2026, 12, 8, 0, tzinfo=UTC),
                end=datetime(2026, 12, 8, 6, tzinfo=UTC),
            )
        )
