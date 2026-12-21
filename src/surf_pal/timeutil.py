"""Time parsing and window helpers.

The Stormglass API is UTC-only, agents think in local wall-clock time, so every
tool converts once, at the edge.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_RELATIVE = re.compile(r"^\+(?P<amount>\d+)\s*(?P<unit>[hdwm])$", re.IGNORECASE)


def now_utc() -> datetime:
    """Current UTC time rounded down to the hour, like Stormglass data."""
    return datetime.now(UTC).replace(minute=0, second=0, microsecond=0)


def _local_roundtrip(candidate: datetime, zone: ZoneInfo) -> datetime:
    return candidate.astimezone(UTC).astimezone(zone).replace(tzinfo=None)


def _localize_naive(local: datetime, zone: ZoneInfo) -> datetime:
    """Interpret a naive local wall time; reject DST gaps and ambiguous times.

    Naive input that falls in a spring-forward gap does not exist, and one in a
    fall-back overlap maps to two instants. Both need an explicit UTC offset (or
    Z) rather than a silent guess.
    """
    first = local.replace(tzinfo=zone, fold=0)
    second = local.replace(tzinfo=zone, fold=1)
    first_ok = _local_roundtrip(first, zone) == local
    second_ok = _local_roundtrip(second, zone) == local
    if not first_ok and not second_ok:
        raise ValueError(
            f"Local time {local.isoformat()} does not exist in {zone} because of a DST "
            "transition; include an explicit UTC offset or Z."
        )
    if first_ok and second_ok and first.utcoffset() != second.utcoffset():
        raise ValueError(
            f"Local time {local.isoformat()} is ambiguous in {zone} because of a DST "
            "transition; include an explicit UTC offset or Z."
        )
    chosen = first if first_ok else second
    return chosen.astimezone(UTC)


def _start_of_local_day(day: date, zone: ZoneInfo) -> datetime:
    local = datetime.combine(day, time.min)
    first = local.replace(tzinfo=zone, fold=0)
    second = local.replace(tzinfo=zone, fold=1)
    candidates: list[datetime] = []
    for candidate in (first, second):
        if _local_roundtrip(candidate, zone) == local:
            candidates.append(candidate.astimezone(UTC))
    if candidates:
        return min(candidates)
    # A DST jump can skip midnight; use the first valid wall time on that date.
    for minutes in range(15, 24 * 60, 15):
        probe = local + timedelta(minutes=minutes)
        candidate = probe.replace(tzinfo=zone, fold=0)
        if _local_roundtrip(candidate, zone) == probe:
            return candidate.astimezone(UTC)
    return _localize_naive(datetime.combine(day, time(12)), zone)


def add_calendar_days(moment: datetime, days: int, zone: ZoneInfo) -> datetime:
    """Add calendar days in ``zone`` keeping local wall time (DST-aware)."""
    local = moment.astimezone(zone).replace(tzinfo=None)
    target = local + timedelta(days=days)
    return _localize_naive(target, zone)


def parse_when(
    value: str | datetime | None,
    *,
    default: datetime | None = None,
    tz: ZoneInfo | None = None,
) -> datetime | None:
    """Parse an ISO-8601 timestamp, ``now``, ``today``, ``tomorrow`` or a ``+3d`` offset.

    Naive timestamps are interpreted in ``tz`` (UTC when omitted). Returns
    ``default`` when value is empty. Relative minutes/hours add in UTC; days and
    weeks advance the local calendar wall time. Naive times in a DST gap or
    overlap raise ``ValueError`` and require an explicit UTC offset.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    zone = tz or UTC
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(UTC)
        return _localize_naive(value, zone)

    text = value.strip()
    lowered = text.lower()
    base_utc = now_utc()
    local_now = base_utc.astimezone(zone)
    if lowered == "now":
        return base_utc
    if lowered == "today":
        return _start_of_local_day(local_now.date(), zone)
    if lowered == "tomorrow":
        return _start_of_local_day(local_now.date() + timedelta(days=1), zone)

    relative = _RELATIVE.match(text)
    if relative:
        amount = int(relative.group("amount"))
        unit = relative.group("unit").lower()
        if unit == "m":
            return (base_utc + timedelta(minutes=amount)).astimezone(UTC)
        if unit == "h":
            return (base_utc + timedelta(hours=amount)).astimezone(UTC)
        days = amount * (7 if unit == "w" else 1)
        local_wall = local_now.replace(tzinfo=None) + timedelta(days=days)
        return _localize_naive(local_wall, zone)

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"Could not parse time '{value}'. Use ISO-8601 (2026-12-08T06:00), "
            "'now', 'today', 'tomorrow', or an offset like '+36h' or '+3d'."
        ) from None
    if parsed.tzinfo is not None:
        return parsed.astimezone(UTC)
    return _localize_naive(parsed, zone)


def api_timestamp(moment: datetime) -> str:
    """Format for the Stormglass ``start``/``end`` query parameters."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def local(moment: datetime, tz: ZoneInfo) -> datetime:
    return moment.astimezone(tz)


def local_iso(moment: datetime, tz: ZoneInfo) -> str:
    """ISO timestamp with the UTC offset, e.g. ``2026-12-08T06:00:00-03:00``."""
    return local(moment, tz).isoformat(timespec="minutes")


def local_label(moment: datetime, tz: ZoneInfo) -> str:
    """Short human label: ``Tue 08 Dec 06:00``."""
    return local(moment, tz).strftime("%a %d %b %H:%M")


def local_date(moment: datetime, tz: ZoneInfo) -> str:
    return local(moment, tz).date().isoformat()


def day_name(moment: datetime, tz: ZoneInfo) -> str:
    return local(moment, tz).strftime("%a %d %b")


def clamp_window(
    start: datetime,
    end: datetime | None,
    hours: int,
    max_hours: int,
) -> tuple[datetime, datetime]:
    """Resolve the requested window, capping how much data a tool returns."""
    max_hours = max(1, max_hours)
    if end is None:
        span = min(max(1, hours), max_hours)
        return start, start + timedelta(hours=span)
    if end <= start:
        raise ValueError("'end' must be after 'start'.")
    if end - start > timedelta(hours=max_hours):
        return start, start + timedelta(hours=max_hours)
    return start, end


def resolve_timezone(name: str | None) -> ZoneInfo:
    if not name or not name.strip():
        return ZoneInfo("UTC")
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(
            f"Unknown timezone '{name}'. Use an IANA name such as "
            "'America/Sao_Paulo', 'Europe/Lisbon' or 'UTC'."
        ) from None


_finder: Any = None


@lru_cache(maxsize=512)
def timezone_for_coords(lat: float, lng: float) -> ZoneInfo | None:
    """Offline IANA timezone at a coordinate, or None when it cannot be resolved."""
    global _finder
    try:
        from timezonefinder import TimezoneFinder
    except ImportError:  # pragma: no cover - dependency is declared
        return None
    if _finder is None:
        _finder = TimezoneFinder()
    try:
        name = _finder.timezone_at_land(lat=lat, lng=lng)
    except (TypeError, ValueError):
        return None
    if not name:
        return None
    try:
        return resolve_timezone(str(name))
    except ValueError:
        return None
