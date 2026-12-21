"""Open-Meteo adapter: marine + weather forecasts mapped to the canonical model."""

from __future__ import annotations

import copy
import json
import os
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx2 as httpx

from ..timeutil import parse_when, timezone_for_coords
from .base import (
    AstronomyDay,
    AstronomyQuery,
    Capability,
    CheckResult,
    Elevation,
    ForecastBundle,
    ForecastHour,
    ForecastQuery,
    ProviderAuthError,
    ProviderError,
    ProviderQuotaError,
    ProviderRequestError,
    RawPointData,
    RawPointQuery,
    SeaLevelPoint,
    SeaLevelSeries,
    Station,
    SwellComponent,
    TideExtreme,
    TideExtremes,
    TideQuery,
    UnsupportedCapability,
)

DEFAULT_WEATHER_BASE_URL = "https://api.open-meteo.com/v1"
DEFAULT_MARINE_BASE_URL = "https://marine-api.open-meteo.com/v1"
DEFAULT_CACHE_TTL = 900.0
USER_AGENT = "surf-pal/0.1 (+mcp)"

MARINE_HOURLY = [
    "wave_height",
    "wave_direction",
    "wave_period",
    "swell_wave_height",
    "swell_wave_direction",
    "swell_wave_period",
    "swell_wave_peak_period",
    "secondary_swell_wave_height",
    "secondary_swell_wave_direction",
    "secondary_swell_wave_period",
    "sea_surface_temperature",
    "sea_level_height_msl",
]

WEATHER_HOURLY = [
    "wind_speed_10m",
    "wind_direction_10m",
    "wind_gusts_10m",
    "temperature_2m",
    "cloud_cover",
    "precipitation",
]

_ALL_SOURCES = {"all", "any", "*", ""}


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _cache_ttl_from_env() -> float:
    raw = os.environ.get("SURF_PAL_CACHE_TTL", "").strip()
    if not raw:
        return DEFAULT_CACHE_TTL
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_CACHE_TTL


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), UTC)
    if isinstance(value, str):
        try:
            return parse_when(value)
        except ValueError:
            return None
    return None


def _zone(name: Any, fallback: ZoneInfo) -> ZoneInfo:
    if isinstance(name, str) and name.strip():
        try:
            return ZoneInfo(name.strip())
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return fallback


def _requested_output_dates(start: datetime, end: datetime, output_tz: ZoneInfo) -> list[date]:
    """Local calendar dates in output_tz touched by the [start, end) window."""
    first = start.astimezone(output_tz).date()
    end_local = end.astimezone(output_tz)
    last = (end_local - timedelta(microseconds=1)).date() if end > start else first
    dates: list[date] = []
    current = first
    while current <= last:
        dates.append(current)
        current += timedelta(days=1)
    return dates


def _location_date_range(
    requested: list[date], output_tz: ZoneInfo, location_tz: ZoneInfo
) -> tuple[date, date]:
    """Location-timezone dates needed to cover the requested output dates."""
    first, last = requested[0], requested[-1]
    start_utc = datetime(first.year, first.month, first.day, tzinfo=output_tz).astimezone(UTC)
    next_day = last + timedelta(days=1)
    end_utc = datetime(next_day.year, next_day.month, next_day.day, tzinfo=output_tz).astimezone(
        UTC
    )
    return (
        start_utc.astimezone(location_tz).date(),
        (end_utc - timedelta(seconds=1)).astimezone(location_tz).date(),
    )


def _clean_params(params: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in params.items()
        if value is not None and not isinstance(value, bool)
    }


class OpenMeteoClient:
    """Small async HTTP client for the two keyless Open-Meteo endpoints."""

    def __init__(
        self,
        *,
        weather_base_url: str | None = None,
        marine_base_url: str | None = None,
        cache_ttl: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.weather_base_url = (weather_base_url or DEFAULT_WEATHER_BASE_URL).rstrip("/")
        self.marine_base_url = (marine_base_url or DEFAULT_MARINE_BASE_URL).rstrip("/")
        self.cache_ttl = _cache_ttl_from_env() if cache_ttl is None else cache_ttl
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self.network_requests = 0

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=httpx.Timeout(25.0, connect=10.0),
                follow_redirects=True,
                transport=self._transport,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def get(
        self,
        base_url: str,
        path: str,
        params: dict[str, Any],
        *,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        query = _clean_params(params)
        cache_key = f"{base_url}{path}?" + json.dumps(query, sort_keys=True, default=str)
        if use_cache and self.cache_ttl > 0:
            hit = self._cache.get(cache_key)
            if hit and hit[0] > time.monotonic():
                return copy.deepcopy(hit[1])

        data = await self._request(f"{base_url}{path}", query)
        if use_cache and self.cache_ttl > 0:
            self._cache[cache_key] = (time.monotonic() + self.cache_ttl, copy.deepcopy(data))
        return data

    async def _request(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(2):
            try:
                response = await self._client().get(url, params=params)
            except httpx.TransportError as exc:
                if attempt == 0:
                    continue
                raise ProviderRequestError(
                    f"Could not reach Open-Meteo ({type(exc).__name__}: {exc})."
                ) from exc

            self.network_requests += 1
            data = self._decode(response)
            if response.status_code == 200:
                if isinstance(data, dict):
                    return data
                raise ProviderRequestError("Open-Meteo returned an unexpected response body.")
            if response.status_code >= 500 and attempt == 0:
                continue
            raise self._error_for(response.status_code, data)

        raise ProviderRequestError("Open-Meteo request failed.")

    @staticmethod
    def _decode(response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            return {"raw": response.text[:500]}

    @staticmethod
    def _error_for(status: int, data: Any) -> ProviderError:
        payload = data if isinstance(data, dict) else {}
        detail = ""
        reason = payload.get("reason")
        if isinstance(reason, str):
            detail = reason
        elif isinstance(payload.get("error"), str):
            detail = str(payload["error"])
        elif isinstance(payload.get("raw"), str):
            detail = payload["raw"]
        detail = detail or "no details"

        if status in (401, 403):
            return ProviderAuthError(
                f"Open-Meteo rejected the request (HTTP {status}: {detail}). "
                "Check the server configuration."
            )
        if status == 429:
            return ProviderQuotaError(
                f"Open-Meteo rate limit exceeded (HTTP 429: {detail}). "
                "Wait a moment or reduce request frequency."
            )
        if status in (400, 422):
            return ProviderRequestError(f"Open-Meteo could not process the request: {detail}")
        return ProviderRequestError(f"Open-Meteo returned HTTP {status}: {detail}")


def _selected_model(chosen: str | None) -> str | None:
    value = (chosen or "all").strip()
    if value.lower() in _ALL_SOURCES:
        return None
    if "," in value:
        raise ProviderRequestError(
            "Open-Meteo accepts one wave model at a time (or 'all' for best_match)."
        )
    return value


def _date_bounds(start: datetime, end: datetime) -> tuple[str, str]:
    start_date = start.astimezone(UTC).date().isoformat()
    end_date = end.astimezone(UTC).date().isoformat()
    return start_date, end_date


def _hourly_rows(payload: dict[str, Any]) -> dict[datetime, dict[str, float | None]]:
    hourly = payload.get("hourly")
    if not isinstance(hourly, dict):
        return {}
    times = hourly.get("time")
    if not isinstance(times, list):
        return {}
    columns = {
        str(key): value
        for key, value in hourly.items()
        if key != "time" and isinstance(value, list)
    }
    rows: dict[datetime, dict[str, float | None]] = {}
    for index, raw_time in enumerate(times):
        moment = _parse_timestamp(raw_time)
        if moment is None:
            continue
        rows[moment] = {
            key: _num(values[index]) if index < len(values) else None
            for key, values in columns.items()
        }
    return rows


def _sea_level_datum(datum: str) -> None:
    if datum.strip().upper() != "MSL":
        raise ProviderRequestError(
            f"Open-Meteo sea level is referenced to MSL; datum '{datum}' is not supported."
        )


class OpenMeteoProvider:
    """Keyless Open-Meteo marine + weather adapter."""

    name = "openmeteo"
    display_name = "Open-Meteo"
    max_forecast_hours = 168
    capabilities = frozenset(
        {
            Capability.FORECAST,
            Capability.TIDE_EXTREMES,
            Capability.SEA_LEVEL,
            Capability.ASTRONOMY,
            Capability.ELEVATION,
        }
    )

    def __init__(self, client: OpenMeteoClient | None = None) -> None:
        self.client = client or OpenMeteoClient()

    @property
    def quota_exhausted(self) -> bool:
        return False

    def quota_info(self) -> dict[str, Any] | None:
        return None

    async def aclose(self) -> None:
        await self.client.aclose()

    def _common_params(
        self, lat: float, lng: float, start: datetime, end: datetime
    ) -> dict[str, Any]:
        start_date, end_date = _date_bounds(start, end)
        return {
            "latitude": lat,
            "longitude": lng,
            "start_date": start_date,
            "end_date": end_date,
            "timezone": "UTC",
            "timeformat": "unixtime",
        }

    async def fetch_forecast(self, query: ForecastQuery) -> ForecastBundle:
        selected = _selected_model(query.model)
        marine_params = self._common_params(query.lat, query.lng, query.start, query.end)
        marine_params.update(
            {
                "hourly": ",".join(MARINE_HOURLY),
                "cell_selection": "sea",
            }
        )
        if selected is not None:
            marine_params["models"] = selected
        weather_params = self._common_params(query.lat, query.lng, query.start, query.end)
        weather_params.update(
            {
                "hourly": ",".join(WEATHER_HOURLY),
                "wind_speed_unit": "ms",
            }
        )

        marine = await self.client.get(self.client.marine_base_url, "/marine", marine_params)
        weather = await self.client.get(self.client.weather_base_url, "/forecast", weather_params)

        marine_rows = _hourly_rows(marine)
        weather_rows = _hourly_rows(weather)
        hours: list[ForecastHour] = []
        for moment in sorted(set(marine_rows) | set(weather_rows)):
            sea = marine_rows.get(moment, {})
            air = weather_rows.get(moment, {})
            secondary = SwellComponent(
                height_m=sea.get("secondary_swell_wave_height"),
                period_s=sea.get("secondary_swell_wave_period"),
                direction_deg=sea.get("secondary_swell_wave_direction"),
            )
            if (
                secondary.height_m is None
                and secondary.period_s is None
                and secondary.direction_deg is None
            ):
                secondary = None
            swell_period = sea.get("swell_wave_period")
            if swell_period is None:
                swell_period = sea.get("swell_wave_peak_period")
            hours.append(
                ForecastHour(
                    time=moment,
                    wave_height_m=sea.get("wave_height"),
                    wave_period_s=sea.get("wave_period"),
                    wave_direction_deg=sea.get("wave_direction"),
                    swell_height_m=sea.get("swell_wave_height"),
                    swell_period_s=swell_period,
                    swell_direction_deg=sea.get("swell_wave_direction"),
                    secondary_swell=secondary,
                    wind_speed_ms=air.get("wind_speed_10m"),
                    wind_gust_ms=air.get("wind_gusts_10m"),
                    wind_direction_deg=air.get("wind_direction_10m"),
                    water_temperature_c=sea.get("sea_surface_temperature"),
                    air_temperature_c=air.get("temperature_2m"),
                    cloud_cover_pct=air.get("cloud_cover"),
                    precipitation_mm=air.get("precipitation"),
                    sea_level_m=sea.get("sea_level_height_msl"),
                )
            )
        label = selected or "best_match"
        return ForecastBundle(
            hours=hours,
            models=[label],
            primary_model=label,
            requests_used=2,
            meta={},
        )

    async def _sea_level_points(self, query: TideQuery) -> list[SeaLevelPoint]:
        _sea_level_datum(query.datum)
        params = self._common_params(query.lat, query.lng, query.start, query.end)
        params.update(
            {
                "hourly": "sea_level_height_msl",
                "cell_selection": "sea",
            }
        )
        payload = await self.client.get(self.client.marine_base_url, "/marine", params)
        rows = _hourly_rows(payload)
        points = []
        for moment in sorted(rows):
            height = rows[moment].get("sea_level_height_msl")
            if height is not None:
                points.append(SeaLevelPoint(time=moment, height_m=height))
        return points

    async def fetch_tide_extremes(self, query: TideQuery) -> TideExtremes:
        points = await self._sea_level_points(query)
        extremes: list[TideExtreme] = []
        for index in range(1, len(points) - 1):
            previous, current, following = points[index - 1], points[index], points[index + 1]
            if current.height_m is None:
                continue
            if (
                previous.height_m is not None
                and following.height_m is not None
                and current.height_m > previous.height_m
                and current.height_m >= following.height_m
            ):
                extremes.append(
                    TideExtreme(time=current.time, type="high", height_m=current.height_m)
                )
            elif (
                previous.height_m is not None
                and following.height_m is not None
                and current.height_m < previous.height_m
                and current.height_m <= following.height_m
            ):
                extremes.append(
                    TideExtreme(time=current.time, type="low", height_m=current.height_m)
                )
        return TideExtremes(extremes=extremes, station=None, basis="derived")

    async def fetch_sea_level(self, query: TideQuery) -> SeaLevelSeries:
        points = await self._sea_level_points(query)
        return SeaLevelSeries(points=points, station=None, basis="api")

    async def fetch_astronomy(self, query: AstronomyQuery) -> list[AstronomyDay]:
        output_tz = _zone(query.timezone, ZoneInfo("UTC"))
        requested_dates = _requested_output_dates(query.start, query.end, output_tz)
        if not requested_dates:
            return []
        location_tz = timezone_for_coords(query.lat, query.lng) or output_tz
        location_start, location_end = _location_date_range(requested_dates, output_tz, location_tz)
        payload = await self.client.get(
            self.client.weather_base_url,
            "/forecast",
            {
                "latitude": query.lat,
                "longitude": query.lng,
                "daily": "sunrise,sunset",
                "start_date": location_start.isoformat(),
                "end_date": location_end.isoformat(),
                "timezone": "auto",
                "timeformat": "unixtime",
            },
        )
        location_tz = _zone(payload.get("timezone"), location_tz)
        daily = payload.get("daily")
        if not isinstance(daily, dict):
            return []
        times = daily.get("time") if isinstance(daily.get("time"), list) else []
        sunrises = daily.get("sunrise") if isinstance(daily.get("sunrise"), list) else []
        sunsets = daily.get("sunset") if isinstance(daily.get("sunset"), list) else []
        wanted = set(requested_dates)
        sunrises_by_day: dict[date, tuple[datetime, int]] = {}
        sunsets_by_day: dict[date, tuple[datetime, int]] = {}
        row_daylight: dict[int, float] = {}
        for index in range(len(times)):
            # Assign each event by its own calendar date in the caller's output
            # timezone; sunrise and sunset can land on different output dates.
            sunrise = _parse_timestamp(sunrises[index]) if index < len(sunrises) else None
            sunset = _parse_timestamp(sunsets[index]) if index < len(sunsets) else None
            if sunrise is not None and sunset is not None and sunset > sunrise:
                row_daylight[index] = round((sunset - sunrise).total_seconds() / 3600.0, 1)
            if sunrise is not None:
                day = sunrise.astimezone(output_tz).date()
                if day in wanted and day not in sunrises_by_day:
                    sunrises_by_day[day] = (sunrise, index)
            if sunset is not None:
                day = sunset.astimezone(output_tz).date()
                if day in wanted and day not in sunsets_by_day:
                    sunsets_by_day[day] = (sunset, index)
        days: list[AstronomyDay] = []
        for local_day in requested_dates:
            sunrise_entry = sunrises_by_day.get(local_day)
            sunset_entry = sunsets_by_day.get(local_day)
            if sunrise_entry is None and sunset_entry is None:
                continue
            sunrise = sunrise_entry[0] if sunrise_entry is not None else None
            sunset = sunset_entry[0] if sunset_entry is not None else None
            daylight = None
            if (
                sunrise_entry is not None
                and sunset_entry is not None
                and sunrise_entry[1] == sunset_entry[1]
            ):
                daylight = row_daylight.get(sunrise_entry[1])
            day_time = datetime(
                local_day.year,
                local_day.month,
                local_day.day,
                12,
                tzinfo=output_tz,
            ).astimezone(UTC)
            days.append(
                AstronomyDay(
                    time=day_time,
                    sunrise=sunrise,
                    sunset=sunset,
                    daylight_hours=daylight,
                    daylight_known=True,
                )
            )
        return days

    async def fetch_elevation(self, lat: float, lng: float) -> Elevation:
        payload = await self.client.get(
            self.client.weather_base_url,
            "/elevation",
            {"latitude": lat, "longitude": lng},
        )
        raw = payload.get("elevation")
        if isinstance(raw, list):
            first = raw[0] if raw else None
            value = _num(first)
        else:
            value = _num(raw)
        return Elevation(meters=value, dataset="Copernicus DEM GLO-90", distance_km=None)

    async def list_tide_stations(self, box: str) -> list[Station]:
        raise UnsupportedCapability(self.name, "tide stations")

    async def fetch_raw_point(self, query: RawPointQuery) -> RawPointData:
        raise UnsupportedCapability(self.name, "raw point data")

    async def check(self) -> CheckResult:
        await self.client.get(
            self.client.weather_base_url,
            "/forecast",
            {
                "latitude": 0,
                "longitude": 0,
                "hourly": "temperature_2m",
                "forecast_days": 1,
                "timezone": "UTC",
            },
            use_cache=False,
        )
        return CheckResult(
            ok=True,
            message="Open-Meteo is reachable; no API key required.",
            cost=None,
        )
