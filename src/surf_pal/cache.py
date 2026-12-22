"""Persistent disk cache entries, single-flight coalescing and call budgets.

Forecast snapshots keep their own store in :mod:`surf_pal.store`. This module
adds namespaced JSON caches for other resources (tides, sea level, astronomy,
OSM geocoding), a small async coalescer so concurrent identical misses share one
upstream request, and the persistent daily Open-Meteo call budget.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .providers.base import ProviderQuotaError
from .store import cache_dir
from .timeutil import parse_when

CACHE_VERSION = 1
DEFAULT_CACHE_MAX_ENTRIES = 500
DEFAULT_CACHE_MAX_BYTES = 10 * 1024 * 1024

TIDE_CACHE_TTL_HOURS = 3.0
TIDE_CACHE_MAX_STALE_HOURS = 48.0
SEA_LEVEL_CACHE_TTL_HOURS = 3.0
SEA_LEVEL_CACHE_MAX_STALE_HOURS = 48.0
ASTRONOMY_CACHE_TTL_HOURS = 24.0
ASTRONOMY_CACHE_MAX_STALE_HOURS = 168.0
OSM_CACHE_TTL_HOURS = 24.0
OSM_CACHE_MAX_STALE_HOURS = 168.0

BUDGET_FILE_NAME = "openmeteo_budget.sqlite3"


def normalized_coord(value: float) -> str:
    """Coordinate component rounded to 4 decimals (~11 m), with -0 normalized."""
    rounded = round(float(value), 4)
    if rounded == 0:
        rounded = 0.0
    return f"{rounded:.4f}"


def coord_key(lat: float, lng: float) -> str:
    return f"{normalized_coord(lat)},{normalized_coord(lng)}"


def cache_key(*parts: object) -> str:
    """Join normalized key parts into one stable cache/single-flight key."""
    normalized: list[str] = []
    for part in parts:
        if isinstance(part, datetime):
            normalized.append(part.astimezone(UTC).isoformat())
        elif isinstance(part, bool):
            normalized.append("true" if part else "false")
        elif isinstance(part, float):
            normalized.append(f"{part:g}")
        else:
            normalized.append(str(part))
    return "|".join(normalized)


@dataclass(frozen=True)
class CacheEntry:
    fetched_at: datetime
    data: Any

    def age_hours(self, *, now: datetime | None = None) -> float:
        current = now or datetime.now(UTC)
        return max(0.0, (current - self.fetched_at).total_seconds() / 3600.0)


@dataclass(frozen=True)
class CachedValue:
    value: Any
    fetched_at: datetime
    stale: bool = False
    cached: bool = False


class DiskCache:
    """One namespace of JSON cache entries under the user's cache directory."""

    def __init__(
        self,
        namespace: str,
        directory: Path | None = None,
        *,
        stale_hours: float | None = None,
        max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
        max_bytes: int = DEFAULT_CACHE_MAX_BYTES,
    ) -> None:
        root = directory or cache_dir()
        self.namespace = namespace
        self.directory = root / namespace
        self.stale_hours = stale_hours
        self.max_entries = max(1, max_entries)
        self.max_bytes = max(1, max_bytes)

    def path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / f"{digest}.json"

    def load(self, key: str) -> CacheEntry | None:
        path = self.path(key)
        try:
            if not path.is_file():
                return None
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
            return None
        fetched_raw = raw.get("fetched_at")
        try:
            fetched_at = parse_when(fetched_raw if isinstance(fetched_raw, str) else None)
        except ValueError:
            return None
        if fetched_at is None or "data" not in raw:
            return None
        entry = CacheEntry(fetched_at=fetched_at, data=raw["data"])
        if self.stale_hours is not None and entry.age_hours() > self.stale_hours:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            return None
        return entry

    def save(self, key: str, data: Any, *, fetched_at: datetime | None = None) -> None:
        path = self.path(key)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        moment = (fetched_at or datetime.now(UTC)).astimezone(UTC)
        payload = {
            "version": CACHE_VERSION,
            "fetched_at": moment.isoformat(),
            "data": data,
        }
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except (OSError, TypeError, ValueError):
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            return
        self.prune()

    def prune(self) -> None:
        """Best-effort prune past stale horizon and enforce entry/byte caps."""
        try:
            files = list(self.directory.glob("*.json"))
        except OSError:
            return
        now_ts = datetime.now(UTC).timestamp()
        stale_seconds = None if self.stale_hours is None else self.stale_hours * 3600.0
        kept: list[tuple[float, int, Path]] = []
        for path in files:
            try:
                stat = path.stat()
            except OSError:
                continue
            age_ts = stat.st_mtime
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                fetched_raw = raw.get("fetched_at") if isinstance(raw, dict) else None
                if isinstance(fetched_raw, str):
                    fetched = parse_when(fetched_raw)
                    if fetched is not None:
                        age_ts = fetched.timestamp()
            except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
                pass
            if stale_seconds is not None and now_ts - age_ts > stale_seconds:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
                continue
            kept.append((stat.st_mtime, stat.st_size, path))
        kept.sort(key=lambda item: item[0], reverse=True)
        total_bytes = 0
        for index, (_, size, path) in enumerate(kept):
            total_bytes += size
            if index >= self.max_entries or total_bytes > self.max_bytes:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)


class Coalescer:
    """Share one independent in-flight task result across concurrent callers."""

    def __init__(self) -> None:
        self._inflight: dict[str, asyncio.Task[Any]] = {}

    async def run(self, key: str, factory: Callable[[], Awaitable[Any]]) -> tuple[Any, bool]:
        existing = self._inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing), False

        task = asyncio.create_task(factory())
        self._inflight[key] = task

        def _cleanup(done: asyncio.Task[Any]) -> None:
            if self._inflight.get(key) is done:
                self._inflight.pop(key, None)
            if not done.cancelled():
                with contextlib.suppress(BaseException):
                    done.exception()

        task.add_done_callback(_cleanup)
        result = await asyncio.shield(task)
        return result, True


SINGLE_FLIGHT = Coalescer()


async def cached_call_with_meta(
    store: DiskCache,
    key: str,
    *,
    ttl_hours: float,
    max_stale_hours: float,
    fetch: Callable[[], Awaitable[Any]],
    encode: Callable[[Any], Any] = lambda value: value,
    decode: Callable[[Any], Any] = lambda value: value,
    fallback_errors: tuple[type[BaseException], ...] = (Exception,),
    flight: Coalescer | None = None,
) -> CachedValue:
    """Return a fresh cached value or fetch once, carrying age/stale metadata."""
    entry = store.load(key)
    if entry is not None and entry.age_hours() <= ttl_hours:
        try:
            return CachedValue(
                value=decode(entry.data),
                fetched_at=entry.fetched_at,
                stale=False,
                cached=True,
            )
        except (KeyError, TypeError, ValueError):
            pass

    async def produce() -> CachedValue:
        again = store.load(key)
        if again is not None and again.age_hours() <= ttl_hours:
            try:
                return CachedValue(
                    value=decode(again.data),
                    fetched_at=again.fetched_at,
                    stale=False,
                    cached=True,
                )
            except (KeyError, TypeError, ValueError):
                pass
        try:
            value = await fetch()
        except fallback_errors:
            stale = store.load(key)
            if stale is not None and stale.age_hours() <= max_stale_hours:
                try:
                    return CachedValue(
                        value=decode(stale.data),
                        fetched_at=stale.fetched_at,
                        stale=True,
                        cached=True,
                    )
                except (KeyError, TypeError, ValueError):
                    pass
            raise
        fetched_at = datetime.now(UTC)
        with contextlib.suppress(TypeError, ValueError):
            store.save(key, encode(value), fetched_at=fetched_at)
        return CachedValue(value=value, fetched_at=fetched_at, stale=False, cached=False)

    coalescer = flight or SINGLE_FLIGHT
    result, _ = await coalescer.run(f"{store.namespace}:{key}", produce)
    return result


async def cached_call(
    store: DiskCache,
    key: str,
    *,
    ttl_hours: float,
    max_stale_hours: float,
    fetch: Callable[[], Awaitable[Any]],
    encode: Callable[[Any], Any] = lambda value: value,
    decode: Callable[[Any], Any] = lambda value: value,
    fallback_errors: tuple[type[BaseException], ...] = (Exception,),
    flight: Coalescer | None = None,
) -> Any:
    """Compatibility wrapper returning only the cached/fetched value."""
    result = await cached_call_with_meta(
        store,
        key,
        ttl_hours=ttl_hours,
        max_stale_hours=max_stale_hours,
        fetch=fetch,
        encode=encode,
        decode=decode,
        fallback_errors=fallback_errors,
        flight=flight,
    )
    return result.value


class DailyCallBudget:
    """Persistent UTC-day call budget stored transactionally in SQLite."""

    def __init__(
        self,
        limit: int,
        path: Path | None = None,
        *,
        today: Callable[[], date] | None = None,
    ) -> None:
        self.limit = max(0, int(limit))
        self.path = path or (cache_dir() / BUDGET_FILE_NAME)
        self._today = today or (lambda: datetime.now(UTC).date())

    def used(self) -> int:
        today = self._today().isoformat()
        try:
            conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
        except sqlite3.Error:
            return 0
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
            row = conn.execute("SELECT used FROM budget WHERE day = ?", (today,)).fetchone()
            return int(row[0]) if row is not None else 0
        except sqlite3.Error:
            return 0
        finally:
            conn.close()

    def reserve(self, units: int = 1) -> int:
        if self.limit <= 0:
            return 0
        cost = max(1, int(units))
        conn: sqlite3.Connection | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("BEGIN IMMEDIATE")
            # Sample the UTC day only after the write transaction is held.
            today = self._today().isoformat()
            conn.execute(
                "CREATE TABLE IF NOT EXISTS budget (day TEXT PRIMARY KEY, used INTEGER NOT NULL)"
            )
            row = conn.execute("SELECT used FROM budget WHERE day = ?", (today,)).fetchone()
            used = int(row[0]) if row is not None else 0
            if used + cost > self.limit:
                conn.execute("ROLLBACK")
                raise ProviderQuotaError(
                    f"Open-Meteo daily call budget exhausted ({used}/{self.limit} units "
                    f"for {today} UTC). Resets at 00:00 UTC; cached results remain available."
                )
            new_used = used + cost
            conn.execute(
                "INSERT INTO budget(day, used) VALUES(?, ?) "
                "ON CONFLICT(day) DO UPDATE SET used = excluded.used",
                (today, new_used),
            )
            conn.execute("DELETE FROM budget WHERE day <> ?", (today,))
            conn.execute("COMMIT")
            return new_used
        except ProviderQuotaError:
            raise
        except (sqlite3.Error, OSError) as exc:
            if conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
            raise ProviderQuotaError(
                f"Could not persist Open-Meteo daily call budget: {exc}"
            ) from exc
        finally:
            if conn is not None:
                conn.close()
