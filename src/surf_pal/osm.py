"""OpenStreetMap helpers: place search and shoreline orientation.

Deliberately keyless: Nominatim for geocoding, Overpass for coastline geometry with
the OSM map API as a fallback. Every request carries an identifying User-Agent and
the client never exceeds one request per second, per the Nominatim usage policy.

Nothing here is authoritative. `shoreline_orientation` returns a confidence and the
caller is expected to treat the result as a proposal, not a fact.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import time
import unicodedata
import weakref
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx2 as httpx

from .cache import (
    OSM_CACHE_MAX_STALE_HOURS,
    OSM_CACHE_TTL_HOURS,
    DiskCache,
    cache_key,
    cached_call_with_meta,
    coord_key,
)
from .config import contact_email, geocoder_url
from .geo import haversine_km
from .units import angle_difference

#: Tried in order. Public Overpass instances are frequently busy, so the list is a
#: fallback chain rather than a single URL.
OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
OSM_MAP_URL = "https://api.openstreetmap.org/api/0.6/map"
PROJECT_URL = "https://github.com/matheusgalvao1/surf-pal"

#: Places that a surfer is likely to mean when they name a break.
_BEACH_TYPES = {"beach", "beach_resort"}
_PLACE_CLASSES = {"natural", "leisure", "place", "boundary", "amenity"}

#: One global Nominatim/OSM pacing state per process (one request per second).
_THROTTLE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_LAST_REQUEST_AT = 0.0


def _throttle_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _THROTTLE_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _THROTTLE_LOCKS[loop] = lock
    return lock


class OsmError(Exception):
    """Nominatim/Overpass/OSM could not answer."""


@dataclass(frozen=True)
class Place:
    """A geocoding candidate."""

    name: str
    lat: float
    lng: float
    kind: str = ""
    region: str | None = None
    country: str | None = None
    full_name: str | None = None
    source: str = "nominatim"
    importance: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "lat": self.lat,
            "lng": self.lng,
            "kind": self.kind or None,
            "region": self.region,
            "country": self.country,
            "source": self.source,
        }

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "lat": self.lat,
            "lng": self.lng,
            "kind": self.kind,
            "region": self.region,
            "country": self.country,
            "full_name": self.full_name,
            "source": self.source,
            "importance": self.importance,
        }

    @classmethod
    def from_json(cls, raw: Any) -> Place | None:
        if not isinstance(raw, dict):
            return None
        try:
            lat = float(raw["lat"])
            lng = float(raw["lng"])
        except (KeyError, TypeError, ValueError):
            return None
        importance = raw.get("importance")
        return cls(
            name=str(raw.get("name") or "Unnamed"),
            lat=lat,
            lng=lng,
            kind=str(raw.get("kind") or ""),
            region=raw.get("region") if isinstance(raw.get("region"), str) else None,
            country=raw.get("country") if isinstance(raw.get("country"), str) else None,
            full_name=raw.get("full_name") if isinstance(raw.get("full_name"), str) else None,
            source=str(raw.get("source") or "nominatim"),
            importance=float(importance)
            if isinstance(importance, (int, float)) and not isinstance(importance, bool)
            else None,
        )


@dataclass
class Coastline:
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = field(default_factory=list)
    source: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "segments": [[[start[0], start[1]], [end[0], end[1]]] for start, end in self.segments],
            "source": self.source,
        }

    @classmethod
    def from_json(cls, raw: Any) -> Coastline:
        if not isinstance(raw, dict):
            return cls()
        segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
        raw_segments = raw.get("segments")
        if isinstance(raw_segments, list):
            for item in raw_segments:
                try:
                    start, end = item
                    segments.append(
                        ((float(start[0]), float(start[1])), (float(end[0]), float(end[1])))
                    )
                except (TypeError, ValueError, IndexError):
                    continue
        source = raw.get("source")
        return cls(segments=segments, source=source if isinstance(source, str) else "")


@dataclass(frozen=True)
class Orientation:
    """A proposed seaward facing, with the evidence behind it."""

    facing_degrees: int | None
    offshore_wind_from: int | None
    confidence: str | None
    distance_km: float | None
    span_km: float
    segment_count: int
    spread_degrees: float | None
    source: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "facing_degrees": self.facing_degrees,
            "suggested_offshore_wind_from": self.offshore_wind_from,
            "confidence": self.confidence,
            "evidence": {
                "coastline_source": self.source,
                "segments": self.segment_count,
                "span_km": round(self.span_km, 1),
                "nearest_km": self.distance_km,
                "spread_degrees": self.spread_degrees,
            },
        }


def normalize_place(text: str) -> str:
    """Lowercase, strip accents and noise so 'Praia do Mariscal' matches 'mariscal'."""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(char for char in decomposed if not unicodedata.combining(char))
    cleaned = "".join(char if char.isalnum() else " " for char in ascii_text.lower())
    words = [
        word for word in cleaned.split() if word not in {"praia", "do", "da", "de", "dos", "das"}
    ]
    return " ".join(words)


def bearing(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Initial bearing from ``a`` to ``b`` in degrees."""
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    delta_lng = math.radians(b[1] - a[1])
    y = math.sin(delta_lng) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(delta_lng)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def shoreline_orientation(
    coastline: Coastline,
    lat: float,
    lng: float,
    *,
    radius_km: float = 2.0,
) -> Orientation:
    """Length- and proximity-weighted seaward normal of the coast around a point.

    Weighting by proximity keeps a bay that curves away from blurring the
    direction the break itself faces.

    OSM draws coastlines with land on the left and water on the right, so the
    seaward side is 90 degrees clockwise from the way direction.
    """
    point = (lat, lng)
    seaward: list[float] = []
    weights: list[float] = []
    span_km = 0.0
    nearest: float | None = None
    sigma_km = max(radius_km / 3.0, 0.05)

    for start, end in coastline.segments:
        mid = ((start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0)
        distance = haversine_km(point[0], point[1], mid[0], mid[1])
        length = haversine_km(start[0], start[1], end[0], end[1])
        if distance > radius_km or length < 0.005:
            continue
        seaward.append((bearing(start, end) + 90.0) % 360.0)
        weights.append(length * math.exp(-((distance / sigma_km) ** 2)))
        span_km += length
        nearest = distance if nearest is None else min(nearest, distance)

    if not seaward:
        return Orientation(None, None, None, None, 0.0, 0, None, None)

    total = sum(weights)
    sx = sum(
        weight * math.sin(math.radians(direction))
        for direction, weight in zip(seaward, weights, strict=True)
    )
    sy = sum(
        weight * math.cos(math.radians(direction))
        for direction, weight in zip(seaward, weights, strict=True)
    )
    mean = math.degrees(math.atan2(sx, sy)) % 360.0
    spread = (
        sum(
            weight * angle_difference(direction, mean)
            for direction, weight in zip(seaward, weights, strict=True)
        )
        / total
    )

    count = len(seaward)
    if count >= 8 and spread <= 25 and nearest is not None and nearest <= 1.5:
        confidence = "high"
    elif count >= 3 and spread <= 45 and nearest is not None and nearest <= 2.5:
        confidence = "medium"
    else:
        confidence = "low"

    facing = round(mean) % 360
    return Orientation(
        facing_degrees=facing,
        offshore_wind_from=(facing + 180) % 360,
        confidence=confidence,
        distance_km=round(nearest, 1) if nearest is not None else None,
        span_km=span_km,
        segment_count=count,
        spread_degrees=round(spread),
        source=coastline.source or None,
    )


class OsmClient:
    """Small async client for the keyless OSM services we rely on."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        user_agent: str | None = None,
        min_interval: float = 1.0,
        cache_ttl: float = 24 * 3600,
        max_cache_entries: int = 128,
    ) -> None:
        contact = contact_email()
        agent = user_agent or f"surf-pal/0.1 (+{PROJECT_URL}"
        if contact:
            agent += f"; {contact}"
        if not agent.endswith(")"):
            agent += ")"
        self.user_agent = agent
        self.min_interval = min_interval
        self.cache_ttl = cache_ttl
        self.max_cache_entries = max(1, max_cache_entries)
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._disk = DiskCache("osm", stale_hours=OSM_CACHE_MAX_STALE_HOURS)
        self._cache: dict[str, tuple[float, Any]] = {}

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            # No global Accept header: the OSM map API returns JSON instead of the
            # XML we parse when it sees ``Accept: application/json``.
            self._http = httpx.AsyncClient(
                headers={"User-Agent": self.user_agent},
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=True,
                transport=self._transport,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _throttle(self) -> None:
        global _LAST_REQUEST_AT
        async with _throttle_lock():
            wait = self.min_interval - (time.monotonic() - _LAST_REQUEST_AT)
            if wait > 0:
                await asyncio.sleep(wait)
            _LAST_REQUEST_AT = time.monotonic()

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One HTTP call, paced to the Nominatim/OSM rate limit."""
        await self._throttle()
        return await self._client().request(method, url, **kwargs)

    async def _cached(
        self,
        key: str,
        fetch: Any,
        *,
        encode: Any = lambda value: value,
        decode: Any = lambda value: value,
    ) -> Any:
        now_mono = time.monotonic()
        hit = self._cache.get(key)
        if hit is not None:
            if hit[0] > now_mono:
                return hit[1]
            self._cache.pop(key, None)
        outcome = await cached_call_with_meta(
            self._disk,
            key,
            ttl_hours=OSM_CACHE_TTL_HOURS,
            max_stale_hours=OSM_CACHE_MAX_STALE_HOURS,
            fetch=fetch,
            encode=encode,
            decode=decode,
            fallback_errors=(OsmError,),
        )
        if self.cache_ttl > 0 and not outcome.stale:
            age_seconds = max(0.0, (datetime.now(UTC) - outcome.fetched_at).total_seconds())
            window = min(float(self.cache_ttl), OSM_CACHE_TTL_HOURS * 3600.0)
            remaining = window - age_seconds
            if remaining > 0:
                self._remember(key, outcome.value, remaining)
            else:
                self._cache.pop(key, None)
        elif outcome.stale:
            # Do not promote a stale disk fallback into a fresh in-memory entry.
            self._cache.pop(key, None)
        return outcome.value

    def _remember(self, key: str, value: Any, ttl_seconds: float) -> None:
        now_mono = time.monotonic()
        self._cache[key] = (now_mono + ttl_seconds, value)
        for expired in [k for k, (expiry, _) in self._cache.items() if expiry <= now_mono]:
            self._cache.pop(expired, None)
        while len(self._cache) > self.max_cache_entries:
            self._cache.pop(next(iter(self._cache)), None)

    async def search(self, query: str, *, limit: int = 5) -> list[Place]:
        """Find places by name, ranked so beaches and exact names come first.

        Nominatim usually answers a bare place name with the administrative
        neighbourhood rather than the beach ("Mariscal" is a district; "Praia do
        Mariscal" is the sand). When the first answer contains no beach, the query
        is retried with a beach word and the results are merged.
        """
        results = list(await self._search_once(query, limit))
        if not any(place.kind.endswith("beach") for place in results):
            for word in ("beach", "praia"):
                try:
                    extra = await self._search_once(f"{query} {word}", limit)
                except OsmError:
                    if results:
                        break
                    raise
                results.extend(list(extra))
                if any(place.kind.endswith("beach") for place in results):
                    break

        return _rank(_dedupe(results), query)[:limit]

    async def _search_once(self, query: str, limit: int) -> list[Place]:
        params = {
            "q": query,
            "format": "jsonv2",
            "addressdetails": 1,
            "limit": max(limit * 3, 6),
        }

        url = geocoder_url()

        async def fetch() -> list[Place]:
            try:
                response = await self._request("GET", url, params=params)
            except httpx.HTTPError as exc:
                raise OsmError(f"Geocoder unreachable: {exc}") from exc
            if response.status_code != 200:
                raise OsmError(f"Geocoder returned HTTP {response.status_code}.")
            try:
                payload = response.json()
            except ValueError as exc:
                raise OsmError("Geocoder returned a non-JSON response.") from exc
            if not isinstance(payload, list):
                raise OsmError("Geocoder returned an unexpected response.")
            return [place for item in payload if (place := _place_from(item)) is not None]

        normalized = " ".join(query.strip().lower().split())
        query_digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        key = cache_key("search", url, query_digest, limit)
        return await self._cached(
            key,
            fetch,
            encode=lambda places: [place.to_json() for place in places],
            decode=_decode_places,
        )

    async def reverse(self, lat: float, lng: float) -> Place | None:
        """Nearest named natural feature (beach, bay, ...) to a coordinate.

        Nominatim's default reverse result is often a street, which is not what a
        surfer means by "the beach". ``layer=natural`` restricts the lookup to
        natural features, and the unrestricted answer is the fallback for points
        where that finds nothing.
        """
        base = {"lat": lat, "lon": lng, "format": "jsonv2", "addressdetails": 1, "zoom": 16}
        url = geocoder_url() + "/reverse"

        async def fetch() -> Place | None:
            last_error: OsmError | None = None
            for extra in ({"layer": "natural"}, {}):
                try:
                    response = await self._request("GET", url, params={**base, **extra})
                except httpx.HTTPError as exc:
                    raise OsmError(f"Geocoder unreachable: {exc}") from exc
                if response.status_code != 200:
                    last_error = OsmError(f"Geocoder returned HTTP {response.status_code}.")
                    continue
                try:
                    payload = response.json()
                except ValueError:
                    last_error = OsmError("Geocoder returned a non-JSON response.")
                    continue
                if not isinstance(payload, dict):
                    last_error = OsmError("Geocoder returned an unexpected response.")
                    continue
                if payload.get("error"):
                    continue
                place = _place_from(payload)
                if place is not None and place.name:
                    return place
            if last_error is not None:
                raise last_error
            return None

        key = cache_key("reverse", url, coord_key(lat, lng))
        return await self._cached(
            key,
            fetch,
            encode=lambda place: None if place is None else place.to_json(),
            decode=_decode_place,
        )

    async def coastline(self, lat: float, lng: float, *, radius_m: int = 3000) -> Coastline:
        """Coastline segments around a point; Overpass first, then the OSM map API."""

        async def fetch() -> Coastline:
            try:
                return await self._coastline_overpass(lat, lng, radius_m)
            except OsmError:
                return await self._coastline_map_api(lat, lng, radius_m)

        key = cache_key("coastline", OSM_MAP_URL, coord_key(lat, lng), radius_m)
        return await self._cached(
            key,
            fetch,
            encode=lambda coastline: coastline.to_json(),
            decode=_decode_coastline,
        )

    async def _coastline_overpass(self, lat: float, lng: float, radius_m: int) -> Coastline:
        query = (
            f"[out:json][timeout:25];"
            f'way(around:{radius_m},{lat},{lng})["natural"="coastline"];'
            "out geom;"
        )
        last_error: Exception | None = None
        for endpoint in OVERPASS_ENDPOINTS:
            try:
                response = await self._request(
                    "POST", endpoint, content=query, headers={"Accept": "application/json"}
                )
                if response.status_code != 200:
                    last_error = OsmError(
                        f"Overpass {endpoint} returned HTTP {response.status_code}"
                    )
                    continue
                if "json" not in response.headers.get("content-type", ""):
                    # Busy mirrors answer 200 with an HTML notice instead of data.
                    last_error = OsmError(f"Overpass {endpoint} did not return JSON.")
                    continue
                payload = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                continue

            segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
            for element in payload.get("elements", []) if isinstance(payload, dict) else []:
                geometry = element.get("geometry") or []
                points = [(float(g["lat"]), float(g["lon"])) for g in geometry if "lat" in g]
                segments.extend(zip(points, points[1:], strict=False))
            if segments:
                return Coastline(segments=segments, source="osm:overpass")
            last_error = OsmError("Overpass returned no coastline near that point.")
        raise OsmError(str(last_error or "Overpass is unavailable."))

    async def _coastline_map_api(self, lat: float, lng: float, radius_m: int) -> Coastline:
        # A whole map tile is heavy (MBs); a box barely wider than the search
        # radius is enough for the facing estimate and much cheaper to parse.
        delta = min(radius_m / 111_000.0, 0.02)
        bbox = f"{lng - delta:.5f},{lat - delta:.5f},{lng + delta:.5f},{lat + delta:.5f}"
        try:
            response = await self._request(
                "GET", OSM_MAP_URL, params={"bbox": bbox}, headers={"Accept": "application/xml"}
            )
        except httpx.HTTPError as exc:
            raise OsmError(f"OSM map API unreachable: {exc}") from exc
        if response.status_code != 200:
            raise OsmError(f"OSM map API returned HTTP {response.status_code}.")

        if "json" in response.headers.get("content-type", ""):
            return _coastline_from_osm_json(response)

        try:
            root = ET.fromstring(response.content)
        except ET.ParseError as exc:
            raise OsmError("OSM map API returned malformed XML.") from exc

        nodes = {
            node.get("id"): (float(node.get("lat")), float(node.get("lon")))
            for node in root.findall("node")
            if node.get("id") and node.get("lat") and node.get("lon")
        }
        segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for way in root.findall("way"):
            tags = {tag.get("k"): tag.get("v") for tag in way.findall("tag")}
            if tags.get("natural") != "coastline":
                continue
            points = [nodes[ref.get("ref")] for ref in way.findall("nd") if ref.get("ref") in nodes]
            segments.extend(zip(points, points[1:], strict=False))
        if not segments:
            raise OsmError("No coastline found near that point.")
        return Coastline(segments=segments, source="osm:map-api")


def _coastline_from_osm_json(response: Any) -> Coastline:
    """Parse the OSM API's JSON map format, used when XML is not negotiated."""
    try:
        payload = response.json()
    except ValueError as exc:
        raise OsmError("OSM map API returned malformed JSON.") from exc
    elements = payload.get("elements", []) if isinstance(payload, dict) else []
    nodes = {
        element.get("id"): (float(element["lat"]), float(element["lon"]))
        for element in elements
        if element.get("type") == "node" and "lat" in element and "lon" in element
    }
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for element in elements:
        if element.get("type") != "way":
            continue
        tags = element.get("tags") or {}
        if tags.get("natural") != "coastline":
            continue
        points = [nodes[ref] for ref in element.get("nodes", []) if ref in nodes]
        segments.extend(zip(points, points[1:], strict=False))
    if not segments:
        raise OsmError("No coastline found near that point.")
    return Coastline(segments=segments, source="osm:map-api")


def _decode_places(data: Any) -> list[Place]:
    if not isinstance(data, list):
        raise ValueError("Invalid cached place list.")
    places: list[Place] = []
    for item in data:
        place = Place.from_json(item)
        if place is None:
            raise ValueError("Invalid cached place.")
        places.append(place)
    return places


def _decode_place(data: Any) -> Place | None:
    if data is None:
        return None
    place = Place.from_json(data)
    if place is None:
        raise ValueError("Invalid cached place.")
    return place


def _decode_coastline(data: Any) -> Coastline:
    if not isinstance(data, dict):
        raise ValueError("Invalid cached coastline.")
    return Coastline.from_json(data)


def _place_from(item: dict[str, Any]) -> Place | None:
    if not isinstance(item, dict):
        return None
    try:
        lat = float(item["lat"])
        lng = float(item["lon"])
    except (KeyError, TypeError, ValueError):
        return None

    display = str(item.get("display_name") or "").strip()
    address = item.get("address") if isinstance(item.get("address"), dict) else {}
    name = str(item.get("name") or display.split(",")[0] or "Unnamed").strip()
    region_parts = [
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("municipality")
        or address.get("county"),
        address.get("state"),
        address.get("country"),
    ]
    region = ", ".join(dict.fromkeys(part for part in region_parts if part))
    kind = ":".join(filter(None, (str(item.get("class") or ""), str(item.get("type") or ""))))

    importance = item.get("importance")
    return Place(
        name=name,
        lat=lat,
        lng=lng,
        kind=kind,
        region=region or None,
        country=address.get("country"),
        full_name=display or None,
        importance=float(importance) if isinstance(importance, (int, float)) else None,
    )


def _dedupe(places: list[Place]) -> list[Place]:
    """Drop duplicates that appear in both the original and augmented queries."""
    seen: set[tuple[float, float]] = set()
    unique: list[Place] = []
    for place in places:
        key = (round(place.lat, 4), round(place.lng, 4))
        if key in seen:
            continue
        seen.add(key)
        unique.append(place)
    return unique


def _rank(places: list[Place], query: str) -> list[Place]:
    """Exact name matches and beaches first, then by Nominatim importance."""
    wanted = normalize_place(query)

    def score(place: Place) -> tuple[float, float]:
        name = normalize_place(place.name)
        total = 0.0
        if name == wanted:
            total += 3.0
        elif wanted and (wanted in name or name in wanted):
            total += 1.5
        if any(kind in place.kind for kind in _BEACH_TYPES):
            total += 2.0
        if place.kind.split(":")[0] in _PLACE_CLASSES:
            total += 0.5
        return (total, place.importance or 0.0)

    return sorted(places, key=score, reverse=True)
