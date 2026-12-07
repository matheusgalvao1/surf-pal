"""Surf Pal MCP server.

Run over stdio (``uv run surf-pal``) and an agent gets surf forecasting tools:

* ``surf_forecast``    - the paddle-out decision: waves, swell, wind, tide, score.
* ``find_spot``        - beach name to coordinates, via saved spots or a keyless geocoder.
* ``describe_spot``    - coordinates to known facts: facing direction, offshore wind, name.
* ``tide_extremes``    - high/low tide times around a break.
* ``tide_sea_level``   - hour-by-hour sea level.
* ``astronomy``        - sunrise, sunset and dawn windows.
* ``fetch_point_data`` - anything else Stormglass exposes (currents, visibility, bio...).
* ``find_tide_stations`` / ``get_elevation`` / ``list_spots`` / ``check_api_key``.
"""

from __future__ import annotations

import functools
import os
from collections import Counter
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from . import __version__
from .client import StormglassClient, StormglassError
from .config import (
    DEFAULT_IDEAL_HEIGHT_M,
    DEFAULT_IDEAL_PERIOD_S,
    Spot,
    geocoder_disabled,
    get_default_source,
    get_default_spot,
    get_default_timezone,
    get_default_units,
    load_dotenv,
    load_spots,
    resolve_spot_key,
    save_spot_to_file,
    set_file_default,
    slugify,
    spots_path,
)
from .geo import bounding_box, haversine_km
from .osm import OsmClient, OsmError, normalize_place, shoreline_orientation
from .store import SNAPSHOT_MAX_STALE_HOURS, SNAPSHOT_TTL_HOURS, Snapshot, SnapshotStore
from .surf import dominant_direction, factors, rate, score_hour, swell_off_degrees
from .timeutil import (
    api_timestamp,
    clamp_window,
    day_name,
    local_date,
    local_iso,
    local_label,
    now_utc,
    parse_when,
    resolve_timezone,
)
from .units import (
    UnitSystem,
    compass,
    convert_height,
    convert_speed,
    convert_temperature,
    unit_system,
    wind_relation,
)
from .units import swell_alignment as alignment_of

load_dotenv()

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

MAX_FORECAST_HOURS = 360  # 15 days, the widest Stormglass horizon
DEFAULT_WINDOW_HOURS = 120  # 5 days of rows at the default 3-hour step
DEFAULT_FETCH_HORIZON = 240  # fetch wide: 10 days per credit, sliced locally later
SOURCE_GUIDE = (
    "Dataset(s) to use. 'all' (default) fetches every model in one request and "
    "reports their spread; 'sg' is the Stormglass AI blend (usually the most "
    "accurate); a comma list like 'sg,ecmwf,noaa' limits the models. All options "
    "cost the same single request."
)

# -- shared argument types -------------------------------------------------

SpotArg = Annotated[
    str | None,
    Field(
        description=(
            "Saved spot name or alias from list_spots (e.g. 'itacoatiara'). "
            "Defaults to SURF_PAL_DEFAULT_SPOT when configured."
        )
    ),
]
LatArg = Annotated[
    float | None,
    Field(ge=-90, le=90, description="Latitude in decimal degrees (-90 to 90)."),
]
LngArg = Annotated[
    float | None,
    Field(ge=-180, le=180, description="Longitude in decimal degrees (-180 to 180)."),
]
WhenArg = Annotated[
    str | None,
    Field(
        description=(
            "ISO-8601 time (2026-12-08T06:00), 'now', 'today', 'tomorrow', or an "
            "offset like '+36h'. Naive times are read in the tool's `timezone`; add "
            "a Z or offset for absolute time. Defaults to now."
        )
    ),
]
UnitArg = Annotated[
    Literal["metric", "imperial", "surf"] | None,
    Field(
        description=(
            "Output units: 'metric' (m, m/s, °C), 'imperial' (ft, mph, °F), "
            "'surf' (ft, knots, °C). Defaults to SURF_PAL_UNITS or metric."
        )
    ),
]
TimezoneArg = Annotated[
    str | None,
    Field(
        description=(
            "IANA timezone for local times, e.g. 'America/Sao_Paulo' or "
            "'Europe/Lisbon'. Defaults to SURF_PAL_TIMEZONE or UTC."
        )
    ),
]
DatumArg = Annotated[
    Literal["LAT", "MLLW", "MLW", "MSL", "MHW", "MHHW", "HAT"],
    Field(description="Reference level for tide heights. Defaults to MSL."),
]
SourceArg = Annotated[str | None, Field(description=SOURCE_GUIDE)]


# -- server ----------------------------------------------------------------

mcp = MCPServer(
    "surf-pal",
    title="Surf Pal",
    version=__version__,
    instructions=(
        "Surf Pal answers surf-forecast questions for any ocean coordinate using "
        "Stormglass (waves, swell, wind, tides, water temperature).\n\n"
        "Conventions: directions are the direction the wind or swell comes FROM, as "
        "compass degrees (0 = north). Each reply carries UTC `time` plus local "
        "`time_local`, and states which units it uses.\n\n"
        "Workflow: when the user names a beach, call find_spot to get coordinate "
        "candidates (never invent coordinates), confirm which one they mean, call "
        "describe_spot to propose its facing direction and offshore wind, then "
        "save_spot to persist it and set_default_spot for a bare surf_forecast(). "
        "list_spots shows saved breaks. When a call omits the location, "
        "SURF_PAL_DEFAULT_SPOT is used if it is set, so a bare surf_forecast() "
        "checks the user's home break. "
        "surf_forecast is the main tool and includes a 0-10 `score`, a `rating` and "
        "short `factors` explaining them; a saved spot with a facing direction also "
        "gets wind relation (offshore/cross/onshore) and swell alignment. Add "
        "tide_extremes and astronomy when tide or daylight matters. Use "
        "fetch_point_data only for parameters surf_forecast does not cover "
        "(currents, visibility, precipitation details, bio data).\n\n"
        "Quota: the free Stormglass tier allows 10 requests per day, and one request "
        "can carry 15 days x every parameter x every model. So surf_forecast fetches "
        "one wide snapshot per spot, stores it on disk, and answers every later "
        "window from that copy - re-asking within ~3 hours costs no request, and "
        "`data.requests_used` in the reply says what a call actually cost. Tide tools "
        "always cost one request each (tide is a different endpoint; the weather "
        "endpoint's seaLevel is only a residual). Check `quota.remaining` and tell "
        "the user before spending the last requests."
    ),
)

_client: StormglassClient | None = None
_osm: OsmClient | None = None


def get_client() -> StormglassClient:
    """Lazily created process-wide client (also the seam used by tests)."""
    global _client
    if _client is None:
        _client = StormglassClient()
    return _client


def get_osm() -> OsmClient:
    """Lazily created keyless OSM client (also the seam used by tests)."""
    global _osm
    if _osm is None:
        _osm = OsmClient()
    return _osm


def _tool_errors(fn: Any) -> Any:
    """Turn expected failures into readable tool errors instead of tracebacks."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except (StormglassError, OsmError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


# -- shared helpers --------------------------------------------------------


def _location(
    spot: str | None, lat: float | None, lng: float | None
) -> tuple[str, float, float, Spot | None]:
    """Resolve a saved spot name or explicit coordinates.

    With nothing supplied, falls back to ``SURF_PAL_DEFAULT_SPOT``.
    """
    from_default = False
    if spot is None and lat is None and lng is None:
        default = get_default_spot()
        if default:
            spot, from_default = default, True

    if spot:
        if lat is not None or lng is not None:
            raise ToolError("Pass either a saved `spot` name or `lat`/`lng`, not both.")
        spots = load_spots()
        found = spots.get(spot.strip().lower())
        if found is None:
            known = sorted({s.name for s in spots.values()})
            listing = ", ".join(known) if known else "none configured"
            if from_default:
                raise ToolError(
                    f"SURF_PAL_DEFAULT_SPOT is set to '{spot}', but no such spot exists. "
                    f"Known spots: {listing}. Fix the name in {spots_path()} or unset "
                    "the variable."
                )
            raise ToolError(
                f"Unknown spot '{spot}'. Known spots: {listing}. "
                f"Add it to {spots_path()} or pass lat/lng instead."
            )
        return found.name, found.lat, found.lng, found

    if lat is None or lng is None:
        raise ToolError(
            "Provide `lat` and `lng`, a saved `spot` name, or set SURF_PAL_DEFAULT_SPOT."
        )
    return f"{lat:.4f},{lng:.4f}", lat, lng, None


def _resolve_coords(lat: float | None, lng: float | None) -> tuple[float, float]:
    """Explicit coordinates, or the default spot's if none were given."""
    _, latitude, longitude, _ = _location(None, lat, lng)
    return latitude, longitude


def _saved_match(query: str) -> tuple[str, Spot] | None:
    """A saved spot whose key, name or alias matches the query."""
    target = normalize_place(query)
    if not target:
        return None
    for key, spot in load_spots().items():
        for candidate in (key, spot.name, *spot.aliases):
            if normalize_place(candidate) == target:
                return key, spot
    return None


def _default_source() -> str | None:
    """Where the effective default spot comes from, if there is one."""
    if os.environ.get("SURF_PAL_DEFAULT_SPOT", "").strip():
        return "SURF_PAL_DEFAULT_SPOT"
    return "spots.json" if get_default_spot() else None


def _pair_arg(
    values: list[float] | None, fallback: tuple[float, float], label: str
) -> tuple[float, float]:
    if values is None:
        return fallback
    if len(values) != 2:
        raise ToolError(f"`{label}` needs exactly two values: [min, max].")
    low, high = float(values[0]), float(values[1])
    if low < 0 or high <= low:
        raise ToolError(f"`{label}` needs 0 <= min < max, got {values}.")
    return (low, high)


def _window(
    start: str | None,
    end: str | None,
    hours: int,
    tz: ZoneInfo,
    max_hours: int = MAX_FORECAST_HOURS,
) -> tuple[datetime, datetime]:
    """Resolve a requested window, reading naive times in the caller's timezone."""
    start_dt = parse_when(start, default=now_utc(), tz=tz)
    assert start_dt is not None
    end_arg = parse_when(end, tz=tz)
    start_dt, end_dt = clamp_window(start_dt, end_arg, hours, max_hours)
    if end_arg is None and end_dt > start_dt:
        # `hours` means "how many hourly readings", and Stormglass treats `end`
        # inclusively, so trim one hour off a computed window.
        end_dt -= timedelta(hours=1)
    return start_dt, end_dt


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


def _pick(entry: dict[str, Any], field: str, preferred: str | None) -> float | None:
    """Read a Stormglass parameter that may be a scalar or a ``{source: value}`` map."""
    value = entry.get(field)
    scalar = _num(value)
    if scalar is not None:
        return scalar
    if isinstance(value, dict):
        wanted = _num(value.get(preferred)) if preferred else None
        if wanted is not None:
            return wanted
        samples = [_num(v) for v in value.values()]
        numbers = [s for s in samples if s is not None]
        if numbers:
            return sum(numbers) / len(numbers)
    return None


def _degree(value: float | None) -> int | None:
    return None if value is None else round(value) % 360


def _sample(
    raw_hours: list[dict[str, Any]], start: datetime, end: datetime, step: int
) -> list[tuple[datetime, dict[str, Any]]]:
    step = max(1, int(step))
    sampled: list[tuple[datetime, dict[str, Any]]] = []
    for raw in raw_hours:
        moment = parse_when(raw.get("time"))
        if moment is None:
            continue
        if moment < start - timedelta(minutes=5) or moment > end:
            continue
        if step > 1 and int((moment - start).total_seconds() // 3600) % step:
            continue
        sampled.append((moment, raw))
    sampled.sort(key=lambda item: item[0])
    return sampled


def _units_block(units: UnitSystem) -> dict[str, str]:
    return {
        "height": units.height,
        "speed": units.speed,
        "temperature": units.temperature,
        "wave_period": "s",
        "direction": "degrees, direction the wind/waves come from (0=N)",
    }


def _quota_info() -> dict[str, Any] | None:
    meta = get_client().quota
    if not isinstance(meta, dict):
        return None
    daily = _num(meta.get("dailyQuota"))
    used = _num(meta.get("requestCount"))
    info: dict[str, Any] = {"daily": _as_int(daily), "used": _as_int(used)}
    if daily is not None and used is not None:
        info["remaining"] = max(0, int(daily - used))
    return info


_ALL_SOURCES = {"all", "any", "*", ""}


def _snapshot_ttl_hours() -> float:
    """How long a stored snapshot is reused before refreshing, in hours."""
    raw = os.environ.get("SURF_PAL_SNAPSHOT_TTL", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return SNAPSHOT_TTL_HOURS


def _api_source(chosen: str) -> str | None:
    """Value for the ``source`` query parameter, or None to request every model."""
    return None if chosen.strip().lower() in _ALL_SOURCES else chosen.strip()


def _preferred_source(chosen: str) -> str | None:
    """Which model's value is shown as *the* forecast."""
    api_source = _api_source(chosen)
    if api_source is None:
        return "sg"
    return api_source.split(",")[0].strip() or None


def _spread(raw: dict[str, Any], field: str) -> tuple[float, float] | None:
    """Min/max of a parameter across models, when more than one reports it."""
    value = raw.get(field)
    if not isinstance(value, dict):
        return None
    numbers = sorted(
        float(item)
        for item in value.values()
        if isinstance(item, (int, float)) and not isinstance(item, bool)
    )
    if len(numbers) < 2:
        return None
    return numbers[0], numbers[-1]


def _confidence(primary_m: float | None, spread_m: tuple[float, float]) -> str | None:
    """How much the models agree on wave height."""
    if primary_m is None:
        return None
    width = spread_m[1] - spread_m[0]
    if width <= max(0.25, primary_m * 0.2):
        return "high"
    if width <= max(0.5, primary_m * 0.4):
        return "medium"
    return "low"


def _source_names(raw_hours: list[dict[str, Any]]) -> list[str]:
    names: set[str] = set()
    for raw in raw_hours[:24]:
        for field in ("waveHeight", "swellHeight", "windSpeed", "waterTemperature"):
            value = raw.get(field)
            if isinstance(value, dict):
                names.update(str(key) for key in value)
    return sorted(names)


async def _point_snapshot(
    lat: float,
    lng: float,
    source: str,
    start: datetime,
    end: datetime,
    *,
    refresh: bool,
) -> tuple[Snapshot, int, bool]:
    """Get a forecast snapshot, spending at most one request.

    Returns ``(snapshot, requests_used, stale)``. A fresh snapshot (younger than
    ``SNAPSHOT_TTL_HOURS``) costs nothing; otherwise one wide request refreshes it.
    If the daily quota is gone or the API fails, an older snapshot is served
    instead, flagged as stale.
    """
    store = SnapshotStore()
    existing = store.find(lat, lng, source, start, end)

    if existing is not None and not refresh and existing.age_hours() <= _snapshot_ttl_hours():
        return existing, 0, False

    client = get_client()
    if client.quota_exhausted:
        if existing is not None and existing.age_hours() <= SNAPSHOT_MAX_STALE_HOURS:
            return existing, 0, True
        raise ToolError(
            "Stormglass daily quota is exhausted and no cached snapshot covers that window. "
            "The quota resets at 00:00 UTC; snapshots already on disk still answer other "
            "windows of the same spot."
        )

    requested_hours = int((end - start).total_seconds() // 3600) + 1
    horizon = min(MAX_FORECAST_HOURS, max(DEFAULT_FETCH_HORIZON, requested_hours))
    fetch_start = min(start, now_utc())
    fetch_end = max(end, fetch_start + timedelta(hours=horizon - 1))
    fetch_end = min(fetch_end, fetch_start + timedelta(hours=MAX_FORECAST_HOURS - 1))

    try:
        payload = await client.get(
            "/weather/point",
            {
                "lat": lat,
                "lng": lng,
                "params": SURF_PARAMS,
                "start": api_timestamp(fetch_start),
                "end": api_timestamp(fetch_end),
                "source": _api_source(source),
            },
        )
    except StormglassError:
        if existing is not None and existing.age_hours() <= SNAPSHOT_MAX_STALE_HOURS:
            return existing, 0, True
        raise

    hours = payload.get("hours") or []
    if not hours:
        raise ToolError(
            f"Stormglass returned no forecast hours for that point between "
            f"{api_timestamp(fetch_start)} and {api_timestamp(fetch_end)}. "
            "Check that the coordinates are at sea."
        )

    snapshot = Snapshot(
        lat=lat,
        lng=lng,
        source=source,
        fetched_at=now_utc(),
        hours=hours,
        meta=payload.get("meta") if isinstance(payload.get("meta"), dict) else {},
    )
    store.save(snapshot)
    return snapshot, 1, False


def _snapshot_block(
    snapshot: Snapshot, tz: ZoneInfo, *, requests_used: int, stale: bool
) -> dict[str, Any]:
    block: dict[str, Any] = {
        "fetched_at_local": local_iso(snapshot.fetched_at, tz),
        "age_minutes": round(snapshot.age_hours() * 60),
        "cached": requests_used == 0,
        "stale": stale,
        "requests_used": requests_used,
        "horizon_hours": snapshot.span_hours,
    }
    if stale:
        block["note"] = (
            f"Served from a {snapshot.age_hours():.0f}h-old snapshot to save quota; "
            "models refresh roughly every 4 hours."
        )
    return block


def _spot_block(name: str, lat: float, lng: float, spot: Spot | None) -> dict[str, Any]:
    block: dict[str, Any] = {"name": name, "lat": lat, "lng": lng}
    if spot is not None:
        block.update(spot.to_dict())
        block["name"] = spot.name
    return block


def _build_surf_hour(
    moment: datetime,
    raw: dict[str, Any],
    *,
    units: UnitSystem,
    tz: ZoneInfo,
    preferred: str | None,
    spot: Spot | None,
) -> dict[str, Any]:
    wave_height_m = _pick(raw, "waveHeight", preferred)
    swell_height_m = _pick(raw, "swellHeight", preferred)
    wave_period_s = _pick(raw, "wavePeriod", preferred)
    swell_period_s = _pick(raw, "swellPeriod", preferred)
    wave_direction = _degree(_pick(raw, "waveDirection", preferred))
    swell_direction = _degree(_pick(raw, "swellDirection", preferred))
    secondary_height_m = _pick(raw, "secondarySwellHeight", preferred)
    secondary_period_s = _pick(raw, "secondarySwellPeriod", preferred)
    secondary_direction = _degree(_pick(raw, "secondarySwellDirection", preferred))
    wind_speed_ms = _pick(raw, "windSpeed", preferred)
    wind_gust_ms = _pick(raw, "gust", preferred)
    wind_direction = _degree(_pick(raw, "windDirection", preferred))
    water_c = _pick(raw, "waterTemperature", preferred)
    air_c = _pick(raw, "airTemperature", preferred)
    cloud = _pick(raw, "cloudCover", preferred)
    rain = _pick(raw, "precipitation", preferred)
    sea_level_m = _pick(raw, "seaLevel", preferred)

    facing = spot.facing_degrees if spot else None
    offshore_from = spot.offshore_from if spot else None
    relation = wind_relation(wind_direction, offshore_from)
    swell_from = swell_direction if swell_direction is not None else wave_direction
    alignment = alignment_of(swell_from, facing)
    off_degrees = swell_off_degrees(swell_from, facing)

    height_for_score = wave_height_m if wave_height_m is not None else swell_height_m
    # Combined wave period is dragged down by local wind waves; the swell period is
    # the honest signal for how much energy is arriving.
    period_for_score = swell_period_s if swell_period_s is not None else wave_period_s
    ideal_height = spot.ideal_swell_height_m if spot else DEFAULT_IDEAL_HEIGHT_M
    ideal_period = spot.ideal_swell_period_s if spot else DEFAULT_IDEAL_PERIOD_S

    score = score_hour(
        wave_height_m=height_for_score,
        wave_period_s=period_for_score,
        wind_speed_ms=wind_speed_ms,
        wind_relation=relation,
        swell_alignment=alignment,
        ideal_height_m=ideal_height,
        ideal_period_s=ideal_period,
    )

    hour: dict[str, Any] = {
        "time": moment.isoformat(),
        "time_local": local_iso(moment, tz),
        "label": local_label(moment, tz),
        "wave": {
            "height": convert_height(wave_height_m, units),
            "period_s": None if wave_period_s is None else round(wave_period_s, 1),
            "direction_deg": wave_direction,
            "direction": compass(wave_direction),
        },
        "swell": {
            "height": convert_height(swell_height_m, units),
            "period_s": None if swell_period_s is None else round(swell_period_s, 1),
            "direction_deg": swell_direction,
            "direction": compass(swell_direction),
        },
        "wind": {
            "speed": convert_speed(wind_speed_ms, units),
            "gust": convert_speed(wind_gust_ms, units),
            "direction_deg": wind_direction,
            "direction": compass(wind_direction),
            "relation": relation,
        },
        "water_temperature": convert_temperature(water_c, units),
        "air_temperature": convert_temperature(air_c, units),
        "cloud_cover": None if cloud is None else round(cloud),
        "precipitation": None if rain is None else round(rain, 2),
        "sea_level": convert_height(sea_level_m, units),
        "swell_alignment": alignment,
        "score": score,
        "rating": rate(
            score,
            wave_height_m=height_for_score,
            wind_speed_ms=wind_speed_ms,
            wind_relation=relation,
        ),
        "factors": factors(
            wave_height_m=height_for_score,
            wave_period_s=period_for_score,
            wind_speed_ms=wind_speed_ms,
            wind_gust_ms=wind_gust_ms,
            wind_relation=relation,
            alignment=alignment,
            swell_off_degrees=off_degrees,
            units=units.speed,
            speed_value=convert_speed(wind_speed_ms, units),
        ),
        # Stripped before returning; keeps unit-independent values for summarising.
        "_height_m": height_for_score,
    }
    if secondary_height_m is not None:
        hour["secondary_swell"] = {
            "height": convert_height(secondary_height_m, units),
            "period_s": None if secondary_period_s is None else round(secondary_period_s, 1),
            "direction_deg": secondary_direction,
            "direction": compass(secondary_direction),
        }

    spread: dict[str, list[float]] = {}
    wave_spread = _spread(raw, "waveHeight")
    if wave_spread is not None:
        spread["wave_height"] = [
            convert_height(wave_spread[0], units) or 0.0,
            convert_height(wave_spread[1], units) or 0.0,
        ]
        hour["confidence"] = _confidence(wave_height_m, wave_spread)
    swell_period_spread = _spread(raw, "swellPeriod")
    if swell_period_spread is not None:
        spread["swell_period"] = [
            round(swell_period_spread[0], 1),
            round(swell_period_spread[1], 1),
        ]
    wind_spread = _spread(raw, "windSpeed")
    if wind_spread is not None:
        spread["wind_speed"] = [
            convert_speed(wind_spread[0], units) or 0.0,
            convert_speed(wind_spread[1], units) or 0.0,
        ]
    if spread:
        hour["model_spread"] = spread
    return hour


def _strip_private(hours: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for hour in hours:
        hour.pop("_height_m", None)
    return hours


def _best_window(hours: list[dict[str, Any]], tz: ZoneInfo, size: int = 2) -> dict[str, Any] | None:
    """Best contiguous stretch of sampled hours, by mean score."""
    scored = [
        (index, hour)
        for index, hour in enumerate(hours)
        if hour.get("score") is not None and hour.get("_height_m") is not None
    ]
    if not scored:
        return None
    block_size = min(size, len(scored))
    best: tuple[float, int] | None = None
    for position in range(len(scored) - block_size + 1):
        block = scored[position : position + block_size]
        indices = [index for index, _ in block]
        if indices != list(range(indices[0], indices[0] + block_size)):
            continue  # gap in the data, not a real window
        mean = sum(float(hour["score"]) for _, hour in block) / block_size
        if best is None or mean > best[0]:
            best = (mean, position)
    if best is None:
        return None
    mean, position = best
    block = [hour for _, hour in scored[position : position + block_size]]
    first, last = block[0], block[-1]
    start = parse_when(first["time"])
    end = parse_when(last["time"])
    assert start is not None and end is not None
    step = 1.0
    if len(block) > 1:
        second = parse_when(block[1]["time"])
        if second is not None:
            step = max(1.0, (second - start).total_seconds() / 3600.0)
    best_hour = max(block, key=lambda hour: hour["score"] or 0.0)
    return {
        "start_local": local_iso(start, tz),
        "end_local": local_iso(end + timedelta(hours=step), tz),
        "label": f"{first['label']} - {local_label(end + timedelta(hours=step), tz)}",
        "mean_score": round(mean, 1),
        "rating": best_hour["rating"],
        "samples": block_size,
        "span_hours": round((end - start).total_seconds() / 3600.0 + step, 1),
    }


def _summarise(hours: list[dict[str, Any]], tz: ZoneInfo, units: UnitSystem) -> dict[str, Any]:
    by_day: dict[str, list[dict[str, Any]]] = {}
    for hour in hours:
        moment = parse_when(hour["time"])
        if moment is None:
            continue
        by_day.setdefault(local_date(moment, tz), []).append(hour)

    days: list[dict[str, Any]] = []
    for date, items in sorted(by_day.items()):
        heights = [h["_height_m"] for h in items if h.get("_height_m") is not None]
        swell_dirs = [
            h["swell"]["direction_deg"] for h in items if h["swell"]["direction_deg"] is not None
        ] or [h["wave"]["direction_deg"] for h in items if h["wave"]["direction_deg"] is not None]
        winds = [h["wind"]["speed"] for h in items if h["wind"]["speed"] is not None]
        relations = [h["wind"]["relation"] for h in items if h["wind"]["relation"]]
        best = max(items, key=lambda h: h["score"] if h["score"] is not None else -1)
        moment = parse_when(best["time"])
        assert moment is not None
        days.append(
            {
                "date": date,
                "day": day_name(moment, tz),
                "wave_height_min": convert_height(min(heights), units) if heights else None,
                "wave_height_max": convert_height(max(heights), units) if heights else None,
                "dominant_swell": dominant_direction(swell_dirs),
                "wind_speed_max": round(max(winds), 1) if winds else None,
                "dominant_wind": Counter(relations).most_common(1)[0][0] if relations else None,
                "best_time_local": best["label"],
                "best_score": best["score"],
                "best_rating": best["rating"],
            }
        )

    return {
        "best_window": _best_window(hours, tz),
        "days": days,
    }


# -- tools -----------------------------------------------------------------


@mcp.tool()
@_tool_errors
async def surf_forecast(
    spot: SpotArg = None,
    lat: LatArg = None,
    lng: LngArg = None,
    start: WhenArg = None,
    end: WhenArg = None,
    hours: Annotated[
        int,
        Field(
            ge=1,
            le=MAX_FORECAST_HOURS,
            description="Window length in hours when `end` is omitted.",
        ),
    ] = DEFAULT_WINDOW_HOURS,
    interval_hours: Annotated[
        int,
        Field(ge=1, le=24, description="Sampling step: 1 = hourly, 3 = every 3 hours (default)."),
    ] = 3,
    source: SourceArg = None,
    refresh: Annotated[
        bool,
        Field(
            description=(
                "Fetch a fresh snapshot even if a recent one is cached (alias: force a "
                "request). Leave false to spend no quota when possible."
            )
        ),
    ] = False,
    units: UnitArg = None,
    timezone: TimezoneArg = None,
) -> dict[str, Any]:
    """Surf forecast for a break: waves, swell, wind, water temperature and a 0-10 score.

    This is the main tool for "should I surf?" questions. It is quota-frugal: one
    Stormglass request returns up to 15 days x all parameters x every model, so the
    server fetches a wide snapshot once, stores it on disk, and slices every later
    question (other windows, other intervals, tide) from that copy. Re-asking within
    ~3 hours costs no request at all; `data.requests_used` in the reply says what it
    cost.

    Best results come from a saved spot, because the break's facing direction lets
    the score judge offshore wind and swell alignment; with raw lat/lng you still
    get heights, periods, directions and an absolute-wind score.

    Args:
        spot: Saved spot name or alias (see list_spots). Use instead of lat/lng.
        lat: Latitude, when not using a saved spot.
        lng: Longitude, when not using a saved spot.
        start: Start of the window. Defaults to now.
        end: End of the window. When set, `hours` is ignored.
        hours: Window length when `end` is omitted (default 120, max 360 = 15 days).
        interval_hours: Sampling step for the returned rows (default 3).
        source: 'all' (default) for every model plus their spread, a single dataset
            like 'sg', or a comma list like 'sg,ecmwf'.
        refresh: Force a new API request even when a recent snapshot exists.
        units: Output unit system (metric, imperial or surf).
        timezone: IANA timezone used for all local times.

    Returns:
        A dict with `spot`, `window`, `units`, `timezone`, `source`, `models`,
        `data` (snapshot age and how many requests it cost), `quota`, `summary`
        (best multi-hour stretch plus a per-day rollup) and `hours` (readings at the
        requested interval, each with score, rating, factors, model spread and a
        confidence label).
    """
    name, latitude, longitude, resolved = _location(spot, lat, lng)
    tz = resolve_timezone(timezone or get_default_timezone())
    chosen_units = unit_system(units or get_default_units())
    chosen_source = source or get_default_source()
    start_dt, end_dt = _window(start, end, hours, tz)

    snapshot, requests_used, stale = await _point_snapshot(
        latitude, longitude, chosen_source, start_dt, end_dt, refresh=refresh
    )

    sampled = _sample(snapshot.hours, start_dt, end_dt, interval_hours)
    if not sampled:
        raise ToolError(
            "No forecast hours matched the requested window and interval; "
            "try interval_hours=1 or a wider window."
        )

    preferred = _preferred_source(chosen_source)
    rows = [
        _build_surf_hour(moment, raw, units=chosen_units, tz=tz, preferred=preferred, spot=resolved)
        for moment, raw in sampled
    ]
    summary = _summarise(rows, tz, chosen_units)
    models = _source_names(snapshot.hours)

    return {
        "spot": _spot_block(name, latitude, longitude, resolved),
        "generated_at": local_iso(now_utc(), tz),
        "window": {
            "start_local": local_iso(start_dt, tz),
            "end_local": local_iso(end_dt, tz),
            "start_utc": start_dt.isoformat(),
            "end_utc": end_dt.isoformat(),
            "interval_hours": max(1, interval_hours),
        },
        "timezone": str(tz),
        "units": _units_block(chosen_units),
        "source": chosen_source,
        "primary_model": preferred if preferred in models else "model_mean",
        "models": models,
        "data": _snapshot_block(snapshot, tz, requests_used=requests_used, stale=stale),
        "quota": _quota_info(),
        "summary": summary,
        "hours": _strip_private(rows),
    }


@mcp.tool()
@_tool_errors
async def tide_extremes(
    lat: Annotated[
        float | None,
        Field(ge=-90, le=90, description="Latitude. Omit to use the default spot."),
    ] = None,
    lng: Annotated[
        float | None,
        Field(ge=-180, le=180, description="Longitude. Omit to use the default spot."),
    ] = None,
    start: WhenArg = None,
    end: WhenArg = None,
    hours: Annotated[
        int,
        Field(
            ge=1, le=MAX_FORECAST_HOURS, description="Window length in hours if `end` is omitted."
        ),
    ] = 48,
    datum: DatumArg = "MSL",
    units: UnitArg = None,
    timezone: TimezoneArg = None,
) -> dict[str, Any]:
    """High and low tide times for a coordinate, from the nearest tide station.

    Tide is astronomical and comes from a station, not from the wind/wave models,
    so this always costs one request. `station.distance_km` says how far the station
    is from the break; a large distance means less trustworthy times.

    Args:
        lat: Latitude, when not using the default spot.
        lng: Longitude, when not using the default spot.
        start: Start of the window. Defaults to now.
        end: End of the window. When set, `hours` is ignored.
        hours: Window length when `end` is omitted (default 48).
        datum: Reference level: LAT, MLLW, MLW, MSL, MHW, MHHW or HAT.
        units: Output unit system.
        timezone: IANA timezone used for all local times.

    Returns:
        A dict with `extremes` (time, local time, height and type), `station`,
        `window`, `units`, `timezone` and `quota`.
    """
    tz = resolve_timezone(timezone or get_default_timezone())
    chosen_units = unit_system(units or get_default_units())
    start_dt, end_dt = _window(start, end, hours, tz)

    lat, lng = _resolve_coords(lat, lng)

    data = await get_client().get(
        "/tide/extremes/point",
        {
            "lat": lat,
            "lng": lng,
            "start": api_timestamp(start_dt),
            "end": api_timestamp(end_dt),
            "datum": datum,
        },
    )

    extremes = []
    for entry in data.get("data") or []:
        moment = parse_when(entry.get("time"))
        if moment is None or moment < start_dt or moment > end_dt:
            continue
        extremes.append(
            {
                "time": moment.isoformat(),
                "time_local": local_iso(moment, tz),
                "label": local_label(moment, tz),
                "type": entry.get("type"),
                "height": convert_height(_num(entry.get("height")), chosen_units),
            }
        )

    station = _station_block(data)

    result: dict[str, Any] = {
        "extremes": extremes,
        "basis": "api",
        "window": {"start_local": local_iso(start_dt, tz), "end_local": local_iso(end_dt, tz)},
        "datum": datum,
        "units": _units_block(chosen_units),
        "timezone": str(tz),
        "station": station,
        "quota": _quota_info(),
    }
    if station and (station.get("distance_km") or 0) > 40:
        result["caveat"] = (
            f"Nearest tide station is {station['distance_km']} km away, "
            "so tide times may be off by a noticeable margin."
        )
    if not extremes:
        result["note"] = "No tide extremes returned for this window."
    return result


@mcp.tool()
@_tool_errors
async def tide_sea_level(
    lat: Annotated[
        float | None,
        Field(ge=-90, le=90, description="Latitude. Omit to use the default spot."),
    ] = None,
    lng: Annotated[
        float | None,
        Field(ge=-180, le=180, description="Longitude. Omit to use the default spot."),
    ] = None,
    start: WhenArg = None,
    end: WhenArg = None,
    hours: Annotated[
        int,
        Field(
            ge=1, le=MAX_FORECAST_HOURS, description="Window length in hours if `end` is omitted."
        ),
    ] = 24,
    datum: DatumArg = "MSL",
    interval_hours: Annotated[
        int, Field(ge=1, le=24, description="Sampling step (default 1 hour).")
    ] = 1,
    units: UnitArg = None,
    timezone: TimezoneArg = None,
) -> dict[str, Any]:
    """Hour-by-hour sea level (tide height) for a coordinate, from a tide station.

    Use this to see rising/falling tide through a session; use `tide_extremes`
    when you only need the high/low turns. This always costs one request: the
    `seaLevel` field of the weather endpoint is a small residual, not the tide.

    Args:
        lat: Latitude, when not using the default spot.
        lng: Longitude, when not using the default spot.
        start: Start of the window. Defaults to now.
        end: End of the window. When set, `hours` is ignored.
        hours: Window length when `end` is omitted (default 24).
        datum: Reference level: LAT, MLLW, MLW, MSL, MHW, MHHW or HAT.
        interval_hours: Sampling step in hours (default 1).
        units: Output unit system.
        timezone: IANA timezone used for all local times.

    Returns:
        A dict with `sea_level` rows (UTC and local time, level plus trend vs the
        previous row), `basis`, `station`, `units`, `timezone` and `quota`.
    """
    tz = resolve_timezone(timezone or get_default_timezone())
    chosen_units = unit_system(units or get_default_units())
    start_dt, end_dt = _window(start, end, hours, tz)

    lat, lng = _resolve_coords(lat, lng)

    data = await get_client().get(
        "/tide/extremes/sea-level/point",
        {
            "lat": lat,
            "lng": lng,
            "start": api_timestamp(start_dt),
            "end": api_timestamp(end_dt),
            "datum": datum,
        },
    )

    levels: list[tuple[datetime, float]] = []
    for entry in data.get("data") or []:
        moment = parse_when(entry.get("time"))
        level = _level_from_entry(entry)
        if moment is not None and level is not None:
            levels.append((moment, level))

    rows: list[dict[str, Any]] = []
    previous: float | None = None
    for moment, level in sorted(levels):
        if moment < start_dt or moment > end_dt:
            continue
        if int((moment - start_dt).total_seconds() // 3600) % max(1, interval_hours):
            continue
        trend = None
        if previous is not None:
            delta = level - previous
            trend = "rising" if delta > 0.005 else "falling" if delta < -0.005 else "steady"
        previous = level
        rows.append(
            {
                "time": moment.isoformat(),
                "time_local": local_iso(moment, tz),
                "label": local_label(moment, tz),
                "height": convert_height(level, chosen_units),
                "trend": trend,
            }
        )

    result: dict[str, Any] = {
        "sea_level": rows,
        "basis": "api",
        "window": {"start_local": local_iso(start_dt, tz), "end_local": local_iso(end_dt, tz)},
        "datum": datum,
        "units": _units_block(chosen_units),
        "timezone": str(tz),
        "station": _station_block(data),
        "quota": _quota_info(),
    }
    if not rows:
        result["note"] = "No sea level data returned for this window."
    return result


@mcp.tool()
@_tool_errors
async def astronomy(
    lat: Annotated[
        float | None,
        Field(ge=-90, le=90, description="Latitude. Omit to use the default spot."),
    ] = None,
    lng: Annotated[
        float | None,
        Field(ge=-180, le=180, description="Longitude. Omit to use the default spot."),
    ] = None,
    start: WhenArg = None,
    days: Annotated[int, Field(ge=1, le=14, description="How many days of data (default 3).")] = 3,
    timezone: TimezoneArg = None,
) -> dict[str, Any]:
    """Sunrise, sunset, dawn/dusk and moon data for a coordinate.

    Use it to answer "is there light left for a session?", to plan a dawn patrol,
    or to combine with `surf_forecast` scores.

    Args:
        lat: Latitude, when not using the default spot.
        lng: Longitude, when not using the default spot.
        start: First day of interest. Defaults to now.
        days: How many days to return (default 3, max 14).
        timezone: IANA timezone used for all local times.

    Returns:
        A dict with `days`: per-day sunrise/sunset, dawn and dusk windows, daylight
        hours and moon phase; plus `timezone` and `quota`.
    """
    tz = resolve_timezone(timezone or get_default_timezone())
    start_dt = parse_when(start, default=now_utc(), tz=tz)
    assert start_dt is not None
    end_dt = start_dt + timedelta(days=max(1, days))

    lat, lng = _resolve_coords(lat, lng)

    data = await get_client().get(
        "/astronomy/point",
        {"lat": lat, "lng": lng, "start": api_timestamp(start_dt), "end": api_timestamp(end_dt)},
    )

    rows = []
    for entry in data.get("data") or []:
        day = _astronomy_day(entry, tz)
        if day:
            rows.append(day)

    return {
        "days": rows,
        "timezone": str(tz),
        "quota": _quota_info(),
    }


@mcp.tool()
@_tool_errors
async def fetch_point_data(
    lat: Annotated[
        float | None,
        Field(ge=-90, le=90, description="Latitude. Omit to use the default spot."),
    ] = None,
    lng: Annotated[
        float | None,
        Field(ge=-180, le=180, description="Longitude. Omit to use the default spot."),
    ] = None,
    endpoint: Annotated[
        Literal["weather", "bio", "solar", "historical", "elevation"],
        Field(description="Stormglass family: weather, bio, solar, historical or elevation."),
    ] = "weather",
    params: Annotated[
        list[str] | None,
        Field(
            description=(
                "Stormglass parameter names, e.g. ['currentSpeed','currentDirection',"
                "'visibility']. Required except for endpoint='elevation'. Bio params "
                "like 'chlorophyll' or 'salinity' need endpoint='bio'."
            )
        ),
    ] = None,
    start: WhenArg = None,
    end: WhenArg = None,
    hours: Annotated[
        int, Field(ge=1, le=MAX_FORECAST_HOURS, description="Window length if `end` is omitted.")
    ] = 24,
    interval_hours: Annotated[
        int, Field(ge=1, le=24, description="Sampling step (default 1 hour).")
    ] = 1,
    source: SourceArg = None,
    timezone: TimezoneArg = None,
) -> dict[str, Any]:
    """Raw Stormglass point data for parameters the surf tools do not cover.

    Values are returned exactly as the API sends them: one entry per hour with a
    `{source: value}` map per parameter, so you can compare models or read a value
    from a specific dataset. Use `surf_forecast` for the surf essentials.

    `endpoint='historical'` requires start and end at least a week in the past and
    returns at most 10 days per request. `endpoint='elevation'` ignores the window
    and `params` (it returns seabed/land elevation at the coordinate).

    Args:
        lat: Latitude, when not using the default spot.
        lng: Longitude, when not using the default spot.
        params: Parameter names to fetch, e.g. ['waveHeight','windSpeed'].
        endpoint: weather, bio, solar, historical or elevation.
        start: Start of the window. Defaults to now.
        end: End of the window. When set, `hours` is ignored.
        hours: Window length when `end` is omitted (default 24).
        interval_hours: Sampling step in hours (default 1, use 3-6 for long ranges).
        source: Stormglass dataset, 'sg' by default.
        timezone: IANA timezone used for all local times.

    Returns:
        A dict with `endpoint`, `params`, `source`, `units` (SI passthrough),
        `timezone`, `quota` and either `hours` (raw per-source values) or
        `elevation` for the elevation endpoint.
    """
    lat, lng = _resolve_coords(lat, lng)
    tz = resolve_timezone(timezone or get_default_timezone())
    chosen_source = source or get_default_source()
    start_dt, end_dt = _window(start, end, hours, tz)

    if endpoint != "elevation" and not params:
        raise ToolError("`params` is required: list the Stormglass parameters to fetch.")
    if endpoint == "historical" and start is None:
        raise ToolError(
            "endpoint='historical' needs an explicit `start` at least a week in the past "
            "(and returns at most 10 days per request)."
        )
    requested = params or []

    if endpoint == "elevation":
        data = await get_client().get("/elevation/point", {"lat": lat, "lng": lng})
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        return {
            "endpoint": "elevation",
            "elevation": {
                "meters": _num(payload.get("elevation")),
                "note": "Negative values are below sea level (depth).",
                "dataset": (meta.get("elevation") or {}).get("source")
                if isinstance(meta.get("elevation"), dict)
                else None,
                "distance_km": meta.get("distance"),
            },
            "quota": _quota_info(),
        }

    path = {
        "weather": "/weather/point",
        "bio": "/bio/point",
        "solar": "/solar/point",
        "historical": "/historical/point",
    }[endpoint]

    data = await get_client().get(
        path,
        {
            "lat": lat,
            "lng": lng,
            "params": requested,
            "start": api_timestamp(start_dt),
            "end": api_timestamp(end_dt),
            "source": _api_source(chosen_source or ""),
        },
    )

    raw_hours = data.get("hours") or []
    sampled = _sample(raw_hours, start_dt, end_dt, interval_hours)
    rows = []
    for moment, entry in sampled:
        row = {"time": moment.isoformat(), "time_local": local_iso(moment, tz)}
        for param in requested:
            if param in entry:
                row[param] = entry[param]
        rows.append(row)

    return {
        "endpoint": endpoint,
        "params": requested,
        "source": chosen_source,
        "window": {
            "start_local": local_iso(start_dt, tz),
            "end_local": local_iso(end_dt, tz),
            "interval_hours": max(1, interval_hours),
        },
        "units": {
            "note": "SI passthrough from Stormglass: metres, m/s, °C, degrees from north.",
        },
        "timezone": str(tz),
        "quota": _quota_info(),
        "hours": rows,
    }


@mcp.tool()
@_tool_errors
async def find_tide_stations(
    lat: Annotated[
        float | None,
        Field(ge=-90, le=90, description="Latitude. Omit to use the default spot."),
    ] = None,
    lng: Annotated[
        float | None,
        Field(ge=-180, le=180, description="Longitude. Omit to use the default spot."),
    ] = None,
    radius_km: Annotated[
        float, Field(gt=0, le=2000, description="Search radius in kilometres.")
    ] = 150,
    limit: Annotated[int, Field(ge=1, le=50, description="Maximum stations to return.")] = 10,
) -> dict[str, Any]:
    """List tide stations near a coordinate, closest first.

    Useful to sanity-check a tide forecast: a distant station means less reliable
    tide times for the break. This endpoint does not consume quota.

    Args:
        lat: Latitude, when not using the default spot.
        lng: Longitude, when not using the default spot.
        radius_km: Search radius in kilometres (default 150).
        limit: Maximum number of stations to return (default 10).

    Returns:
        A dict with `stations` (name, coordinates, distance, source) and `quota`.
    """
    lat, lng = _resolve_coords(lat, lng)

    box = bounding_box(lat, lng, radius_km)
    data = await get_client().get("/tide/stations/area", {"box": box}, use_cache=True)

    stations = []
    for entry in data.get("data") or []:
        try:
            station_lat = float(entry["lat"])
            station_lng = float(entry["lng"])
        except (KeyError, TypeError, ValueError):
            continue
        distance = haversine_km(lat, lng, station_lat, station_lng)
        if distance > radius_km:
            continue
        stations.append(
            {
                "name": entry.get("name"),
                "lat": station_lat,
                "lng": station_lng,
                "distance_km": round(distance, 1),
                "source": entry.get("source"),
            }
        )
    stations.sort(key=lambda item: item["distance_km"])

    return {
        "stations": stations[:limit],
        "search": {"lat": lat, "lng": lng, "radius_km": radius_km, "box": box},
        "quota": _quota_info(),
    }


@mcp.tool()
@_tool_errors
async def get_elevation(
    lat: Annotated[
        float | None,
        Field(ge=-90, le=90, description="Latitude. Omit to use the default spot."),
    ] = None,
    lng: Annotated[
        float | None,
        Field(ge=-180, le=180, description="Longitude. Omit to use the default spot."),
    ] = None,
    units: UnitArg = None,
) -> dict[str, Any]:
    """Seabed or land elevation at a coordinate (bathymetry for a break).

    Negative values are below sea level, so this answers "how deep is it here?"
    and helps judge reef or sandbank breaks.

    Args:
        lat: Latitude, when not using the default spot.
        lng: Longitude, when not using the default spot.
        units: Output unit system.

    Returns:
        A dict with `elevation` (height plus unit), the dataset used and `quota`.
    """
    lat, lng = _resolve_coords(lat, lng)
    chosen_units = unit_system(units or get_default_units())
    data = await get_client().get("/elevation/point", {"lat": lat, "lng": lng})
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    elevation_m = _num(payload.get("elevation"))
    elevation_meta = meta.get("elevation") if isinstance(meta.get("elevation"), dict) else {}

    return {
        "elevation": {
            "value": convert_height(elevation_m, chosen_units),
            "unit": chosen_units.height,
            "meters": elevation_m,
            "meaning": "depth below sea level"
            if (elevation_m or 0) < 0
            else "height above sea level",
        },
        "dataset": elevation_meta.get("source"),
        "distance_km": meta.get("distance"),
        "quota": _quota_info(),
    }


@mcp.tool()
@_tool_errors
async def list_spots() -> dict[str, Any]:
    """List saved surf spots that can be used by name instead of lat/lng.

    Spots live in a JSON file (default ``./spots.json`` or
    ``~/.config/surf-pal/spots.json``) and can add a break's facing direction,
    ideal swell window and notes, which sharpens the surf score.

    Returns:
        A dict with `spots` (name, coordinates, facing, ideal ranges, notes),
        `file` (the path that was read) and a hint when nothing is configured.
    """
    path = spots_path()
    try:
        spots = load_spots(path)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc

    unique = {id(spot): spot for spot in spots.values()}
    result: dict[str, Any] = {
        "file": str(path),
        "default": get_default_spot(),
        "default_source": _default_source(),
        "spots": [spot.to_dict() for spot in sorted(unique.values(), key=lambda s: s.name)],
    }
    if not result["spots"]:
        result["hint"] = (
            "No spots configured yet. Ask the user where they surf and call save_spot, "
            "or pass lat/lng to the forecast tools."
        )
    elif result["default"] is None:
        result["hint"] = (
            "No default spot set. Call set_default_spot so a bare surf_forecast() "
            "checks the user's usual break."
        )
    return result


@mcp.tool()
@_tool_errors
async def save_spot(
    name: Annotated[
        str,
        Field(min_length=1, max_length=80, description="Spot name as people say it."),
    ],
    lat: Annotated[float, Field(ge=-90, le=90, description="Latitude in decimal degrees.")],
    lng: Annotated[float, Field(ge=-180, le=180, description="Longitude in decimal degrees.")],
    facing_degrees: Annotated[
        float | None,
        Field(
            ge=0,
            lt=360,
            description=(
                "Compass direction the beach looks at, i.e. where waves arrive from. "
                "'The beach faces south' is 180."
            ),
        ),
    ] = None,
    offshore_wind_from: Annotated[
        float | None,
        Field(
            ge=0,
            lt=360,
            description=(
                "Compass direction the clean offshore wind comes from. Defaults to "
                "the opposite of facing_degrees."
            ),
        ),
    ] = None,
    ideal_swell_height_m: Annotated[
        list[float] | None,
        Field(description="[min, max] wave height in metres the user enjoys, e.g. [1.0, 2.0]."),
    ] = None,
    ideal_swell_period_s: Annotated[
        list[float] | None,
        Field(description="[min, max] swell period in seconds, e.g. [9, 15]."),
    ] = None,
    aliases: Annotated[
        list[str] | None,
        Field(description="Other names the user may use, e.g. ['rosa', 'praia da rosa']."),
    ] = None,
    notes: Annotated[
        str | None,
        Field(description="Local knowledge worth keeping: bottom, hazards, local rules."),
    ] = None,
    make_default: Annotated[
        bool,
        Field(description="Make this the spot used when a tool is called without coordinates."),
    ] = False,
) -> dict[str, Any]:
    """Save or update a surf spot so it can be used by name.

    Call this the first time the user names the beach they surf: it persists the
    coordinates, and any orientation or size preferences, to the spot file. The
    first spot saved becomes the default automatically, so afterwards a bare
    `surf_forecast()` checks it. Re-saving the same name updates it.

    `facing_degrees` is the direction the beach looks at (waves arrive from there):
    south is 180, east is 90. It enables the offshore-wind and swell-alignment
    judgement, so ask for it if the user knows. Rough values are fine.

    Args:
        name: Spot name as people say it; becomes a stable key.
        lat: Latitude in decimal degrees.
        lng: Longitude in decimal degrees.
        facing_degrees: Direction the beach faces, 0-360.
        offshore_wind_from: Direction of the clean wind; defaults to facing + 180.
        ideal_swell_height_m: [min, max] metres for full marks.
        ideal_swell_period_s: [min, max] seconds.
        aliases: Alternative names the user may say.
        notes: Free text kept with the spot.
        make_default: Also make it the default spot.

    Returns:
        A dict with `saved`, `key`, `spot`, `default`, `default_source`, `file` and
        the list of saved `spots`, plus a note when the default did not change.
    """
    key = slugify(name)
    first_spot = not load_spots()
    spot = Spot(
        name=name.strip(),
        lat=lat,
        lng=lng,
        aliases=tuple(alias.strip().lower() for alias in (aliases or []) if alias.strip()),
        facing_degrees=None if facing_degrees is None else facing_degrees % 360.0,
        offshore_wind_from=None if offshore_wind_from is None else offshore_wind_from % 360.0,
        ideal_swell_height_m=_pair_arg(
            ideal_swell_height_m, DEFAULT_IDEAL_HEIGHT_M, "ideal_swell_height_m"
        ),
        ideal_swell_period_s=_pair_arg(
            ideal_swell_period_s, DEFAULT_IDEAL_PERIOD_S, "ideal_swell_period_s"
        ),
        notes=(notes or "").strip(),
    )
    use_default = make_default or first_spot
    path = save_spot_to_file(spot, key, make_default=use_default)

    effective = get_default_spot()
    result: dict[str, Any] = {
        "saved": True,
        "key": key,
        "spot": spot.to_dict(),
        "default": effective,
        "default_source": _default_source(),
        "file": str(path),
        "spots": sorted({saved.name for saved in load_spots().values()}),
    }
    if use_default and effective and effective.lower() not in {key, *spot.aliases}:
        result["note"] = (
            f"Saved, but the daily default is still '{effective}' because "
            "SURF_PAL_DEFAULT_SPOT is set and takes precedence over the file."
        )
    elif effective is None:
        result["note"] = (
            "Saved, but no default spot is set. Call set_default_spot to make this "
            "the one a bare surf_forecast() uses."
        )
    return result


@mcp.tool()
@_tool_errors
async def set_default_spot(
    name: Annotated[str, Field(min_length=1, description="Saved spot name or alias.")],
) -> dict[str, Any]:
    """Choose the spot used when a tool is called without coordinates.

    This is the "my beach" setting: after it, `surf_forecast()` with no arguments,
    and the tide/astronomy/elevation tools without coordinates, use this break.
    It is stored in the spot file, so it survives restarts.

    Args:
        name: Saved spot name or alias.

    Returns:
        A dict with `default`, `key`, `spot`, `file` and `default_source`; `note`
        explains when `SURF_PAL_DEFAULT_SPOT` overrides the file.
    """
    key, spot = resolve_spot_key(name)
    path = set_file_default(key)
    effective = get_default_spot()
    result: dict[str, Any] = {
        "default": effective,
        "default_source": _default_source(),
        "key": key,
        "spot": spot.to_dict(),
        "file": str(path),
    }
    if effective and effective.lower() not in {key, *spot.aliases}:
        result["note"] = (
            f"Wrote the default to {path.name}, but SURF_PAL_DEFAULT_SPOT is set to "
            f"'{effective}' and takes precedence. Unset it to use the file default."
        )
    return result


@mcp.tool()
@_tool_errors
async def find_spot(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=120,
            description="Beach or place name, e.g. 'Mariscal, Bombinhas'.",
        ),
    ],
    limit: Annotated[int, Field(ge=1, le=10, description="Maximum candidates (default 5).")] = 5,
) -> dict[str, Any]:
    """Find a beach by name and return coordinate candidates.

    Use this whenever the user names a beach instead of giving coordinates. Saved
    spots are checked first (offline); otherwise a keyless OSM geocoder is used. It
    never invents a location: an empty `candidates` list means "not found", and
    several candidates means the name is ambiguous, so ask the user which one.

    Args:
        query: Beach or place name, optionally with city or country.
        limit: Maximum candidates to return.

    Returns:
        A dict with `found`, `candidates` (name, coordinates, region, kind, and
        `saved_as` when already saved), `source` and a `next` hint.
    """
    saved = _saved_match(query)
    if saved is not None:
        key, spot = saved
        return {
            "found": True,
            "source": "spots.json",
            "candidates": [{**spot.to_dict(), "saved_as": key, "kind": "saved spot"}],
            "next": (
                "Already saved. Call surf_forecast with this spot, or describe_spot "
                "to refresh its metadata."
            ),
        }

    if geocoder_disabled():
        return {
            "found": False,
            "source": None,
            "candidates": [],
            "hint": "Name lookup is disabled (SURF_PAL_DISABLE_GEOCODER). Pass lat/lng.",
        }

    places = await get_osm().search(query, limit=limit)
    if not places:
        return {
            "found": False,
            "source": "nominatim",
            "candidates": [],
            "hint": (
                "No match. Ask for the nearest town or country, or pass lat/lng. "
                "Do not guess coordinates."
            ),
        }

    saved_spots = load_spots()
    candidates: list[dict[str, Any]] = []
    for place in places:
        item = place.to_dict()
        for key, spot in saved_spots.items():
            if abs(spot.lat - place.lat) < 0.01 and abs(spot.lng - place.lng) < 0.01:
                item["saved_as"] = key
                break
        candidates.append(item)

    return {
        "found": True,
        "source": "nominatim",
        "candidates": candidates,
        "next": (
            "Confirm which candidate the user means, then call describe_spot with its lat/lng."
        ),
    }


@mcp.tool()
@_tool_errors
async def describe_spot(
    lat: Annotated[float, Field(ge=-90, le=90, description="Latitude in decimal degrees.")],
    lng: Annotated[float, Field(ge=-180, le=180, description="Longitude in decimal degrees.")],
    name: Annotated[
        str | None,
        Field(
            max_length=120,
            description="Confirmed name from find_spot; kept in the proposal if given.",
        ),
    ] = None,
    include_elevation: Annotated[
        bool,
        Field(description="Also fetch seabed/land elevation (costs one Stormglass request)."),
    ] = False,
    units: UnitArg = None,
) -> dict[str, Any]:
    """Propose what is known about a coordinate: nearby name, facing, offshore wind.

    Call this after `find_spot` and before `save_spot`, so the user confirms facts
    instead of answering four questions. The facing direction is derived from OSM
    coastline geometry and always carries a confidence and its evidence; treat it
    as a proposal, not a fact. Costs no Stormglass quota unless `include_elevation`
    is true.

    Args:
        lat: Latitude in decimal degrees.
        lng: Longitude in decimal degrees.
        name: Confirmed name from `find_spot`; if omitted, OSM's name is proposed.
        include_elevation: Fetch elevation/depth too (one request).
        units: Output unit system for elevation.

    Returns:
        A dict with `nearby`, `orientation` (facing, confidence, evidence),
        `proposal` ready to pass to `save_spot`, `elevation` when asked, `sources`,
        `notes` and `quota`.
    """
    chosen_units = unit_system(units or get_default_units())
    notes: list[str] = []
    sources: list[str] = []
    place = None
    orientation = None

    if geocoder_disabled():
        notes.append(
            "Name lookup and coastline derivation are disabled "
            "(SURF_PAL_DISABLE_GEOCODER); only the coordinates are known."
        )
    else:
        osm = get_osm()
        try:
            place = await osm.reverse(lat, lng)
            if place is not None:
                sources.append("nominatim:reverse")
        except OsmError as exc:
            notes.append(f"Could not look up the place name: {exc}")

        try:
            coastline = await osm.coastline(lat, lng)
            orientation = shoreline_orientation(coastline, lat, lng)
            if orientation.facing_degrees is None:
                notes.append("No coastline segment nearby, so the facing direction is unknown.")
            else:
                sources.append(orientation.source or "osm:coastline")
                if orientation.confidence != "high":
                    notes.append(
                        f"Facing is a {orientation.confidence}-confidence estimate from "
                        f"{orientation.segment_count} coastline segments "
                        f"({orientation.span_km:.1f} km of coast); confirm it with a local."
                    )
                if orientation.distance_km is not None and orientation.distance_km > 0.5:
                    notes.append(
                        f"The nearest coastline is {orientation.distance_km:.1f} km away, so "
                        "these coordinates may be inland or inside a bay. Check the marker "
                        "on a map before saving; a beach candidate's coordinates are better."
                    )
        except OsmError as exc:
            notes.append(f"Could not derive the facing direction: {exc}")

    proposal: dict[str, Any] = {"lat": lat, "lng": lng}
    chosen_name = (name or "").strip() or (place.name if place is not None else "")
    if chosen_name:
        proposal["name"] = chosen_name
    else:
        notes.append("No name was confirmed or found nearby; ask the user what it is called.")
    if name and place is not None and normalize_place(name) != normalize_place(place.name):
        notes.append(
            f"OSM names the nearest feature '{place.name}'; the confirmed name "
            f"'{name.strip()}' is kept in the proposal."
        )
    if orientation is not None and orientation.facing_degrees is not None:
        proposal["facing_degrees"] = orientation.facing_degrees
        proposal["offshore_wind_from"] = orientation.offshore_wind_from

    elevation = None
    if include_elevation:
        if get_client().quota_exhausted:
            notes.append("Stormglass quota is exhausted; skipped elevation.")
        else:
            data = await get_client().get("/elevation/point", {"lat": lat, "lng": lng})
            payload = data.get("data") if isinstance(data.get("data"), dict) else {}
            elevation_m = _num(payload.get("elevation"))
            if elevation_m is None:
                notes.append("Stormglass returned no elevation for that point.")
            else:
                elevation = {
                    "value": convert_height(elevation_m, chosen_units),
                    "unit": chosen_units.height,
                    "meters": elevation_m,
                    "meaning": (
                        "depth below sea level" if elevation_m < 0 else "height above sea level"
                    ),
                }
                sources.append("stormglass:elevation")

    return {
        "lat": lat,
        "lng": lng,
        "nearby": place.to_dict() if place is not None else None,
        "orientation": orientation.to_dict() if orientation is not None else None,
        "elevation": elevation,
        "proposal": proposal,
        "sources": sorted(set(sources)),
        "notes": notes,
        "quota": _quota_info(),
        "next": (
            "Confirm the proposal with the user, then pass it to save_spot. If it has "
            "no name, ask the user what the break is called."
        ),
    }


@mcp.tool()
@_tool_errors
async def check_api_key() -> dict[str, Any]:
    """Verify the Stormglass API key and report today's quota usage.

    Cheap call (tide station list, no quota cost). Run it after configuring the
    server to confirm the key works.

    Returns:
        A dict with `ok`, `quota` (daily/used/remaining) and a short `message`.
    """
    data = await get_client().get("/tide/stations/area", {"box": "1,1:0,0"}, use_cache=False)
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    return {
        "ok": True,
        "quota": _quota_info(),
        "cost": meta.get("cost"),
        "message": "API key works.",
    }


# -- small formatting helpers ---------------------------------------------


def _station_block(data: dict[str, Any]) -> dict[str, Any] | None:
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    station = meta.get("station") if isinstance(meta.get("station"), dict) else None
    if not station:
        return None
    block = {
        "name": station.get("name"),
        "distance_km": station.get("distance"),
        "lat": station.get("lat"),
        "lng": station.get("lng"),
        "source": station.get("source"),
    }
    return {key: value for key, value in block.items() if value is not None}


def _level_from_entry(entry: dict[str, Any]) -> float | None:
    direct = _num(entry.get("sg"))
    if direct is not None:
        return direct
    numbers = [_num(value) for key, value in entry.items() if key != "time"]
    values = [value for value in numbers if value is not None]
    return sum(values) / len(values) if values else None


def _astronomy_day(entry: dict[str, Any], tz: ZoneInfo) -> dict[str, Any] | None:
    moment = parse_when(entry.get("time"))
    if moment is None:
        return None

    def localize(key: str) -> str | None:
        value = entry.get(key)
        parsed = parse_when(value) if isinstance(value, str) else None
        return local_iso(parsed, tz) if parsed else None

    sunrise = parse_when(entry.get("sunrise")) if isinstance(entry.get("sunrise"), str) else None
    sunset = parse_when(entry.get("sunset")) if isinstance(entry.get("sunset"), str) else None
    daylight = None
    if sunrise and sunset:
        daylight = round((sunset - sunrise).total_seconds() / 3600.0, 1)

    moon_phase = entry.get("moonPhase") if isinstance(entry.get("moonPhase"), dict) else {}
    phase_current = moon_phase.get("current") if isinstance(moon_phase.get("current"), dict) else {}
    phase_closest = moon_phase.get("closest") if isinstance(moon_phase.get("closest"), dict) else {}

    return {
        "date": local_date(moment, tz),
        "day": day_name(moment, tz),
        "sunrise": localize("sunrise"),
        "sunset": localize("sunset"),
        "civil_dawn": localize("civilDawn"),
        "civil_dusk": localize("civilDusk"),
        "nautical_dawn": localize("nauticalDawn"),
        "nautical_dusk": localize("nauticalDusk"),
        "astronomical_dawn": localize("astronomicalDawn"),
        "astronomical_dusk": localize("astronomicalDusk"),
        "daylight_hours": daylight,
        "moonrise": localize("moonrise"),
        "moonset": localize("moonset"),
        "moon_illumination": _num(entry.get("moonFraction")),
        "moon_phase": {
            "current": phase_current.get("text"),
            "closest": phase_closest.get("text"),
        },
    }
