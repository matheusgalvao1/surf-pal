"""Open-Meteo adapter specifics: request construction, merge and tide derivation."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx2 as httpx
import pytest

from surf_pal.providers.base import ForecastQuery, ProviderRequestError, TideQuery
from surf_pal.providers.openmeteo import OpenMeteoClient, OpenMeteoProvider

FIXTURES = Path(__file__).parent / "fixtures" / "providers" / "openmeteo"


def _fixture(name: str) -> dict[str, object]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _handler(requests: list[httpx.Request], *, forbidden: bool = False):  # type: ignore[no-untyped-def]
    async def handler(request: httpx.Request) -> httpx.Response:
        if forbidden:
            raise AssertionError("no HTTP request expected")
        requests.append(request)
        path = request.url.path
        params = request.url.params
        if path.endswith("/marine"):
            fixture = (
                "sea_level"
                if params.get("hourly", "") == "sea_level_height_msl"
                else "marine_forecast"
            )
            return httpx.Response(200, json=_fixture(fixture))
        if path.endswith("/forecast"):
            fixture = "astronomy" if "daily" in params else "weather_forecast"
            return httpx.Response(200, json=_fixture(fixture))
        if path.endswith("/elevation"):
            return httpx.Response(200, json=_fixture("elevation"))
        return httpx.Response(404, json={"error": True, "reason": "unexpected path"})

    return handler


def _provider(requests: list[httpx.Request], *, forbidden: bool = False) -> OpenMeteoProvider:
    client = OpenMeteoClient(
        transport=httpx.MockTransport(_handler(requests, forbidden=forbidden)),
        cache_ttl=0,
    )
    return OpenMeteoProvider(client)


async def test_forecast_fetches_marine_and_weather_and_merges_them() -> None:
    requests: list[httpx.Request] = []
    provider = _provider(requests)
    bundle = await provider.fetch_forecast(
        ForecastQuery(
            lat=-22.97,
            lng=-43.03,
            start=datetime(2026, 12, 8, 0, tzinfo=UTC),
            end=datetime(2026, 12, 9, 0, tzinfo=UTC),
            model="all",
        )
    )

    assert len(requests) == 2
    marine, weather = requests
    assert marine.url.host == "marine-api.open-meteo.com"
    assert marine.url.path.endswith("/marine")
    assert marine.url.params["timeformat"] == "unixtime"
    assert marine.url.params["timezone"] == "UTC"
    assert marine.url.params["start_date"] == "2026-12-08"
    assert marine.url.params["end_date"] == "2026-12-09"
    assert "wave_height" in marine.url.params["hourly"]
    assert "swell_wave_period" in marine.url.params["hourly"]
    assert "models" not in marine.url.params
    assert "sea_level_height_msl" in marine.url.params["hourly"]

    assert weather.url.host == "api.open-meteo.com"
    assert weather.url.path.endswith("/forecast")
    assert weather.url.params["wind_speed_unit"] == "ms"
    assert "wind_speed_10m" in weather.url.params["hourly"]
    assert "temperature_2m" in weather.url.params["hourly"]

    assert bundle.requests_used == 2
    assert bundle.models == ["best_match"]
    assert bundle.primary_model == "best_match"
    assert len(bundle.hours) == 2
    first = bundle.hours[0]
    assert first.time == datetime(2026, 12, 8, 0, tzinfo=UTC)
    assert first.wave_height_m == 1.6
    assert first.wave_period_s == 9.0
    assert first.swell_height_m == 1.4
    assert first.swell_period_s == 12.0
    assert first.wind_speed_ms == 4.0
    assert first.wind_gust_ms == 6.0
    assert first.air_temperature_c == 26.0
    assert first.water_temperature_c == 22.0
    assert first.cloud_cover_pct == 40.0
    assert first.precipitation_mm == 0.0
    assert first.sea_level_m == 0.4
    assert first.secondary_swell is not None
    assert first.secondary_swell.height_m == 0.3
    assert first.model_values == {}


async def test_explicit_model_is_sent_only_to_the_marine_endpoint() -> None:
    requests: list[httpx.Request] = []
    provider = _provider(requests)
    bundle = await provider.fetch_forecast(
        ForecastQuery(
            lat=-22.97,
            lng=-43.03,
            start=datetime(2026, 12, 8, 0, tzinfo=UTC),
            end=datetime(2026, 12, 8, 2, tzinfo=UTC),
            model="ecmwf_wam",
        )
    )

    marine, weather = requests
    assert marine.url.params["models"] == "ecmwf_wam"
    assert "models" not in weather.url.params
    assert bundle.models == ["ecmwf_wam"]
    assert bundle.primary_model == "ecmwf_wam"


async def test_comma_separated_models_are_rejected_before_any_request() -> None:
    requests: list[httpx.Request] = []
    provider = _provider(requests, forbidden=True)
    with pytest.raises(ProviderRequestError, match="one wave model"):
        await provider.fetch_forecast(
            ForecastQuery(
                lat=-22.97,
                lng=-43.03,
                start=datetime(2026, 12, 8, 0, tzinfo=UTC),
                end=datetime(2026, 12, 8, 2, tzinfo=UTC),
                model="ecmwf_wam,mfwam",
            )
        )
    assert requests == []


async def test_tide_extremes_are_derived_from_the_sea_level_series() -> None:
    requests: list[httpx.Request] = []
    provider = _provider(requests)
    result = await provider.fetch_tide_extremes(
        TideQuery(
            lat=-22.97,
            lng=-43.03,
            start=datetime(2026, 12, 8, 0, tzinfo=UTC),
            end=datetime(2026, 12, 8, 5, tzinfo=UTC),
        )
    )

    assert result.basis == "derived"
    assert result.station is None
    assert [(item.type, item.height_m) for item in result.extremes] == [
        ("high", 0.7),
        ("low", 0.1),
    ]
    assert len(requests) == 1


async def test_non_msl_datum_is_rejected_for_sea_level() -> None:
    requests: list[httpx.Request] = []
    provider = _provider(requests, forbidden=True)
    with pytest.raises(ProviderRequestError, match="MSL"):
        await provider.fetch_sea_level(
            TideQuery(
                lat=-22.97,
                lng=-43.03,
                start=datetime(2026, 12, 8, 0, tzinfo=UTC),
                end=datetime(2026, 12, 8, 3, tzinfo=UTC),
                datum="LAT",
            )
        )
