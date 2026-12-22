"""Open-Meteo adapter: marine + weather forecasts mapped to the canonical model."""

from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx2 as httpx

from ..cache import BUDGET_FILE_NAME, DailyCallBudget
from ..config import get_daily_call_budget
from ..store import cache_dir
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
        try:
            return datetime.fromtimestamp(float(value), UTC)
        except (OverflowError, OSError, ValueError):
            return None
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


def _hourly_validator(
    required: tuple[str, ...], require_numeric: tuple[str, ...] = ()
) -> Callable[[dict[str, Any]], bool]:
    def validate(payload: dict[str, Any]) -> bool:
        hourly = payload.get("hourly")
        if not isinstance(hourly, dict):
            return False
        times = hourly.get("time")
        if not isinstance(times, list) or not times:
            return False
        if not all(_parse_timestamp(value) is not None for value in times):
            return False
        for field in required:
            values = hourly.get(field)
            if not isinstance(values, list) or len(values) != len(times):
                return False
        for field in require_numeric:
            values = hourly.get(field)
            if not isinstance(values, list) or not any(_num(v) is not None for v in values):
                return False
        return True

    return validate


_validate_marine_forecast = _hourly_validator(("wave_height",), ("wave_height",))
_validate_weather_forecast = _hourly_validator(
    ("wind_speed_10m", "temperature_2m"), ("wind_speed_10m", "temperature_2m")
)
_validate_check = _hourly_validator(("temperature_2m",), ("temperature_2m",))
_validate_sea_level = _hourly_validator(("sea_level_height_msl",), ("sea_level_height_msl",))


def _quota_units(variable_count: int, start_date: date, end_date: date) -> int:
    """Conservative Open-Meteo call units for one outbound request.

    Open-Meteo counts requests with more than 10 variables or more than two
    weeks fractionally; charge whole units so a local budget cannot undercount.
    """
    span_days = max(1, (end_date - start_date).days + 1)
    variable_units = max(1, math.ceil(variable_count / 10))
    day_units = max(1, math.ceil(span_days / 14))
    return variable_units * day_units


def _validate_astronomy(payload: dict[str, Any]) -> bool:
    daily = payload.get("daily")
    if not isinstance(daily, dict):
        return False
    times = daily.get("time")
    sunrises = daily.get("sunrise")
    sunsets = daily.get("sunset")
    if not all(isinstance(values, list) and values for values in (times, sunrises, sunsets)):
        return False
    if len(times) != len(sunrises) or len(times) != len(sunsets):
        return False
    return all(_parse_timestamp(value) is not None for value in (*times, *sunrises, *sunsets))


def _validate_elevation(payload: dict[str, Any]) -> bool:
    raw = payload.get("elevation")
    if isinstance(raw, list):
        return bool(raw) and _num(raw[0]) is not None
    return _num(raw) is not None


class OpenMeteoClient:
    """Small async HTTP client for the two keyless Open-Meteo endpoints."""

    def __init__(
        self,
        *,
        weather_base_url: str | None = None,
        marine_base_url: str | None = None,
        cache_ttl: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_attempts: int = 3,
        backoff_seconds: float = 0.5,
        max_backoff_seconds: float = 8.0,
        cooldown_seconds: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
        daily_budget: int | None = None,
        budget_path: Path | None = None,
        budget_today: Callable[[], date] | None = None,
        max_cache_entries: int = 128,
    ) -> None:
        self.weather_base_url = (weather_base_url or DEFAULT_WEATHER_BASE_URL).rstrip("/")
        self.marine_base_url = (marine_base_url or DEFAULT_MARINE_BASE_URL).rstrip("/")
        self.cache_ttl = _cache_ttl_from_env() if cache_ttl is None else cache_ttl
        self.max_attempts = max(1, max_attempts)
        self.backoff_seconds = max(0.0, backoff_seconds)
        self.max_backoff_seconds = max(0.0, max_backoff_seconds)
        self.cooldown_seconds = max(0.0, cooldown_seconds)
        self.max_cache_entries = max(1, max_cache_entries)
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or time.monotonic
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._cooldown_until = 0.0
        self._cooldown_kind: str | None = None
        self._cooldown_generation = 0
        self._probe_in_flight = False
        self.network_requests = 0
        limit = get_daily_call_budget() if daily_budget is None else max(0, int(daily_budget))
        self.daily_call_budget = limit
        self._budget: DailyCallBudget | None = None
        if limit > 0:
            self._budget = DailyCallBudget(
                limit,
                budget_path or (cache_dir() / BUDGET_FILE_NAME),
                today=budget_today,
            )

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=httpx.Timeout(25.0, connect=10.0),
                follow_redirects=False,
                transport=self._transport,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _now(self) -> float:
        return self._clock()

    async def get(
        self,
        base_url: str,
        path: str,
        params: dict[str, Any],
        *,
        use_cache: bool = True,
        validate: Callable[[dict[str, Any]], bool] | None = None,
        quota_units: int = 1,
    ) -> dict[str, Any]:
        query = _clean_params(params)
        cache_key = f"{base_url}{path}?" + json.dumps(query, sort_keys=True, default=str)
        if use_cache and self.cache_ttl > 0:
            hit = self._cache.get(cache_key)
            if hit is not None:
                if hit[0] > time.monotonic():
                    return copy.deepcopy(hit[1])
                self._cache.pop(cache_key, None)

        data = await self._request(f"{base_url}{path}", query, validate, quota_units)
        if use_cache and self.cache_ttl > 0:
            if cache_key not in self._cache and len(self._cache) >= self.max_cache_entries:
                self._cache.pop(next(iter(self._cache)), None)
            self._cache[cache_key] = (time.monotonic() + self.cache_ttl, copy.deepcopy(data))
        return data

    async def _wait(self, delay: float) -> None:
        if delay > 0:
            await self._sleep(delay)

    def _backoff_delay(self, attempt: int) -> float:
        return min(self.max_backoff_seconds, self.backoff_seconds * (2**attempt))

    def _raise_cooldown(self, kind: str, remaining: float) -> None:
        seconds = max(1, int(remaining + 0.999))
        if kind == "quota":
            raise ProviderQuotaError(
                f"Open-Meteo is cooling down after recent rate limits; retry in {seconds}s."
            )
        raise ProviderRequestError(
            f"Open-Meteo is cooling down after recent errors; retry in {seconds}s."
        )

    def _finish_probe(self, is_probe: bool) -> None:
        if is_probe:
            self._probe_in_flight = False

    def _clear_cooldown(self) -> None:
        self._cooldown_until = 0.0
        self._cooldown_kind = None
        self._probe_in_flight = False

    def _enter_attempt(self, *, own_generation: int | None = None) -> tuple[int, bool]:
        now = self._now()
        if self._cooldown_until > now:
            if (
                own_generation is not None
                and self._cooldown_generation == own_generation
                and self._cooldown_kind == "quota"
                and not self._probe_in_flight
            ):
                self._probe_in_flight = True
                return self._cooldown_generation, True
            self._raise_cooldown(self._cooldown_kind or "transient", self._cooldown_until - now)
        if self._cooldown_until > 0:
            if self._probe_in_flight:
                self._raise_cooldown(self._cooldown_kind or "transient", 1.0)
            self._probe_in_flight = True
            return self._cooldown_generation, True
        return self._cooldown_generation, False

    def _on_success(self, generation: int, is_probe: bool) -> None:
        if is_probe:
            self._probe_in_flight = False
        if self._cooldown_generation == generation and (
            is_probe or self._cooldown_until <= self._now()
        ):
            self._clear_cooldown()

    def _record_cooldown(self, kind: str, until: float) -> int | None:
        now = self._now()
        existing_active = self._cooldown_until > now
        if existing_active:
            existing_kind = self._cooldown_kind or "transient"
            if existing_kind == "quota" and kind == "transient":
                return None
            if existing_kind == kind:
                if until <= self._cooldown_until:
                    return None
                self._cooldown_until = until
                self._cooldown_generation += 1
                return self._cooldown_generation
            self._cooldown_kind = "quota"
            self._cooldown_until = max(self._cooldown_until, until)
            self._cooldown_generation += 1
            return self._cooldown_generation
        self._cooldown_kind = kind
        self._cooldown_until = until
        self._cooldown_generation += 1
        return self._cooldown_generation

    @staticmethod
    def _retry_after_seconds(response: httpx.Response) -> float | None:
        raw = response.headers.get("retry-after")
        if not raw or not raw.strip():
            return None
        try:
            return max(0.0, float(raw.strip()))
        except ValueError:
            pass
        try:
            moment = parsedate_to_datetime(raw.strip())
        except (TypeError, ValueError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return max(0.0, (moment - datetime.now(UTC)).total_seconds())

    @staticmethod
    def _detail(data: Any) -> str:
        payload = data if isinstance(data, dict) else {}
        for key in ("reason", "error", "raw"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return "no details"

    async def _request(
        self,
        url: str,
        params: dict[str, Any],
        validate: Callable[[dict[str, Any]], bool] | None = None,
        quota_units: int = 1,
    ) -> dict[str, Any]:
        own_generation: int | None = None
        last_error: ProviderError | None = None
        for attempt in range(self.max_attempts):
            attempt_generation, is_probe = self._enter_attempt(own_generation=own_generation)
            own_generation = None
            if self._budget is not None:
                try:
                    self._budget.reserve(quota_units)
                except ProviderQuotaError:
                    self._finish_probe(is_probe)
                    raise
            try:
                response = await self._client().get(url, params=params)
            except httpx.TransportError as exc:
                self._finish_probe(is_probe)
                last_error = ProviderRequestError(
                    f"Could not reach Open-Meteo ({type(exc).__name__}: {exc})."
                )
                if attempt + 1 < self.max_attempts:
                    await self._wait(self._backoff_delay(attempt))
                    continue
                self._record_cooldown("transient", self._now() + self.cooldown_seconds)
                raise last_error from exc
            except BaseException:
                self._finish_probe(is_probe)
                raise

            self.network_requests += 1
            try:
                data = response.json()
                json_ok = True
            except ValueError:
                data = {"raw": response.text[:500]}
                json_ok = False
            status = response.status_code
            if status == 200:
                if json_ok and isinstance(data, dict) and (validate is None or validate(data)):
                    self._on_success(attempt_generation, is_probe)
                    return data
                self._finish_probe(is_probe)
                last_error = ProviderRequestError("Open-Meteo returned an invalid response body.")
                if attempt + 1 < self.max_attempts:
                    await self._wait(self._backoff_delay(attempt))
                    continue
                self._record_cooldown("transient", self._now() + self.cooldown_seconds)
                raise last_error

            if status == 429:
                self._finish_probe(is_probe)
                detail = self._detail(data)
                retry_after = self._retry_after_seconds(response)
                suffix = f" Retry after {retry_after:g}s." if retry_after is not None else ""
                error = ProviderQuotaError(
                    f"Open-Meteo rate limit exceeded (HTTP 429: {detail}).{suffix}"
                )
                if attempt + 1 < self.max_attempts:
                    delay = retry_after if retry_after is not None else self._backoff_delay(attempt)
                    if delay <= self.max_backoff_seconds:
                        generation = self._record_cooldown("quota", self._now() + delay)
                        if generation is not None:
                            own_generation = generation
                            await self._wait(delay)
                            continue
                if retry_after is not None:
                    deadline = self._now() + max(retry_after, self.cooldown_seconds)
                else:
                    deadline = self._now() + self.cooldown_seconds
                self._record_cooldown("quota", deadline)
                raise error

            if status >= 500:
                self._finish_probe(is_probe)
                last_error = self._error_for(status, data)
                if attempt + 1 < self.max_attempts:
                    await self._wait(self._backoff_delay(attempt))
                    continue
                self._record_cooldown("transient", self._now() + self.cooldown_seconds)
                raise last_error

            self._finish_probe(is_probe)
            raise self._error_for(status, data)

        raise last_error or ProviderRequestError("Open-Meteo request failed.")

    @staticmethod
    def _error_for(status: int, data: Any) -> ProviderError:
        detail = OpenMeteoClient._detail(data)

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

        marine = await self.client.get(
            self.client.marine_base_url,
            "/marine",
            marine_params,
            validate=_validate_marine_forecast,
            quota_units=_quota_units(
                len(MARINE_HOURLY),
                query.start.astimezone(UTC).date(),
                query.end.astimezone(UTC).date(),
            ),
        )
        weather = await self.client.get(
            self.client.weather_base_url,
            "/forecast",
            weather_params,
            validate=_validate_weather_forecast,
            quota_units=_quota_units(
                len(WEATHER_HOURLY),
                query.start.astimezone(UTC).date(),
                query.end.astimezone(UTC).date(),
            ),
        )

        marine_rows = _hourly_rows(marine)
        weather_rows = _hourly_rows(weather)
        hours: list[ForecastHour] = []
        common_times = sorted(set(marine_rows) & set(weather_rows))
        if not common_times:
            raise ProviderRequestError("Open-Meteo returned no overlapping forecast hours.")
        for moment in common_times:
            sea = marine_rows[moment]
            air = weather_rows[moment]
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
        if not any(
            hour.wave_height_m is not None or hour.swell_height_m is not None for hour in hours
        ):
            raise ProviderRequestError("Open-Meteo returned no usable wave data.")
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
        payload = await self.client.get(
            self.client.marine_base_url,
            "/marine",
            params,
            validate=_validate_sea_level,
            quota_units=_quota_units(
                1,
                query.start.astimezone(UTC).date(),
                query.end.astimezone(UTC).date(),
            ),
        )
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
            validate=_validate_astronomy,
            quota_units=_quota_units(2, location_start, location_end),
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
            validate=_validate_elevation,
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
            validate=_validate_check,
        )
        return CheckResult(
            ok=True,
            message="Open-Meteo is reachable; no API key required.",
            cost=None,
        )
