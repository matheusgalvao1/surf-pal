"""On-disk snapshots of canonical point forecasts.

Snapshots live as JSON files under the user cache directory, survive restarts,
and are pruned after a week. Files are keyed by provider, coordinates and model
selection; older schema versions are ignored rather than misread.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .providers.base import ForecastHour
from .timeutil import parse_when

SNAPSHOT_VERSION = 2
SNAPSHOT_TTL_HOURS = 3.0
SNAPSHOT_MAX_STALE_HOURS = 48.0
SNAPSHOT_KEEP_DAYS = 7
_UNSAFE = re.compile(r"[^a-z0-9]+")


def cache_dir() -> Path:
    """Where snapshots are stored.

    Order: ``SURF_PAL_CACHE_DIR``, then ``$XDG_CACHE_HOME/surf-pal``, then
    ``~/.cache/surf-pal``.
    """
    explicit = os.environ.get("SURF_PAL_CACHE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    root = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return root / "surf-pal"


def _slug(value: str) -> str:
    return _UNSAFE.sub("-", value.strip().lower()).strip("-") or "all"


@dataclass
class Snapshot:
    """A canonical forecast for one coordinate, provider and model selection."""

    lat: float
    lng: float
    source: str
    fetched_at: datetime
    hours: list[ForecastHour]
    meta: dict[str, Any]
    provider: str = "stormglass"
    models: list[str] = field(default_factory=list)
    primary_model: str | None = None

    @property
    def starts_at(self) -> datetime | None:
        return self.hours[0].time if self.hours else None

    @property
    def ends_at(self) -> datetime | None:
        return self.hours[-1].time if self.hours else None

    @property
    def span_hours(self) -> int:
        start, end = self.starts_at, self.ends_at
        if start is None or end is None:
            return 0
        return int(round((end - start).total_seconds() / 3600.0)) + 1

    def age_hours(self, *, now: datetime | None = None) -> float:
        current = now or datetime.now(UTC)
        return max(0.0, (current - self.fetched_at).total_seconds() / 3600.0)

    def covers(self, start: datetime, end: datetime) -> bool:
        """True when the stored hours span the requested window.

        Providers return whole hours inclusive, so an hour of slack keeps a
        window that ends at, say, 23:00 usable.
        """
        first, last = self.starts_at, self.ends_at
        if first is None or last is None:
            return False
        return first <= start + timedelta(hours=1) and last >= end - timedelta(hours=1)

    def to_json(self) -> dict[str, Any]:
        return {
            "version": SNAPSHOT_VERSION,
            "provider": self.provider,
            "lat": self.lat,
            "lng": self.lng,
            "source": self.source,
            "fetched_at": self.fetched_at.astimezone(UTC).isoformat(),
            "models": self.models,
            "primary_model": self.primary_model,
            "meta": self.meta,
            "hours": [hour.to_json() for hour in self.hours],
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Snapshot | None:
        if raw.get("version") != SNAPSHOT_VERSION:
            return None
        try:
            fetched_at = parse_when(raw.get("fetched_at"))
        except ValueError:
            return None
        raw_hours = raw.get("hours")
        if fetched_at is None or not isinstance(raw_hours, list) or not raw_hours:
            return None
        try:
            lat = float(raw["lat"])
            lng = float(raw["lng"])
        except (KeyError, TypeError, ValueError):
            return None
        hours = [hour for item in raw_hours if (hour := ForecastHour.from_json(item)) is not None]
        if not hours:
            return None
        meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        raw_models = raw.get("models")
        models = [str(model) for model in raw_models] if isinstance(raw_models, list) else []
        primary = raw.get("primary_model")
        return cls(
            lat=lat,
            lng=lng,
            source=str(raw.get("source") or "all"),
            fetched_at=fetched_at,
            hours=hours,
            meta=meta,
            provider=str(raw.get("provider") or "stormglass"),
            models=models,
            primary_model=primary if isinstance(primary, str) else None,
        )


class SnapshotStore:
    """Reads and writes snapshots under a directory (one file per point+provider+source)."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or cache_dir()

    def _stem(self, lat: float, lng: float) -> str:
        return f"point_{lat:.4f}_{lng:.4f}_"

    def _path(self, lat: float, lng: float, source: str, provider: str) -> Path:
        return self.directory / (f"{self._stem(lat, lng)}{_slug(provider)}_{_slug(source)}.json")

    def load(
        self, lat: float, lng: float, source: str, *, provider: str = "stormglass"
    ) -> Snapshot | None:
        path = self._path(lat, lng, source, provider)
        if not path.is_file():
            return None
        try:
            return Snapshot.from_json(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            return None

    def save(self, snapshot: Snapshot) -> None:
        path = self._path(snapshot.lat, snapshot.lng, snapshot.source, snapshot.provider)
        tmp = path.with_suffix(".tmp")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(snapshot.to_json()), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            tmp.unlink(missing_ok=True)
            return
        self.prune()

    def find(
        self,
        lat: float,
        lng: float,
        source: str | None,
        start: datetime,
        end: datetime,
        *,
        provider: str = "stormglass",
    ) -> Snapshot | None:
        """Newest snapshot covering the window, optionally from any dataset."""
        if source is None:
            prefix = f"{self._stem(lat, lng)}{_slug(provider)}_"
            candidates = (
                [
                    Snapshot.from_json(json.loads(path.read_text(encoding="utf-8")))
                    for path in self.directory.glob(f"{prefix}*.json")
                ]
                if self.directory.is_dir()
                else []
            )
        else:
            candidates = [self.load(lat, lng, source, provider=provider)]

        usable = [
            snapshot
            for snapshot in candidates
            if snapshot is not None
            and snapshot.provider == provider
            and snapshot.covers(start, end)
        ]
        if not usable:
            return None
        return max(usable, key=lambda snapshot: snapshot.fetched_at)

    def find_usable(
        self,
        lat: float,
        lng: float,
        source: str | None,
        start: datetime,
        end: datetime,
        *,
        max_age_hours: float,
        provider: str = "stormglass",
    ) -> Snapshot | None:
        snapshot = self.find(lat, lng, source, start, end, provider=provider)
        if snapshot is None or snapshot.age_hours() > max_age_hours:
            return None
        return snapshot

    def prune(self, keep_days: int = SNAPSHOT_KEEP_DAYS) -> None:
        if not self.directory.is_dir():
            return
        cutoff = datetime.now(UTC) - timedelta(days=keep_days)
        for path in self.directory.glob("point_*.json"):
            try:
                if datetime.fromtimestamp(path.stat().st_mtime, UTC) < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                continue
