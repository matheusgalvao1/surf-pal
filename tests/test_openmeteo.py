"""Open-Meteo adapter specifics: request construction, merge and tide derivation."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx2 as httpx
import pytest

import surf_pal.server as server
from surf_pal.providers.base import AstronomyQuery, ForecastQuery, ProviderRequestError, TideQuery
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


async def test_astronomy_day_labels_follow_output_timezone_not_utc_date() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_fixture("astronomy_sao_paulo"))

    provider = OpenMeteoProvider(
        OpenMeteoClient(transport=httpx.MockTransport(handler), cache_ttl=0)
    )
    days = await provider.fetch_astronomy(
        AstronomyQuery(
            lat=-27.158,
            lng=-48.492,
            start=datetime(2026, 12, 21, 17, tzinfo=UTC),
            end=datetime(2026, 12, 24, 17, tzinfo=UTC),
            timezone="America/Sao_Paulo",
        )
    )

    assert len(requests) == 1
    params = requests[0].url.params
    assert params["timezone"] == "auto"
    assert params["timeformat"] == "unixtime"
    assert params["start_date"] == "2026-12-21"
    assert params["end_date"] == "2026-12-24"

    local = ZoneInfo("America/Sao_Paulo")
    assert [day.time.astimezone(local).date().isoformat() for day in days] == [
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-24",
    ]
    assert all(day.time.astimezone(local).hour == 12 for day in days)
    assert days[0].sunrise == datetime.fromtimestamp(1797841012, UTC)
    assert days[0].sunrise is not None
    assert days[0].sunrise.astimezone(local).strftime("%Y-%m-%dT%H:%M") == "2026-12-21T05:16"


async def test_astronomy_labels_handle_dst_transition_dates() -> None:
    payload = {
        "timezone": "Europe/Lisbon",
        "utc_offset_seconds": 0,
        "daily": {
            # Local midnights around the 2026-03-29 DST change.
            "time": [1774656000, 1774742400, 1774825200],
            "sunrise": [1774681200, 1774765800, 1774852080],
            "sunset": [1774724400, 1774809000, 1774895280],
        },
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    provider = OpenMeteoProvider(
        OpenMeteoClient(transport=httpx.MockTransport(handler), cache_ttl=0)
    )
    days = await provider.fetch_astronomy(
        AstronomyQuery(
            lat=38.72,
            lng=-9.14,
            start=datetime(2026, 3, 28, 0, tzinfo=UTC),
            end=datetime(2026, 3, 31, 0, tzinfo=UTC),
            timezone="Europe/Lisbon",
        )
    )
    local = ZoneInfo("Europe/Lisbon")
    assert [day.time.astimezone(local).date().isoformat() for day in days] == [
        "2026-03-28",
        "2026-03-29",
        "2026-03-30",
    ]
    assert all(day.time.astimezone(local).hour == 12 for day in days)


async def test_astronomy_tool_labels_rows_in_non_utc_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_fixture("astronomy_sao_paulo"))

    provider = OpenMeteoProvider(
        OpenMeteoClient(transport=httpx.MockTransport(handler), cache_ttl=0)
    )
    monkeypatch.setattr(server, "_provider", provider)

    result = await server.mcp.call_tool(
        "astronomy",
        {
            "lat": -27.158,
            "lng": -48.492,
            "start": "2026-12-21T17:00:00+00:00",
            "days": 3,
            "timezone": "America/Sao_Paulo",
        },
    )
    payload = result.structured_content
    assert payload is not None
    rows = payload["days"]
    assert len(rows) == 3
    assert [row["date"] for row in rows] == [
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
    ]
    assert [row["day"] for row in rows] == [
        "Mon 21 Dec",
        "Tue 22 Dec",
        "Wed 23 Dec",
    ]
    assert rows[0]["sunrise"] == "2026-12-21T05:16-03:00"
    assert rows[0]["sunset"] == "2026-12-21T19:08-03:00"
    assert all(row["sunrise"][:10] == row["date"] for row in rows)
    assert all(row["sunset"][:10] == row["date"] for row in rows)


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


def _astronomy_payload(tz_name: str, days: list[datetime.date]) -> dict[str, object]:
    tz = ZoneInfo(tz_name)
    times: list[int] = []
    sunrises: list[int] = []
    sunsets: list[int] = []
    for day in days:
        midnight = datetime(day.year, day.month, day.day, tzinfo=tz)
        sunrise = datetime(day.year, day.month, day.day, 5, 40, tzinfo=tz)
        sunset = datetime(day.year, day.month, day.day, 19, 10, tzinfo=tz)
        times.append(int(midnight.timestamp()))
        sunrises.append(int(sunrise.timestamp()))
        sunsets.append(int(sunset.timestamp()))
    return {
        "timezone": tz_name,
        "utc_offset_seconds": int(datetime(2026, 1, 1, tzinfo=tz).utcoffset().total_seconds()),  # type: ignore[union-attr]
        "daily": {"time": times, "sunrise": sunrises, "sunset": sunsets},
    }


async def test_astronomy_sydney_today_excludes_preceding_local_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    monkeypatch.setattr(
        "surf_pal.timeutil.now_utc",
        lambda: datetime(2026, 12, 20, 14, 0, tzinfo=UTC),
    )
    seen: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json=_astronomy_payload(
                "Australia/Sydney",
                [date(2026, 12, 20), date(2026, 12, 21), date(2026, 12, 22)],
            ),
        )

    provider = OpenMeteoProvider(
        OpenMeteoClient(transport=httpx.MockTransport(handler), cache_ttl=0)
    )
    monkeypatch.setattr(server, "_provider", provider)
    result = await server.mcp.call_tool(
        "astronomy",
        {
            "lat": -33.8688,
            "lng": 151.2093,
            "start": "today",
            "days": 1,
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert seen["start_date"] == "2026-12-21"
    assert seen["end_date"] == "2026-12-21"
    assert payload["timezone"] == "Australia/Sydney"
    rows = payload["days"]
    assert [row["date"] for row in rows] == ["2026-12-21"]
    assert rows[0]["day"] == "Mon 21 Dec"
    assert rows[0]["sunrise"].startswith("2026-12-21T05:40+11:00")
    assert rows[0]["daylight_hours"] == 13.5


async def test_astronomy_days_across_dst_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    monkeypatch.setattr(
        "surf_pal.timeutil.now_utc",
        lambda: datetime(2026, 3, 8, 6, 30, tzinfo=UTC),
    )
    seen: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json=_astronomy_payload(
                "America/New_York",
                [date(2026, 3, 8), date(2026, 3, 9), date(2026, 3, 10)],
            ),
        )

    provider = OpenMeteoProvider(
        OpenMeteoClient(transport=httpx.MockTransport(handler), cache_ttl=0)
    )
    monkeypatch.setattr(server, "_provider", provider)
    result = await server.mcp.call_tool(
        "astronomy",
        {
            "lat": 40.7128,
            "lng": -74.006,
            "start": "today",
            "days": 2,
            "timezone": "America/New_York",
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert seen["start_date"] == "2026-03-08"
    assert seen["end_date"] == "2026-03-09"
    assert [row["date"] for row in payload["days"]] == ["2026-03-08", "2026-03-09"]


async def test_astronomy_explicit_zone_differs_from_spot_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    seen: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json=_astronomy_payload(
                "Australia/Sydney",
                [date(2026, 12, 21), date(2026, 12, 22)],
            ),
        )

    provider = OpenMeteoProvider(
        OpenMeteoClient(transport=httpx.MockTransport(handler), cache_ttl=0)
    )
    monkeypatch.setattr(server, "_provider", provider)
    result = await server.mcp.call_tool(
        "astronomy",
        {
            "lat": -33.8688,
            "lng": 151.2093,
            "start": "2026-12-21T00:00:00+00:00",
            "days": 1,
            "timezone": "UTC",
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert seen["start_date"] == "2026-12-21"
    assert seen["end_date"] == "2026-12-22"
    rows = payload["days"]
    assert [row["date"] for row in rows] == ["2026-12-21"]
    assert rows[0]["sunrise"].startswith("2026-12-21T18:40+00:00")


async def test_astronomy_omitted_start_returns_exact_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    fixed_completion = datetime(2026, 12, 21, 17, 0, tzinfo=UTC)
    monkeypatch.setattr("surf_pal.timeutil.now_utc", lambda: fixed_completion)
    monkeypatch.setattr(server, "now_utc", lambda: fixed_completion)
    seen: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json=_astronomy_payload(
                "America/Sao_Paulo",
                [date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23)],
            ),
        )

    provider = OpenMeteoProvider(
        OpenMeteoClient(transport=httpx.MockTransport(handler), cache_ttl=0)
    )
    monkeypatch.setattr(server, "_provider", provider)
    result = await server.mcp.call_tool(
        "astronomy",
        {
            "lat": -27.158,
            "lng": -48.492,
            "days": 2,
            "timezone": "America/Sao_Paulo",
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert seen["start_date"] == "2026-12-21"
    assert seen["end_date"] == "2026-12-22"
    assert [row["date"] for row in payload["days"]] == [
        "2026-12-21",
        "2026-12-22",
    ]


async def test_astronomy_non_midnight_start_returns_exactly_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    seen: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json=_astronomy_payload(
                "America/Sao_Paulo",
                [date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23)],
            ),
        )

    provider = OpenMeteoProvider(
        OpenMeteoClient(transport=httpx.MockTransport(handler), cache_ttl=0)
    )
    monkeypatch.setattr(server, "_provider", provider)
    result = await server.mcp.call_tool(
        "astronomy",
        {
            "lat": -27.158,
            "lng": -48.492,
            "start": "2026-12-21T17:00:00+00:00",
            "days": 1,
            "timezone": "America/Sao_Paulo",
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert seen["start_date"] == "2026-12-21"
    assert seen["end_date"] == "2026-12-21"
    assert [row["date"] for row in payload["days"]] == ["2026-12-21"]


async def test_astronomy_events_assigned_by_own_output_date_across_zones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    seen: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json=_astronomy_payload(
                "Australia/Sydney",
                [date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23)],
            ),
        )

    provider = OpenMeteoProvider(
        OpenMeteoClient(transport=httpx.MockTransport(handler), cache_ttl=0)
    )
    monkeypatch.setattr(server, "_provider", provider)
    result = await server.mcp.call_tool(
        "astronomy",
        {
            "lat": -33.8688,
            "lng": 151.2093,
            "start": "2026-12-21T00:00",
            "days": 2,
            "timezone": "America/Los_Angeles",
        },
    )
    payload = result.structured_content
    assert payload is not None
    assert seen["start_date"] == "2026-12-21"
    assert seen["end_date"] == "2026-12-23"
    rows = payload["days"]
    assert [row["date"] for row in rows] == ["2026-12-21", "2026-12-22"]
    assert rows[0]["sunrise"] == "2026-12-21T10:40-08:00"
    assert rows[0]["sunset"] == "2026-12-21T00:10-08:00"
    assert rows[1]["sunrise"] == "2026-12-22T10:40-08:00"
    assert rows[1]["sunset"] == "2026-12-22T00:10-08:00"
    # The displayed sunrise and sunset come from different solar pairs, so the
    # formatter must not subtract them into a negative daylight duration.
    assert rows[0]["daylight_hours"] is None
    assert rows[1]["daylight_hours"] is None
