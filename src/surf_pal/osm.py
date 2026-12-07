"""OpenStreetMap helpers: place search and shoreline orientation.

Deliberately keyless: Nominatim for geocoding, Overpass for coastline geometry with
the OSM map API as a fallback. Every request carries an identifying User-Agent and
the client never exceeds one request per second, per the Nominatim usage policy.

Nothing here is authoritative. `shoreline_orientation` returns a confidence and the
caller is expected to treat the result as a proposal, not a fact.
"""

from __future__ import annotations

import asyncio
import math
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

import httpx2 as httpx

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


@dataclass
class Coastline:
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = field(default_factory=list)
    source: str = ""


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
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._last_call = 0.0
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
        async with self._lock:
            wait = self.min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One HTTP call, paced to the Nominatim/OSM rate limit."""
        await self._throttle()
        return await self._client().request(method, url, **kwargs)

    async def _cached(self, key: str, fetch: Any) -> Any:
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        value = await fetch()
        self._cache[key] = (time.monotonic() + self.cache_ttl, value)
        return value

    async def search(self, query: str, *, limit: int = 5) -> list[Place]:
        """Find places by name, ranked so beaches and exact names come first.

        Nominatim usually answers a bare place name with the administrative
        neighbourhood rather than the beach ("Mariscal" is a district; "Praia do
        Mariscal" is the sand). When the first answer contains no beach, the query
        is retried with a beach word and the results are merged.
        """
        results = await self._search_once(query, limit)
        if not any(place.kind.endswith("beach") for place in results):
            for word in ("beach", "praia"):
                results.extend(await self._search_once(f"{query} {word}", limit))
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

        async def fetch() -> list[Place]:
            try:
                response = await self._request("GET", geocoder_url(), params=params)
            except httpx.HTTPError as exc:
                raise OsmError(f"Geocoder unreachable: {exc}") from exc
            if response.status_code != 200:
                raise OsmError(f"Geocoder returned HTTP {response.status_code}.")
            try:
                payload = response.json()
            except ValueError as exc:
                raise OsmError("Geocoder returned a non-JSON response.") from exc
            if not isinstance(payload, list):
                return []
            return [place for item in payload if (place := _place_from(item)) is not None]

        key = "search:" + query.strip().lower() + ":" + str(limit)
        return await self._cached(key, fetch)

    async def reverse(self, lat: float, lng: float) -> Place | None:
        """Nearest named natural feature (beach, bay, ...) to a coordinate.

        Nominatim's default reverse result is often a street, which is not what a
        surfer means by "the beach". ``layer=natural`` restricts the lookup to
        natural features, and the unrestricted answer is the fallback for points
        where that finds nothing.
        """
        base = {"lat": lat, "lon": lng, "format": "jsonv2", "addressdetails": 1, "zoom": 16}

        async def fetch() -> Place | None:
            for extra in ({"layer": "natural"}, {}):
                try:
                    response = await self._request(
                        "GET", geocoder_url() + "/reverse", params={**base, **extra}
                    )
                except httpx.HTTPError as exc:
                    raise OsmError(f"Geocoder unreachable: {exc}") from exc
                if response.status_code != 200:
                    continue
                try:
                    payload = response.json()
                except ValueError:
                    continue
                if not isinstance(payload, dict) or payload.get("error"):
                    continue
                place = _place_from(payload)
                if place is not None and place.name:
                    return place
            return None

        key = f"reverse:{lat:.3f},{lng:.3f}"
        return await self._cached(key, fetch)

    async def coastline(self, lat: float, lng: float, *, radius_m: int = 3000) -> Coastline:
        """Coastline segments around a point; Overpass first, then the OSM map API."""

        async def fetch() -> Coastline:
            try:
                return await self._coastline_overpass(lat, lng, radius_m)
            except OsmError:
                return await self._coastline_map_api(lat, lng, radius_m)

        key = f"coast:{lat:.3f},{lng:.3f}:{radius_m}"
        return await self._cached(key, fetch)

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
