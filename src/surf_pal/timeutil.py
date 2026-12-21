"""Time parsing and window helpers.

The Stormglass API is UTC-only, agents think in local wall-clock time, so every
tool converts once, at the edge.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_RELATIVE = re.compile(r"^\+(?P<amount>\d+)\s*(?P<unit>[hdwm])$", re.IGNORECASE)
_UNITS = {"h": "hours", "d": "days", "w": "weeks", "m": "minutes"}


def now_utc() -> datetime:
    """Current UTC time rounded down to the hour, like Stormglass data."""
    return datetime.now(UTC).replace(minute=0, second=0, microsecond=0)


def parse_when(
    value: str | datetime | None,
    *,
    default: datetime | None = None,
    tz: ZoneInfo | None = None,
) -> datetime | None:
    """Parse an ISO-8601 timestamp, ``now``, ``today``, ``tomorrow`` or a ``+3d`` offset.

    Naive timestamps are interpreted in ``tz`` (UTC when omitted). Returns
    ``default`` when value is empty.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=tz or UTC)

    text = value.strip()
    lowered = text.lower()
    zone = tz or UTC
    base = now_utc().astimezone(zone)
    if lowered == "now":
        return base.astimezone(UTC)
    if lowered == "today":
        return base.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    if lowered == "tomorrow":
        return (
            base.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        ).astimezone(UTC)

    relative = _RELATIVE.match(text)
    if relative:
        amount = int(relative.group("amount"))
        return (base + timedelta(**{_UNITS[relative.group("unit").lower()]: amount})).astimezone(
            UTC
        )

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"Could not parse time '{value}'. Use ISO-8601 (2026-12-08T06:00), "
            "'now', 'today', 'tomorrow', or an offset like '+36h' or '+3d'."
        ) from None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=zone).astimezone(UTC)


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
        name = _finder.timezone_at(lat=lat, lng=lng)
    except (TypeError, ValueError):
        return None
    if not name:
        return None
    try:
        return resolve_timezone(str(name))
    except ValueError:
        return None
