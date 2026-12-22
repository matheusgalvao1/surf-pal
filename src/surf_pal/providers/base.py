"""Canonical forecast model and provider protocol.

Units are SI throughout (metres, metres per second, Celsius) and timestamps are
UTC. Directions are compass degrees the wind or swell comes *from*.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from ..timeutil import parse_when


class ProviderError(Exception):
    """Base class for upstream failures surfaced to the agent."""


class ProviderAuthError(ProviderError):
    """Missing or rejected API key."""


class ProviderQuotaError(ProviderError):
    """Request quota exhausted."""

    def __init__(self, message: str, meta: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.meta = meta or {}


class ProviderRequestError(ProviderError):
    """The API could not process the request (bad parameters, upstream failure)."""


class UnsupportedCapability(ProviderError):
    """The active provider does not offer a requested data family."""

    def __init__(self, provider: str, capability: str) -> None:
        super().__init__(f"{provider} does not support {capability}.")
        self.provider = provider
        self.capability = capability


class Capability(StrEnum):
    FORECAST = "forecast"
    TIDE_EXTREMES = "tide_extremes"
    SEA_LEVEL = "sea_level"
    ASTRONOMY = "astronomy"
    ELEVATION = "elevation"
    TIDE_STATIONS = "tide_stations"
    RAW_POINT = "raw_point"
    MULTI_MODEL = "multi_model"


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        try:
            return parse_when(value)
        except ValueError:
            return None
    if isinstance(value, str):
        try:
            return parse_when(value)
        except ValueError:
            return None
    return None


def _iso_time(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


@dataclass(frozen=True)
class SwellComponent:
    height_m: float | None = None
    period_s: float | None = None
    direction_deg: float | None = None

    def to_json(self) -> dict[str, float | None]:
        return {
            "height_m": self.height_m,
            "period_s": self.period_s,
            "direction_deg": self.direction_deg,
        }

    @classmethod
    def from_json(cls, raw: Any) -> SwellComponent | None:
        if not isinstance(raw, dict):
            return None
        return cls(
            height_m=_number(raw.get("height_m")),
            period_s=_number(raw.get("period_s")),
            direction_deg=_number(raw.get("direction_deg")),
        )


@dataclass(frozen=True)
class ForecastHour:
    """One timestep of marine and weather conditions in canonical SI units."""

    time: datetime
    wave_height_m: float | None = None
    wave_period_s: float | None = None
    wave_direction_deg: float | None = None
    swell_height_m: float | None = None
    swell_period_s: float | None = None
    swell_direction_deg: float | None = None
    secondary_swell: SwellComponent | None = None
    wind_speed_ms: float | None = None
    wind_gust_ms: float | None = None
    wind_direction_deg: float | None = None
    water_temperature_c: float | None = None
    air_temperature_c: float | None = None
    cloud_cover_pct: float | None = None
    precipitation_mm: float | None = None
    sea_level_m: float | None = None
    #: Canonical field name -> {model name: value}, when the provider reports models.
    model_values: dict[str, dict[str, float]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "time": self.time.astimezone(UTC).isoformat(),
            "wave_height_m": self.wave_height_m,
            "wave_period_s": self.wave_period_s,
            "wave_direction_deg": self.wave_direction_deg,
            "swell_height_m": self.swell_height_m,
            "swell_period_s": self.swell_period_s,
            "swell_direction_deg": self.swell_direction_deg,
            "secondary_swell": self.secondary_swell.to_json() if self.secondary_swell else None,
            "wind_speed_ms": self.wind_speed_ms,
            "wind_gust_ms": self.wind_gust_ms,
            "wind_direction_deg": self.wind_direction_deg,
            "water_temperature_c": self.water_temperature_c,
            "air_temperature_c": self.air_temperature_c,
            "cloud_cover_pct": self.cloud_cover_pct,
            "precipitation_mm": self.precipitation_mm,
            "sea_level_m": self.sea_level_m,
            "model_values": {
                key: {str(model): float(value) for model, value in values.items()}
                for key, values in self.model_values.items()
            },
        }

    @classmethod
    def from_json(cls, raw: Any) -> ForecastHour | None:
        if not isinstance(raw, dict):
            return None
        moment = _parse_time(raw.get("time"))
        if moment is None:
            return None
        model_values: dict[str, dict[str, float]] = {}
        raw_models = raw.get("model_values")
        if isinstance(raw_models, dict):
            for key, values in raw_models.items():
                if not isinstance(values, dict):
                    continue
                numbers = {
                    str(model): number
                    for model, value in values.items()
                    if (number := _number(value)) is not None
                }
                if numbers:
                    model_values[str(key)] = numbers
        return cls(
            time=moment,
            wave_height_m=_number(raw.get("wave_height_m")),
            wave_period_s=_number(raw.get("wave_period_s")),
            wave_direction_deg=_number(raw.get("wave_direction_deg")),
            swell_height_m=_number(raw.get("swell_height_m")),
            swell_period_s=_number(raw.get("swell_period_s")),
            swell_direction_deg=_number(raw.get("swell_direction_deg")),
            secondary_swell=SwellComponent.from_json(raw.get("secondary_swell")),
            wind_speed_ms=_number(raw.get("wind_speed_ms")),
            wind_gust_ms=_number(raw.get("wind_gust_ms")),
            wind_direction_deg=_number(raw.get("wind_direction_deg")),
            water_temperature_c=_number(raw.get("water_temperature_c")),
            air_temperature_c=_number(raw.get("air_temperature_c")),
            cloud_cover_pct=_number(raw.get("cloud_cover_pct")),
            precipitation_mm=_number(raw.get("precipitation_mm")),
            sea_level_m=_number(raw.get("sea_level_m")),
            model_values=model_values,
        )


@dataclass(frozen=True)
class ForecastQuery:
    lat: float
    lng: float
    start: datetime
    end: datetime
    #: Provider-defined model selection (e.g. Stormglass 'all', 'sg' or a comma list).
    model: str | None = None


@dataclass(frozen=True)
class ForecastBundle:
    hours: list[ForecastHour] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    primary_model: str | None = None
    requests_used: int = 1
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TideQuery:
    lat: float
    lng: float
    start: datetime
    end: datetime
    datum: str = "MSL"


@dataclass(frozen=True)
class TideExtreme:
    time: datetime
    type: str | None = None
    height_m: float | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "time": _iso_time(self.time),
            "type": self.type,
            "height_m": self.height_m,
        }

    @classmethod
    def from_json(cls, raw: Any) -> TideExtreme | None:
        if not isinstance(raw, dict):
            return None
        moment = _parse_time(raw.get("time"))
        if moment is None:
            return None
        return cls(
            time=moment,
            type=raw.get("type") if isinstance(raw.get("type"), str) else None,
            height_m=_number(raw.get("height_m")),
        )


@dataclass(frozen=True)
class Station:
    name: str | None = None
    distance_km: float | None = None
    lat: float | None = None
    lng: float | None = None
    source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        values = {
            "name": self.name,
            "distance_km": self.distance_km,
            "lat": self.lat,
            "lng": self.lng,
            "source": self.source,
        }
        return {key: value for key, value in values.items() if value is not None}

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "distance_km": self.distance_km,
            "lat": self.lat,
            "lng": self.lng,
            "source": self.source,
        }

    @classmethod
    def from_json(cls, raw: Any) -> Station | None:
        if not isinstance(raw, dict):
            return None
        return cls(
            name=raw.get("name") if isinstance(raw.get("name"), str) else None,
            distance_km=_number(raw.get("distance_km")),
            lat=_number(raw.get("lat")),
            lng=_number(raw.get("lng")),
            source=raw.get("source") if isinstance(raw.get("source"), str) else None,
        )


@dataclass(frozen=True)
class TideExtremes:
    extremes: list[TideExtreme] = field(default_factory=list)
    station: Station | None = None
    basis: str = "api"

    def to_json(self) -> dict[str, Any]:
        return {
            "extremes": [item.to_json() for item in self.extremes],
            "station": self.station.to_json() if self.station is not None else None,
            "basis": self.basis,
        }

    @classmethod
    def from_json(cls, raw: Any) -> TideExtremes | None:
        if not isinstance(raw, dict):
            return None
        extremes_raw = raw.get("extremes")
        if not isinstance(extremes_raw, list):
            return None
        extremes = [item for entry in extremes_raw if (item := TideExtreme.from_json(entry))]
        station = Station.from_json(raw.get("station"))
        basis = raw.get("basis")
        return cls(
            extremes=extremes,
            station=station,
            basis=basis if isinstance(basis, str) and basis else "api",
        )


@dataclass(frozen=True)
class SeaLevelPoint:
    time: datetime
    height_m: float | None = None

    def to_json(self) -> dict[str, Any]:
        return {"time": _iso_time(self.time), "height_m": self.height_m}

    @classmethod
    def from_json(cls, raw: Any) -> SeaLevelPoint | None:
        if not isinstance(raw, dict):
            return None
        moment = _parse_time(raw.get("time"))
        if moment is None:
            return None
        return cls(time=moment, height_m=_number(raw.get("height_m")))


@dataclass(frozen=True)
class SeaLevelSeries:
    points: list[SeaLevelPoint] = field(default_factory=list)
    station: Station | None = None
    basis: str = "api"

    def to_json(self) -> dict[str, Any]:
        return {
            "points": [point.to_json() for point in self.points],
            "station": self.station.to_json() if self.station is not None else None,
            "basis": self.basis,
        }

    @classmethod
    def from_json(cls, raw: Any) -> SeaLevelSeries | None:
        if not isinstance(raw, dict):
            return None
        points_raw = raw.get("points")
        if not isinstance(points_raw, list):
            return None
        points = [point for entry in points_raw if (point := SeaLevelPoint.from_json(entry))]
        station = Station.from_json(raw.get("station"))
        basis = raw.get("basis")
        return cls(
            points=points,
            station=station,
            basis=basis if isinstance(basis, str) and basis else "api",
        )


@dataclass(frozen=True)
class AstronomyQuery:
    lat: float
    lng: float
    start: datetime
    end: datetime
    #: IANA timezone used for row date/day labels (defaults to UTC).
    timezone: str = "UTC"


@dataclass(frozen=True)
class AstronomyDay:
    time: datetime
    sunrise: datetime | None = None
    sunset: datetime | None = None
    civil_dawn: datetime | None = None
    civil_dusk: datetime | None = None
    nautical_dawn: datetime | None = None
    nautical_dusk: datetime | None = None
    astronomical_dawn: datetime | None = None
    astronomical_dusk: datetime | None = None
    moonrise: datetime | None = None
    moonset: datetime | None = None
    moon_illumination: float | None = None
    moon_phase_current: str | None = None
    moon_phase_closest: str | None = None
    #: Daylight hours from the original provider solar pair, when known.
    daylight_hours: float | None = None
    #: True when the provider explicitly resolved the solar pair (None then means
    #: the displayed sunrise/sunset are not a pair, not "compute from timestamps").
    daylight_known: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "time": _iso_time(self.time),
            "sunrise": _iso_time(self.sunrise),
            "sunset": _iso_time(self.sunset),
            "civil_dawn": _iso_time(self.civil_dawn),
            "civil_dusk": _iso_time(self.civil_dusk),
            "nautical_dawn": _iso_time(self.nautical_dawn),
            "nautical_dusk": _iso_time(self.nautical_dusk),
            "astronomical_dawn": _iso_time(self.astronomical_dawn),
            "astronomical_dusk": _iso_time(self.astronomical_dusk),
            "moonrise": _iso_time(self.moonrise),
            "moonset": _iso_time(self.moonset),
            "moon_illumination": self.moon_illumination,
            "moon_phase_current": self.moon_phase_current,
            "moon_phase_closest": self.moon_phase_closest,
            "daylight_hours": self.daylight_hours,
            "daylight_known": self.daylight_known,
        }

    @classmethod
    def from_json(cls, raw: Any) -> AstronomyDay | None:
        if not isinstance(raw, dict):
            return None
        moment = _parse_time(raw.get("time"))
        if moment is None:
            return None
        return cls(
            time=moment,
            sunrise=_parse_time(raw.get("sunrise")),
            sunset=_parse_time(raw.get("sunset")),
            civil_dawn=_parse_time(raw.get("civil_dawn")),
            civil_dusk=_parse_time(raw.get("civil_dusk")),
            nautical_dawn=_parse_time(raw.get("nautical_dawn")),
            nautical_dusk=_parse_time(raw.get("nautical_dusk")),
            astronomical_dawn=_parse_time(raw.get("astronomical_dawn")),
            astronomical_dusk=_parse_time(raw.get("astronomical_dusk")),
            moonrise=_parse_time(raw.get("moonrise")),
            moonset=_parse_time(raw.get("moonset")),
            moon_illumination=_number(raw.get("moon_illumination")),
            moon_phase_current=raw.get("moon_phase_current")
            if isinstance(raw.get("moon_phase_current"), str)
            else None,
            moon_phase_closest=raw.get("moon_phase_closest")
            if isinstance(raw.get("moon_phase_closest"), str)
            else None,
            daylight_hours=_number(raw.get("daylight_hours")),
            daylight_known=raw.get("daylight_known") is True,
        )


@dataclass(frozen=True)
class Elevation:
    meters: float | None = None
    dataset: str | None = None
    distance_km: float | None = None


@dataclass(frozen=True)
class RawPointQuery:
    lat: float
    lng: float
    endpoint: str
    params: list[str]
    start: datetime
    end: datetime
    model: str | None = None


@dataclass(frozen=True)
class RawPointData:
    hours: list[dict[str, Any]] = field(default_factory=list)
    elevation_m: float | None = None
    elevation_dataset: str | None = None
    elevation_distance_km: float | None = None


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    message: str
    cost: Any = None


class Provider(Protocol):
    """Upstream forecast service adapter."""

    name: str
    display_name: str
    capabilities: frozenset[Capability]
    max_forecast_hours: int

    @property
    def quota_exhausted(self) -> bool: ...

    def quota_info(self) -> dict[str, Any] | None: ...

    async def aclose(self) -> None: ...

    async def fetch_forecast(self, query: ForecastQuery) -> ForecastBundle: ...

    async def fetch_tide_extremes(self, query: TideQuery) -> TideExtremes: ...

    async def fetch_sea_level(self, query: TideQuery) -> SeaLevelSeries: ...

    async def fetch_astronomy(self, query: AstronomyQuery) -> list[AstronomyDay]: ...

    async def fetch_elevation(self, lat: float, lng: float) -> Elevation: ...

    async def list_tide_stations(self, box: str) -> list[Station]: ...

    async def fetch_raw_point(self, query: RawPointQuery) -> RawPointData: ...

    async def check(self) -> CheckResult: ...
