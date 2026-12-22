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
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from . import __version__
from .cache import (
    ASTRONOMY_CACHE_MAX_STALE_HOURS,
    ASTRONOMY_CACHE_TTL_HOURS,
    SEA_LEVEL_CACHE_MAX_STALE_HOURS,
    SEA_LEVEL_CACHE_TTL_HOURS,
    SINGLE_FLIGHT,
    TIDE_CACHE_MAX_STALE_HOURS,
    TIDE_CACHE_TTL_HOURS,
    CachedValue,
    DiskCache,
    cache_key,
    cached_call_with_meta,
    coord_key,
)
from .config import (
    DEFAULT_IDEAL_HEIGHT_M,
    DEFAULT_IDEAL_PERIOD_S,
    Spot,
    allow_refresh,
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
    validate_profile_id,
)
from .forecast import (
    astronomy_day_dict,
    build_surf_hour,
    sample_hours,
    strip_private,
    summarise,
)
from .geo import bounding_box, haversine_km
from .osm import OsmClient, OsmError, normalize_place, shoreline_orientation
from .providers.base import (
    AstronomyDay,
    AstronomyQuery,
    Capability,
    ForecastQuery,
    Provider,
    ProviderError,
    RawPointQuery,
    SeaLevelSeries,
    TideExtremes,
    TideQuery,
    UnsupportedCapability,
)
from .providers.registry import create_provider
from .store import SNAPSHOT_MAX_STALE_HOURS, SNAPSHOT_TTL_HOURS, Snapshot, SnapshotStore
from .timeutil import (
    clamp_window,
    local_iso,
    local_label,
    now_utc,
    parse_when,
    resolve_timezone,
    start_of_local_day,
    timezone_for_coords,
)
from .units import (
    UnitSystem,
    convert_height,
    unit_system,
)

load_dotenv()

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
            "offset like '+36h' or '+3d'. Naive times are read in the tool's `timezone`; "
            "add a Z or offset for absolute time. Minutes/hours add in UTC; days/weeks "
            "use local calendar days. Defaults to now."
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
            "'Europe/Lisbon'. Defaults to the resolved spot's timezone, then "
            "SURF_PAL_TIMEZONE or UTC."
        )
    ),
]
DatumArg = Annotated[
    Literal["LAT", "MLLW", "MLW", "MSL", "MHW", "MHHW", "HAT"],
    Field(description="Reference level for tide heights. Defaults to MSL."),
]
SourceArg = Annotated[str | None, Field(description=SOURCE_GUIDE)]
ProfileArg = Annotated[
    str | None,
    Field(
        description=(
            "Internal host-injected profile id (numeric Telegram user id). "
            "Leave unset for single-user/legacy spot storage."
        )
    ),
]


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

_provider: Provider | None = None
_osm: OsmClient | None = None


def get_provider() -> Provider:
    """Lazily created process-wide provider (also the seam used by tests)."""
    global _provider
    if _provider is None:
        _provider = create_provider()
    return _provider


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
            if kwargs.get("profile_id") is not None:
                validate_profile_id(kwargs["profile_id"])
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except (ProviderError, OsmError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


def _require_capability(provider: Provider, capability: Capability, tool: str) -> None:
    """Fail readably when the active provider does not offer a data family."""
    if capability not in provider.capabilities:
        raise UnsupportedCapability(provider.name, tool)


# -- shared helpers --------------------------------------------------------


def _resolve_tz(timezone: str | None, lat: float, lng: float) -> ZoneInfo:
    """Explicit timezone, else the spot's IANA zone, else SURF_PAL_TIMEZONE."""
    if timezone is not None and timezone.strip():
        return resolve_timezone(timezone)
    detected = timezone_for_coords(lat, lng)
    if detected is not None:
        return detected
    return resolve_timezone(get_default_timezone())


def _location(
    spot: str | None,
    lat: float | None,
    lng: float | None,
    profile_id: str | None = None,
) -> tuple[str, float, float, Spot | None]:
    """Resolve a saved spot name or explicit coordinates.

    With nothing supplied, falls back to the profile's default spot (or the
    legacy default when no profile id is given).
    """
    from_default = False
    if spot is None and lat is None and lng is None:
        default = get_default_spot(profile_id)
        if default:
            spot, from_default = default, True

    path = spots_path(profile_id)
    if spot:
        if lat is not None or lng is not None:
            raise ToolError("Pass either a saved `spot` name or `lat`/`lng`, not both.")
        spots = load_spots(path)
        found = spots.get(spot.strip().lower())
        if found is None:
            known = sorted({s.name for s in spots.values()})
            listing = ", ".join(known) if known else "none configured"
            if from_default:
                if profile_id is not None:
                    raise ToolError(
                        f"Default spot '{spot}' for this profile does not exist. "
                        f"Known spots: {listing}. Fix the default in {path}."
                    )
                raise ToolError(
                    f"SURF_PAL_DEFAULT_SPOT is set to '{spot}', but no such spot exists. "
                    f"Known spots: {listing}. Fix the name in {path} or unset "
                    "the variable."
                )
            raise ToolError(
                f"Unknown spot '{spot}'. Known spots: {listing}. "
                f"Add it to {path} or pass lat/lng instead."
            )
        return found.name, found.lat, found.lng, found

    if lat is None or lng is None:
        raise ToolError(
            "Provide `lat` and `lng`, a saved `spot` name, or set SURF_PAL_DEFAULT_SPOT."
        )
    return f"{lat:.4f},{lng:.4f}", lat, lng, None


def _resolve_coords(
    lat: float | None, lng: float | None, profile_id: str | None = None
) -> tuple[float, float]:
    """Explicit coordinates, or the default spot's if none were given."""
    _, latitude, longitude, _ = _location(None, lat, lng, profile_id)
    return latitude, longitude


def _saved_match(query: str, profile_id: str | None = None) -> tuple[str, Spot] | None:
    """A saved spot whose key, name or alias matches the query."""
    target = normalize_place(query)
    if not target:
        return None
    for key, spot in load_spots(spots_path(profile_id)).items():
        for candidate in (key, spot.name, *spot.aliases):
            if normalize_place(candidate) == target:
                return key, spot
    return None


def _default_source(profile_id: str | None = None) -> str | None:
    """Where the effective default spot comes from, if there is one."""
    if profile_id is not None:
        return "spots.json" if get_default_spot(profile_id) else None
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
    max_hours: int | None = None,
) -> tuple[datetime, datetime]:
    """Resolve a requested window, reading naive times in the caller's timezone."""
    start_dt = parse_when(start, default=now_utc(), tz=tz)
    assert start_dt is not None
    end_arg = parse_when(end, tz=tz)
    if max_hours is None:
        max_hours = min(MAX_FORECAST_HOURS, get_provider().max_forecast_hours)
    start_dt, end_dt = clamp_window(start_dt, end_arg, hours, max_hours)
    if end_arg is None and end_dt > start_dt:
        # `hours` means "how many hourly readings", and Stormglass treats `end`
        # inclusively, so trim one hour off a computed window.
        end_dt -= timedelta(hours=1)
    return start_dt, end_dt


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
    return get_provider().quota_info()


def _decode_tide_extremes(data: Any) -> TideExtremes:
    value = TideExtremes.from_json(data)
    if value is None:
        raise ValueError("Invalid cached tide extremes.")
    return value


def _decode_sea_level(data: Any) -> SeaLevelSeries:
    value = SeaLevelSeries.from_json(data)
    if value is None:
        raise ValueError("Invalid cached sea level.")
    return value


def _decode_astronomy(data: Any) -> list[AstronomyDay]:
    if not isinstance(data, list):
        raise ValueError("Invalid cached astronomy.")
    days: list[AstronomyDay] = []
    for item in data:
        day = AstronomyDay.from_json(item)
        if day is None:
            raise ValueError("Invalid cached astronomy day.")
        days.append(day)
    return days


async def _cached_tide_extremes(
    provider: Provider,
    lat: float,
    lng: float,
    start: datetime,
    end: datetime,
    datum: str,
) -> CachedValue:
    key = cache_key("tide_extremes", provider.name, coord_key(lat, lng), start, end, datum.upper())

    async def fetch() -> TideExtremes:
        return await provider.fetch_tide_extremes(
            TideQuery(lat=lat, lng=lng, start=start, end=end, datum=datum)
        )

    return await cached_call_with_meta(
        DiskCache("tide_extremes", stale_hours=TIDE_CACHE_MAX_STALE_HOURS),
        key,
        ttl_hours=TIDE_CACHE_TTL_HOURS,
        max_stale_hours=TIDE_CACHE_MAX_STALE_HOURS,
        fetch=fetch,
        encode=lambda value: value.to_json(),
        decode=_decode_tide_extremes,
        fallback_errors=(ProviderError,),
    )


async def _cached_sea_level(
    provider: Provider,
    lat: float,
    lng: float,
    start: datetime,
    end: datetime,
    datum: str,
) -> CachedValue:
    key = cache_key("tide_sea_level", provider.name, coord_key(lat, lng), start, end, datum.upper())

    async def fetch() -> SeaLevelSeries:
        return await provider.fetch_sea_level(
            TideQuery(lat=lat, lng=lng, start=start, end=end, datum=datum)
        )

    return await cached_call_with_meta(
        DiskCache("tide_sea_level", stale_hours=SEA_LEVEL_CACHE_MAX_STALE_HOURS),
        key,
        ttl_hours=SEA_LEVEL_CACHE_TTL_HOURS,
        max_stale_hours=SEA_LEVEL_CACHE_MAX_STALE_HOURS,
        fetch=fetch,
        encode=lambda value: value.to_json(),
        decode=_decode_sea_level,
        fallback_errors=(ProviderError,),
    )


async def _cached_astronomy(
    provider: Provider,
    lat: float,
    lng: float,
    start: datetime,
    end: datetime,
    timezone: str,
) -> CachedValue:
    key = cache_key("astronomy", provider.name, coord_key(lat, lng), start, end, timezone)

    async def fetch() -> list[AstronomyDay]:
        return await provider.fetch_astronomy(
            AstronomyQuery(lat=lat, lng=lng, start=start, end=end, timezone=timezone)
        )

    return await cached_call_with_meta(
        DiskCache("astronomy", stale_hours=ASTRONOMY_CACHE_MAX_STALE_HOURS),
        key,
        ttl_hours=ASTRONOMY_CACHE_TTL_HOURS,
        max_stale_hours=ASTRONOMY_CACHE_MAX_STALE_HOURS,
        fetch=fetch,
        encode=lambda days: [day.to_json() for day in days],
        decode=_decode_astronomy,
        fallback_errors=(ProviderError,),
    )


def _cache_data_block(outcome: CachedValue, tz: ZoneInfo) -> dict[str, Any]:
    age_hours = max(0.0, (datetime.now(UTC) - outcome.fetched_at).total_seconds() / 3600.0)
    return {
        "fetched_at_local": local_iso(outcome.fetched_at, tz),
        "age_minutes": round(age_hours * 60),
        "cached": outcome.cached,
        "stale": outcome.stale,
    }


def _snapshot_ttl_hours() -> float:
    """How long a stored snapshot is reused before refreshing, in hours."""
    raw = os.environ.get("SURF_PAL_SNAPSHOT_TTL", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return SNAPSHOT_TTL_HOURS


async def _point_snapshot(
    lat: float,
    lng: float,
    source: str,
    start: datetime,
    end: datetime,
    *,
    refresh: bool,
) -> tuple[Snapshot, int, bool]:
    """Get a forecast snapshot, spending at most one wide fetch.

    Returns ``(snapshot, requests_used, stale)``. A fresh snapshot (younger than
    ``SNAPSHOT_TTL_HOURS``) costs nothing; otherwise one wide request refreshes it.
    If the daily quota is gone or the API fails, an older snapshot is served
    instead, flagged as stale.
    """
    provider = get_provider()
    _require_capability(provider, Capability.FORECAST, "forecast")
    store = SnapshotStore()
    existing = store.find(lat, lng, source, start, end, provider=provider.name)
    effective_refresh = refresh and allow_refresh()

    if (
        existing is not None
        and not effective_refresh
        and existing.age_hours() <= _snapshot_ttl_hours()
    ):
        return existing, 0, False

    if provider.quota_exhausted:
        if existing is not None and existing.age_hours() <= SNAPSHOT_MAX_STALE_HOURS:
            return existing, 0, True
        raise ToolError(
            f"{provider.display_name} daily quota is exhausted and no cached snapshot covers "
            "that window. The quota resets at 00:00 UTC; snapshots already on disk still "
            "answer other windows of the same spot."
        )

    requested_hours = int((end - start).total_seconds() // 3600) + 1
    provider_max = min(MAX_FORECAST_HOURS, provider.max_forecast_hours)
    horizon = min(provider_max, max(DEFAULT_FETCH_HORIZON, requested_hours))
    fetch_start = min(start, now_utc())
    fetch_end = max(end, fetch_start + timedelta(hours=horizon - 1))
    fetch_end = min(fetch_end, fetch_start + timedelta(hours=provider_max - 1))

    flight_key = cache_key(
        "forecast",
        provider.name,
        coord_key(lat, lng),
        source.strip().lower(),
        fetch_start,
        fetch_end,
    )

    async def fetch_and_store() -> tuple[Snapshot, int]:
        current = store.find(lat, lng, source, fetch_start, fetch_end, provider=provider.name)
        if (
            current is not None
            and not effective_refresh
            and current.age_hours() <= _snapshot_ttl_hours()
        ):
            return current, 0
        bundle = await provider.fetch_forecast(
            ForecastQuery(
                lat=lat,
                lng=lng,
                start=fetch_start,
                end=fetch_end,
                model=source,
            )
        )
        if not bundle.hours:
            raise ToolError(
                f"{provider.display_name} returned no forecast hours for that point between "
                f"{fetch_start.isoformat()} and {fetch_end.isoformat()}. "
                "Check that the coordinates are at sea."
            )
        snapshot = Snapshot(
            lat=lat,
            lng=lng,
            source=source,
            fetched_at=now_utc(),
            hours=bundle.hours,
            meta=bundle.meta,
            provider=provider.name,
            models=bundle.models,
            primary_model=bundle.primary_model,
        )
        store.save(snapshot)
        return snapshot, bundle.requests_used

    try:
        (snapshot, requests_used), is_leader = await SINGLE_FLIGHT.run(flight_key, fetch_and_store)
    except ProviderError:
        own = store.find(lat, lng, source, start, end, provider=provider.name)
        if own is not None and own.age_hours() <= SNAPSHOT_MAX_STALE_HOURS:
            return own, 0, True
        raise
    if not is_leader:
        return snapshot, 0, False
    return snapshot, requests_used, False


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
    profile_id: ProfileArg = None,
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
    name, latitude, longitude, resolved = _location(spot, lat, lng, profile_id)
    tz = _resolve_tz(timezone, latitude, longitude)
    chosen_units = unit_system(units or get_default_units())
    chosen_source = source or get_default_source()
    start_dt, end_dt = _window(start, end, hours, tz)

    snapshot, requests_used, stale = await _point_snapshot(
        latitude, longitude, chosen_source, start_dt, end_dt, refresh=refresh
    )

    sampled = sample_hours(snapshot.hours, start_dt, end_dt, interval_hours)
    if not sampled:
        raise ToolError(
            "No forecast hours matched the requested window and interval; "
            "try interval_hours=1 or a wider window."
        )

    rows = [build_surf_hour(hour, units=chosen_units, tz=tz, spot=resolved) for _, hour in sampled]
    summary = summarise(rows, tz, chosen_units)
    models = snapshot.models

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
        "primary_model": snapshot.primary_model or "model_mean",
        "models": models,
        "data": _snapshot_block(snapshot, tz, requests_used=requests_used, stale=stale),
        "quota": _quota_info(),
        "summary": summary,
        "hours": strip_private(rows),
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
    profile_id: ProfileArg = None,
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
    lat, lng = _resolve_coords(lat, lng, profile_id)
    tz = _resolve_tz(timezone, lat, lng)
    chosen_units = unit_system(units or get_default_units())
    start_dt, end_dt = _window(start, end, hours, tz)

    provider = get_provider()
    _require_capability(provider, Capability.TIDE_EXTREMES, "tide extremes")

    tide_outcome = await _cached_tide_extremes(provider, lat, lng, start_dt, end_dt, datum)
    tide = tide_outcome.value

    extremes = []
    for entry in tide.extremes:
        if entry.time < start_dt or entry.time > end_dt:
            continue
        extremes.append(
            {
                "time": entry.time.isoformat(),
                "time_local": local_iso(entry.time, tz),
                "label": local_label(entry.time, tz),
                "type": entry.type,
                "height": convert_height(entry.height_m, chosen_units),
            }
        )

    station = tide.station.to_dict() if tide.station is not None else None

    result: dict[str, Any] = {
        "extremes": extremes,
        "basis": tide.basis,
        "window": {"start_local": local_iso(start_dt, tz), "end_local": local_iso(end_dt, tz)},
        "datum": datum,
        "units": _units_block(chosen_units),
        "timezone": str(tz),
        "station": station,
        "data": _cache_data_block(tide_outcome, tz),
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
    profile_id: ProfileArg = None,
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
    lat, lng = _resolve_coords(lat, lng, profile_id)
    tz = _resolve_tz(timezone, lat, lng)
    chosen_units = unit_system(units or get_default_units())
    start_dt, end_dt = _window(start, end, hours, tz)

    provider = get_provider()
    _require_capability(provider, Capability.SEA_LEVEL, "sea level")

    series_outcome = await _cached_sea_level(provider, lat, lng, start_dt, end_dt, datum)
    series = series_outcome.value

    levels: list[tuple[datetime, float]] = []
    for point in series.points:
        if point.height_m is not None:
            levels.append((point.time, point.height_m))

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
        "basis": series.basis,
        "window": {"start_local": local_iso(start_dt, tz), "end_local": local_iso(end_dt, tz)},
        "datum": datum,
        "units": _units_block(chosen_units),
        "timezone": str(tz),
        "station": series.station.to_dict() if series.station is not None else None,
        "data": _cache_data_block(series_outcome, tz),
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
    profile_id: ProfileArg = None,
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
    lat, lng = _resolve_coords(lat, lng, profile_id)
    tz = _resolve_tz(timezone, lat, lng)
    start_dt = parse_when(start, default=now_utc(), tz=tz)
    assert start_dt is not None
    first_date = start_dt.astimezone(tz).date()
    last_date = first_date + timedelta(days=max(1, days) - 1)
    query_start = start_of_local_day(first_date, tz)
    query_end = start_of_local_day(last_date + timedelta(days=1), tz)
    provider = get_provider()
    _require_capability(provider, Capability.ASTRONOMY, "astronomy")

    days_outcome = await _cached_astronomy(provider, lat, lng, query_start, query_end, str(tz))
    days = days_outcome.value
    rows = [astronomy_day_dict(day, tz) for day in days]

    return {
        "days": rows,
        "timezone": str(tz),
        "data": _cache_data_block(days_outcome, tz),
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
    profile_id: ProfileArg = None,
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
    lat, lng = _resolve_coords(lat, lng, profile_id)
    tz = _resolve_tz(timezone, lat, lng)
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
    provider = get_provider()
    _require_capability(provider, Capability.RAW_POINT, "raw point data")

    raw_data = await provider.fetch_raw_point(
        RawPointQuery(
            lat=lat,
            lng=lng,
            endpoint=endpoint,
            params=requested,
            start=start_dt,
            end=end_dt,
            model=chosen_source,
        )
    )

    if endpoint == "elevation":
        return {
            "endpoint": "elevation",
            "elevation": {
                "meters": raw_data.elevation_m,
                "note": "Negative values are below sea level (depth).",
                "dataset": raw_data.elevation_dataset,
                "distance_km": raw_data.elevation_distance_km,
            },
            "quota": _quota_info(),
        }

    raw_hours = raw_data.hours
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
    profile_id: ProfileArg = None,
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
    lat, lng = _resolve_coords(lat, lng, profile_id)
    provider = get_provider()
    _require_capability(provider, Capability.TIDE_STATIONS, "tide stations")

    box = bounding_box(lat, lng, radius_km)
    stations = []
    for entry in await provider.list_tide_stations(box):
        station_lat = entry.lat
        station_lng = entry.lng
        if station_lat is None or station_lng is None:
            continue
        distance = haversine_km(lat, lng, station_lat, station_lng)
        if distance > radius_km:
            continue
        stations.append(
            {
                "name": entry.name,
                "lat": station_lat,
                "lng": station_lng,
                "distance_km": round(distance, 1),
                "source": entry.source,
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
    profile_id: ProfileArg = None,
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
    lat, lng = _resolve_coords(lat, lng, profile_id)
    chosen_units = unit_system(units or get_default_units())
    provider = get_provider()
    _require_capability(provider, Capability.ELEVATION, "elevation")
    elevation = await provider.fetch_elevation(lat, lng)
    elevation_m = elevation.meters

    return {
        "elevation": {
            "value": convert_height(elevation_m, chosen_units),
            "unit": chosen_units.height,
            "meters": elevation_m,
            "meaning": "depth below sea level"
            if (elevation_m or 0) < 0
            else "height above sea level",
        },
        "dataset": elevation.dataset,
        "distance_km": elevation.distance_km,
        "quota": _quota_info(),
    }


@mcp.tool()
@_tool_errors
async def list_spots(profile_id: ProfileArg = None) -> dict[str, Any]:
    """List saved surf spots that can be used by name instead of lat/lng.

    Spots live in a JSON file (default ``./spots.json`` or
    ``~/.config/surf-pal/spots.json``) and can add a break's facing direction,
    ideal swell window and notes, which sharpens the surf score.

    Returns:
        A dict with `spots` (name, coordinates, facing, ideal ranges, notes),
        `file` (the path that was read) and a hint when nothing is configured.
    """
    path = spots_path(profile_id)
    try:
        spots = load_spots(path)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc

    unique = {id(spot): spot for spot in spots.values()}
    result: dict[str, Any] = {
        "file": str(path),
        "default": get_default_spot(profile_id),
        "default_source": _default_source(profile_id),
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
    profile_id: ProfileArg = None,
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
    path = spots_path(profile_id)
    first_spot = not load_spots(path)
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
    path = save_spot_to_file(spot, key, make_default=use_default, path=path)

    effective = get_default_spot(profile_id)
    result: dict[str, Any] = {
        "saved": True,
        "key": key,
        "spot": spot.to_dict(),
        "default": effective,
        "default_source": _default_source(profile_id),
        "file": str(path),
        "spots": sorted({saved.name for saved in load_spots(path).values()}),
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
    profile_id: ProfileArg = None,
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
    path = spots_path(profile_id)
    key, spot = resolve_spot_key(name, path)
    path = set_file_default(key, path)
    effective = get_default_spot(profile_id)
    result: dict[str, Any] = {
        "default": effective,
        "default_source": _default_source(profile_id),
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
    profile_id: ProfileArg = None,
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
    saved = _saved_match(query, profile_id)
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

    saved_spots = load_spots(spots_path(profile_id))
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
    profile_id: ProfileArg = None,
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

    elevation_block = None
    if include_elevation:
        provider = get_provider()
        _require_capability(provider, Capability.ELEVATION, "elevation")
        if provider.quota_exhausted:
            notes.append(f"{provider.display_name} quota is exhausted; skipped elevation.")
        else:
            fetched = await provider.fetch_elevation(lat, lng)
            elevation_m = fetched.meters
            if elevation_m is None:
                notes.append(f"{provider.display_name} returned no elevation for that point.")
            else:
                elevation_block = {
                    "value": convert_height(elevation_m, chosen_units),
                    "unit": chosen_units.height,
                    "meters": elevation_m,
                    "meaning": (
                        "depth below sea level" if elevation_m < 0 else "height above sea level"
                    ),
                }
                sources.append(f"{provider.name}:elevation")

    return {
        "lat": lat,
        "lng": lng,
        "nearby": place.to_dict() if place is not None else None,
        "orientation": orientation.to_dict() if orientation is not None else None,
        "elevation": elevation_block,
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
async def check_api_key(profile_id: ProfileArg = None) -> dict[str, Any]:
    """Verify the Stormglass API key and report today's quota usage.

    Cheap call (tide station list, no quota cost). Run it after configuring the
    server to confirm the key works.

    Returns:
        A dict with `ok`, `quota` (daily/used/remaining) and a short `message`.
    """
    result = await get_provider().check()
    return {
        "ok": result.ok,
        "quota": _quota_info(),
        "cost": result.cost,
        "message": result.message,
    }
