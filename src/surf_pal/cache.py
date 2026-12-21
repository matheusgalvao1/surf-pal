"""Persistent disk cache entries and single-flight coalescing.

Forecast snapshots keep their own store in :mod:`surf_pal.store`. This module
adds namespaced JSON caches for other resources (tides, sea level, astronomy,
OSM geocoding) and a small async coalescer so concurrent identical misses share
one upstream request.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .store import cache_dir
from .timeutil import parse_when

CACHE_VERSION = 1

TIDE_CACHE_TTL_HOURS = 3.0
TIDE_CACHE_MAX_STALE_HOURS = 48.0
SEA_LEVEL_CACHE_TTL_HOURS = 3.0
SEA_LEVEL_CACHE_MAX_STALE_HOURS = 48.0
ASTRONOMY_CACHE_TTL_HOURS = 24.0
ASTRONOMY_CACHE_MAX_STALE_HOURS = 168.0
OSM_CACHE_TTL_HOURS = 24.0
OSM_CACHE_MAX_STALE_HOURS = 168.0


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


class DiskCache:
    """One namespace of JSON cache entries under the user's cache directory."""

    def __init__(self, namespace: str, directory: Path | None = None) -> None:
        root = directory or cache_dir()
        self.namespace = namespace
        self.directory = root / namespace

    def path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / f"{digest}.json"

    def load(self, key: str) -> CacheEntry | None:
        path = self.path(key)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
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
        return CacheEntry(fetched_at=fetched_at, data=raw["data"])

    def save(self, key: str, data: Any, *, fetched_at: datetime | None = None) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.path(key)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        payload = {
            "version": CACHE_VERSION,
            "key": key,
            "fetched_at": (fetched_at or datetime.now(UTC)).astimezone(UTC).isoformat(),
            "data": data,
        }
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            tmp.unlink(missing_ok=True)


class Coalescer:
    """Share one in-flight coroutine result across concurrent callers for a key."""

    def __init__(self) -> None:
        self._inflight: dict[str, asyncio.Future[Any]] = {}

    async def run(self, key: str, factory: Callable[[], Awaitable[Any]]) -> tuple[Any, bool]:
        existing = self._inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing), False

        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._inflight[key] = future
        try:
            result = await factory()
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
                future.exception()  # mark retrieved; waiters still receive it
            if self._inflight.get(key) is future:
                self._inflight.pop(key, None)
            raise
        if not future.done():
            future.set_result(result)
        if self._inflight.get(key) is future:
            self._inflight.pop(key, None)
        return result, True


SINGLE_FLIGHT = Coalescer()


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
    """Return a fresh disk-cached value, else fetch once and cache it.

    On a fetch failure, a cached value no older than ``max_stale_hours`` is
    served instead. Concurrent misses for the same namespaced key share one
    fetch via the coalescer.
    """
    entry = store.load(key)
    if entry is not None and entry.age_hours() <= ttl_hours:
        try:
            return decode(entry.data)
        except (KeyError, TypeError, ValueError):
            pass

    async def produce() -> Any:
        again = store.load(key)
        if again is not None and again.age_hours() <= ttl_hours:
            try:
                return decode(again.data)
            except (KeyError, TypeError, ValueError):
                pass
        try:
            value = await fetch()
        except fallback_errors:
            stale = store.load(key)
            if stale is not None and stale.age_hours() <= max_stale_hours:
                try:
                    return decode(stale.data)
                except (KeyError, TypeError, ValueError):
                    pass
            raise
        with contextlib.suppress(TypeError, ValueError):
            store.save(key, encode(value))
        return value

    coalescer = flight or SINGLE_FLIGHT
    result, _ = await coalescer.run(f"{store.namespace}:{key}", produce)
    return result
