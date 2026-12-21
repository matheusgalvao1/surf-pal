"""Stormglass adapter: translate Stormglass payloads into the canonical model."""

from __future__ import annotations

from typing import Any

from ..client import StormglassClient
from ..timeutil import api_timestamp, parse_when
from .base import (
    AstronomyDay,
    AstronomyQuery,
    Capability,
    CheckResult,
    Elevation,
    ForecastBundle,
    ForecastHour,
    ForecastQuery,
    RawPointData,
    RawPointQuery,
    SeaLevelPoint,
    SeaLevelSeries,
    Station,
    SwellComponent,
    TideExtreme,
    TideExtremes,
    TideQuery,
)

#: Parameters fetched for a surf report. One request covers all of them, so asking
#: for more costs nothing extra.
SURF_PARAMS = [
    "swellHeight",
    "swellPeriod",
    "swellDirection",
    "secondarySwellHeight",
    "secondarySwellPeriod",
    "secondarySwellDirection",
    "waveHeight",
    "wavePeriod",
    "waveDirection",
    "windSpeed",
    "windDirection",
    "gust",
    "waterTemperature",
    "airTemperature",
    "cloudCover",
    "precipitation",
    "seaLevel",
]

_ALL_SOURCES = {"all", "any", "*", ""}

#: Raw Stormglass parameter -> canonical ForecastHour field name.
_HOUR_FIELDS = {
    "waveHeight": "wave_height",
    "wavePeriod": "wave_period",
    "waveDirection": "wave_direction",
    "swellHeight": "swell_height",
    "swellPeriod": "swell_period",
    "swellDirection": "swell_direction",
    "secondarySwellHeight": "secondary_swell_height",
    "secondarySwellPeriod": "secondary_swell_period",
    "secondarySwellDirection": "secondary_swell_direction",
    "windSpeed": "wind_speed",
    "windDirection": "wind_direction",
    "gust": "wind_gust",
    "waterTemperature": "water_temperature",
    "airTemperature": "air_temperature",
    "cloudCover": "cloud_cover",
    "precipitation": "precipitation",
    "seaLevel": "sea_level",
}


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _as_int(value: float | None) -> int | float | None:
    if value is None:
        return None
    return int(value) if float(value).is_integer() else value


def _api_source(chosen: str) -> str | None:
    """Value for the ``source`` query parameter, or None to request every model."""
    return None if chosen.strip().lower() in _ALL_SOURCES else chosen.strip()


def _preferred_source(chosen: str) -> str | None:
    """Which model's value is shown as *the* forecast."""
    api_source = _api_source(chosen)
    if api_source is None:
        return "sg"
    return api_source.split(",")[0].strip() or None


def _pick(raw: dict[str, Any], field: str, preferred: str | None) -> float | None:
    """Read a Stormglass parameter that may be a scalar or a ``{source: value}`` map."""
    value = raw.get(field)
    scalar = _num(value)
    if scalar is not None:
        return scalar
    if isinstance(value, dict):
        wanted = _num(value.get(preferred)) if preferred else None
        if wanted is not None:
            return wanted
        samples = [_num(item) for item in value.values()]
        numbers = [item for item in samples if item is not None]
        if numbers:
            return sum(numbers) / len(numbers)
    return None


def _model_values(raw: dict[str, Any]) -> dict[str, dict[str, float]]:
    values: dict[str, dict[str, float]] = {}
    for raw_field, canonical in _HOUR_FIELDS.items():
        entry = raw.get(raw_field)
        if not isinstance(entry, dict):
            continue
        numbers = {
            str(model): number
            for model, value in entry.items()
            if (number := _num(value)) is not None
        }
        if numbers:
            values[canonical] = numbers
    return values


def _map_hour(raw: dict[str, Any], preferred: str | None) -> ForecastHour | None:
    moment = parse_when(raw.get("time"))
    if moment is None:
        return None
    secondary = SwellComponent(
        height_m=_pick(raw, "secondarySwellHeight", preferred),
        period_s=_pick(raw, "secondarySwellPeriod", preferred),
        direction_deg=_pick(raw, "secondarySwellDirection", preferred),
    )
    if (
        secondary.height_m is None
        and secondary.period_s is None
        and secondary.direction_deg is None
    ):
        secondary = None
    return ForecastHour(
        time=moment,
        wave_height_m=_pick(raw, "waveHeight", preferred),
        wave_period_s=_pick(raw, "wavePeriod", preferred),
        wave_direction_deg=_pick(raw, "waveDirection", preferred),
        swell_height_m=_pick(raw, "swellHeight", preferred),
        swell_period_s=_pick(raw, "swellPeriod", preferred),
        swell_direction_deg=_pick(raw, "swellDirection", preferred),
        secondary_swell=secondary,
        wind_speed_ms=_pick(raw, "windSpeed", preferred),
        wind_gust_ms=_pick(raw, "gust", preferred),
        wind_direction_deg=_pick(raw, "windDirection", preferred),
        water_temperature_c=_pick(raw, "waterTemperature", preferred),
        air_temperature_c=_pick(raw, "airTemperature", preferred),
        cloud_cover_pct=_pick(raw, "cloudCover", preferred),
        precipitation_mm=_pick(raw, "precipitation", preferred),
        sea_level_m=_pick(raw, "seaLevel", preferred),
        model_values=_model_values(raw),
    )


def _source_names(raw_hours: list[dict[str, Any]]) -> list[str]:
    names: set[str] = set()
    for raw in raw_hours[:24]:
        for field in ("waveHeight", "swellHeight", "windSpeed", "waterTemperature"):
            value = raw.get(field)
            if isinstance(value, dict):
                names.update(str(key) for key in value)
    return sorted(names)


def _station_from_meta(data: dict[str, Any]) -> Station | None:
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    station = meta.get("station") if isinstance(meta.get("station"), dict) else None
    if not station:
        return None
    return Station(
        name=station.get("name"),
        distance_km=station.get("distance"),
        lat=station.get("lat"),
        lng=station.get("lng"),
        source=station.get("source"),
    )


def _level_from_entry(entry: dict[str, Any]) -> float | None:
    direct = _num(entry.get("sg"))
    if direct is not None:
        return direct
    numbers = [_num(value) for key, value in entry.items() if key != "time"]
    values = [value for value in numbers if value is not None]
    return sum(values) / len(values) if values else None


def _parse_optional_time(value: Any) -> Any:
    return parse_when(value) if isinstance(value, str) else None


class StormglassProvider:
    """Adapter around :class:`surf_pal.client.StormglassClient`."""

    name = "stormglass"
    display_name = "Stormglass"
    max_forecast_hours = 360
    capabilities = frozenset(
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

    def __init__(self, client: StormglassClient | None = None) -> None:
        self.client = client or StormglassClient()

    @property
    def quota_exhausted(self) -> bool:
        return self.client.quota_exhausted

    def quota_info(self) -> dict[str, Any] | None:
        meta = self.client.quota
        if not isinstance(meta, dict):
            return None
        daily = _num(meta.get("dailyQuota"))
        used = _num(meta.get("requestCount"))
        info: dict[str, Any] = {"daily": _as_int(daily), "used": _as_int(used)}
        if daily is not None and used is not None:
            info["remaining"] = max(0, int(daily - used))
        return info

    async def aclose(self) -> None:
        await self.client.aclose()

    async def fetch_forecast(self, query: ForecastQuery) -> ForecastBundle:
        chosen = query.model or "all"
        payload = await self.client.get(
            "/weather/point",
            {
                "lat": query.lat,
                "lng": query.lng,
                "params": SURF_PARAMS,
                "start": api_timestamp(query.start),
                "end": api_timestamp(query.end),
                "source": _api_source(chosen),
            },
        )
        raw_hours = payload.get("hours") or []
        preferred = _preferred_source(chosen)
        models = _source_names(raw_hours)
        hours = [
            mapped
            for raw in raw_hours
            if isinstance(raw, dict) and (mapped := _map_hour(raw, preferred)) is not None
        ]
        return ForecastBundle(
            hours=hours,
            models=models,
            primary_model=preferred if preferred in models else "model_mean",
            requests_used=1,
            meta=payload.get("meta") if isinstance(payload.get("meta"), dict) else {},
        )

    async def fetch_tide_extremes(self, query: TideQuery) -> TideExtremes:
        data = await self.client.get(
            "/tide/extremes/point",
            {
                "lat": query.lat,
                "lng": query.lng,
                "start": api_timestamp(query.start),
                "end": api_timestamp(query.end),
                "datum": query.datum,
            },
        )
        extremes = []
        for entry in data.get("data") or []:
            if not isinstance(entry, dict):
                continue
            moment = parse_when(entry.get("time"))
            if moment is None:
                continue
            extremes.append(
                TideExtreme(
                    time=moment,
                    type=entry.get("type"),
                    height_m=_num(entry.get("height")),
                )
            )
        return TideExtremes(extremes=extremes, station=_station_from_meta(data))

    async def fetch_sea_level(self, query: TideQuery) -> SeaLevelSeries:
        data = await self.client.get(
            "/tide/extremes/sea-level/point",
            {
                "lat": query.lat,
                "lng": query.lng,
                "start": api_timestamp(query.start),
                "end": api_timestamp(query.end),
                "datum": query.datum,
            },
        )
        points = []
        for entry in data.get("data") or []:
            if not isinstance(entry, dict):
                continue
            moment = parse_when(entry.get("time"))
            level = _level_from_entry(entry)
            if moment is not None and level is not None:
                points.append(SeaLevelPoint(time=moment, height_m=level))
        return SeaLevelSeries(points=points, station=_station_from_meta(data))

    async def fetch_astronomy(self, query: AstronomyQuery) -> list[AstronomyDay]:
        data = await self.client.get(
            "/astronomy/point",
            {
                "lat": query.lat,
                "lng": query.lng,
                "start": api_timestamp(query.start),
                "end": api_timestamp(query.end),
            },
        )
        days: list[AstronomyDay] = []
        for entry in data.get("data") or []:
            if not isinstance(entry, dict):
                continue
            moment = parse_when(entry.get("time"))
            if moment is None:
                continue
            moon_phase = entry.get("moonPhase") if isinstance(entry.get("moonPhase"), dict) else {}
            current = (
                moon_phase.get("current") if isinstance(moon_phase.get("current"), dict) else {}
            )
            closest = (
                moon_phase.get("closest") if isinstance(moon_phase.get("closest"), dict) else {}
            )
            days.append(
                AstronomyDay(
                    time=moment,
                    sunrise=_parse_optional_time(entry.get("sunrise")),
                    sunset=_parse_optional_time(entry.get("sunset")),
                    civil_dawn=_parse_optional_time(entry.get("civilDawn")),
                    civil_dusk=_parse_optional_time(entry.get("civilDusk")),
                    nautical_dawn=_parse_optional_time(entry.get("nauticalDawn")),
                    nautical_dusk=_parse_optional_time(entry.get("nauticalDusk")),
                    astronomical_dawn=_parse_optional_time(entry.get("astronomicalDawn")),
                    astronomical_dusk=_parse_optional_time(entry.get("astronomicalDusk")),
                    moonrise=_parse_optional_time(entry.get("moonrise")),
                    moonset=_parse_optional_time(entry.get("moonset")),
                    moon_illumination=_num(entry.get("moonFraction")),
                    moon_phase_current=current.get("text"),
                    moon_phase_closest=closest.get("text"),
                )
            )
        return days

    async def fetch_elevation(self, lat: float, lng: float) -> Elevation:
        data = await self.client.get("/elevation/point", {"lat": lat, "lng": lng})
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        elevation_meta = meta.get("elevation") if isinstance(meta.get("elevation"), dict) else {}
        return Elevation(
            meters=_num(payload.get("elevation")),
            dataset=elevation_meta.get("source"),
            distance_km=meta.get("distance"),
        )

    async def list_tide_stations(self, box: str) -> list[Station]:
        data = await self.client.get("/tide/stations/area", {"box": box}, use_cache=True)
        stations = []
        for entry in data.get("data") or []:
            if not isinstance(entry, dict):
                continue
            try:
                lat = float(entry["lat"])
                lng = float(entry["lng"])
            except (KeyError, TypeError, ValueError):
                continue
            stations.append(
                Station(
                    name=entry.get("name"),
                    lat=lat,
                    lng=lng,
                    source=entry.get("source"),
                )
            )
        return stations

    async def fetch_raw_point(self, query: RawPointQuery) -> RawPointData:
        if query.endpoint == "elevation":
            elevation = await self.fetch_elevation(query.lat, query.lng)
            return RawPointData(
                elevation_m=elevation.meters,
                elevation_dataset=elevation.dataset,
                elevation_distance_km=elevation.distance_km,
            )
        path = {
            "weather": "/weather/point",
            "bio": "/bio/point",
            "solar": "/solar/point",
            "historical": "/historical/point",
        }.get(query.endpoint)
        if path is None:
            raise ValueError(f"Unknown point endpoint '{query.endpoint}'.")
        data = await self.client.get(
            path,
            {
                "lat": query.lat,
                "lng": query.lng,
                "params": query.params,
                "start": api_timestamp(query.start),
                "end": api_timestamp(query.end),
                "source": _api_source(query.model or "all"),
            },
        )
        return RawPointData(
            hours=[item for item in (data.get("hours") or []) if isinstance(item, dict)]
        )

    async def check(self) -> CheckResult:
        data = await self.client.get("/tide/stations/area", {"box": "1,1:0,0"}, use_cache=False)
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        return CheckResult(ok=True, message="API key works.", cost=meta.get("cost"))
