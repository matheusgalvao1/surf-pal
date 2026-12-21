"""Tests for the keyless OSM helpers (no network)."""

from __future__ import annotations

import asyncio
import time

import httpx2 as httpx
import pytest

from surf_pal.osm import (
    Coastline,
    OsmClient,
    OsmError,
    normalize_place,
    shoreline_orientation,
)

NOMINATIM_RESPONSE = [
    {
        "lat": "-27.1360",
        "lon": "-48.5100",
        "display_name": "Bombinhas, Santa Catarina, Brasil",
        "name": "Bombinhas",
        "class": "boundary",
        "type": "administrative",
        "importance": 0.55,
        "address": {"municipality": "Bombinhas", "state": "Santa Catarina", "country": "Brasil"},
    },
    {
        "lat": "-27.1580",
        "lon": "-48.4920",
        "display_name": "Praia do Mariscal, Bombinhas, Santa Catarina, Brasil",
        "name": "Praia do Mariscal",
        "class": "natural",
        "type": "beach",
        "importance": 0.31,
        "address": {"city": "Bombinhas", "state": "Santa Catarina", "country": "Brasil"},
    },
]


def _client(handler: object) -> OsmClient:
    return OsmClient(transport=httpx.MockTransport(handler), min_interval=0.0, cache_ttl=0)


def test_normalize_place_strips_accents_and_generic_words() -> None:
    assert normalize_place("Praia do Mariscal") == "mariscal"
    assert normalize_place("  PRAIA DA ITAÚNA ") == "itauna"
    assert normalize_place("Mariscal, Bombinhas") == "mariscal bombinhas"
    assert normalize_place("") == ""


def _straight_coast(segments: int = 10, lng: float = -48.49) -> Coastline:
    """A due-north coastline (way direction 0 deg -> seaward 90 deg)."""
    points = [(-27.18 + index * 0.001, lng) for index in range(segments + 1)]
    return Coastline(segments=list(zip(points, points[1:], strict=False)), source="test")


def test_orientation_of_an_east_facing_coast() -> None:
    orientation = shoreline_orientation(_straight_coast(), -27.17, -48.50)
    assert orientation.facing_degrees == 90
    assert orientation.offshore_wind_from == 270
    assert orientation.confidence == "high"
    assert orientation.segment_count == 10
    assert orientation.spread_degrees == 0


def test_orientation_is_unknown_without_segments() -> None:
    orientation = shoreline_orientation(Coastline(segments=[]), -27.17, -48.50)
    assert orientation.facing_degrees is None
    assert orientation.confidence is None
    assert orientation.to_dict()["facing_degrees"] is None


def test_orientation_prefers_the_nearby_shore_over_a_curving_bay() -> None:
    """A bay that bends away must not drag the facing direction with it."""
    # East-facing shore right next to the point.
    near = [(-27.181 + index * 0.0005, -48.49) for index in range(8)]
    # Far shore turning south, still inside the search radius.
    far_points = [(-27.158, -48.490 + index * 0.0006) for index in range(6)]
    segments = list(zip(near, near[1:], strict=False)) + list(
        zip(far_points, far_points[1:], strict=False)
    )
    orientation = shoreline_orientation(
        Coastline(segments=segments, source="test"), -27.175, -48.495
    )
    assert orientation.facing_degrees is not None
    assert abs(orientation.facing_degrees - 90) <= 15
    assert orientation.confidence in {"medium", "high"}


def test_orientation_ignores_a_far_away_coast() -> None:
    coastline = _straight_coast(segments=3, lng=-48.40)  # ~9 km away
    orientation = shoreline_orientation(coastline, -27.17, -48.50, radius_km=2.0)
    assert orientation.facing_degrees is None


def test_orientation_confidence_drops_on_a_noisy_shore() -> None:
    points = []
    for index in range(11):
        jitter = 0.0012 if index % 2 else -0.0012
        points.append((-27.18 + index * 0.001, -48.49 + jitter))
    coastline = Coastline(segments=list(zip(points, points[1:], strict=False)), source="test")
    orientation = shoreline_orientation(coastline, -27.17, -48.50)
    assert orientation.facing_degrees is not None
    assert orientation.confidence in {"low", "medium"}
    assert orientation.spread_degrees is not None and orientation.spread_degrees > 25


async def test_search_ranks_the_beach_first() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert "surf-pal" in request.headers["user-agent"]
        return httpx.Response(200, json=NOMINATIM_RESPONSE)

    places = await _client(handler).search("Mariscal, Bombinhas", limit=5)
    assert places
    assert places[0].name == "Praia do Mariscal"
    assert places[0].kind == "natural:beach"
    assert places[0].region == "Bombinhas, Santa Catarina, Brasil"


async def test_search_retries_with_a_beach_word_when_only_a_locality_matches() -> None:
    """A bare place name often resolves to the neighbourhood, not the sand."""
    queries: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["q"]
        queries.append(query)
        if "beach" in query or "praia" in query:
            return httpx.Response(200, json=[NOMINATIM_RESPONSE[1]])
        return httpx.Response(
            200,
            json=[
                {
                    "lat": "-27.1733",
                    "lon": "-48.5064",
                    "display_name": "Mariscal, Bombinhas, Santa Catarina, Brasil",
                    "name": "Mariscal",
                    "class": "boundary",
                    "type": "administrative",
                    "importance": 0.14,
                    "address": {"municipality": "Bombinhas", "state": "Santa Catarina"},
                }
            ],
        )

    places = await _client(handler).search("Mariscal, Bombinhas", limit=5)
    assert places[0].name == "Praia do Mariscal"
    assert places[0].kind == "natural:beach"
    assert len(queries) == 2
    assert "beach" in queries[1]


async def test_search_does_not_retry_when_a_beach_is_found() -> None:
    queries: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["q"])
        return httpx.Response(200, json=[NOMINATIM_RESPONSE[1]])

    places = await _client(handler).search("Praia do Mariscal, Bombinhas", limit=5)
    assert places[0].name == "Praia do Mariscal"
    assert len(queries) == 1


async def test_search_surfaces_http_errors() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="busy")

    with pytest.raises(OsmError, match="HTTP 503"):
        await _client(handler).search("Mariscal")


async def test_reverse_returns_the_nearest_named_place() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/reverse")
        return httpx.Response(200, json=NOMINATIM_RESPONSE[1])

    place = await _client(handler).reverse(-27.16, -48.492)
    assert place is not None
    assert place.name == "Praia do Mariscal"


async def test_reverse_prefers_a_natural_feature() -> None:
    seen: list[dict[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append(params)
        if params.get("layer") == "natural":
            return httpx.Response(200, json=NOMINATIM_RESPONSE[1])
        return httpx.Response(200, json={**NOMINATIM_RESPONSE[0], "name": "Avenida Aroeira"})

    place = await _client(handler).reverse(-27.16, -48.492)
    assert place is not None
    assert place.name == "Praia do Mariscal"
    assert seen[0].get("layer") == "natural"
    assert len(seen) == 1


async def test_reverse_falls_back_when_no_natural_feature() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("layer") == "natural":
            return httpx.Response(200, json={"error": "Unable to geocode"})
        return httpx.Response(200, json={**NOMINATIM_RESPONSE[0], "name": "Bombinhas"})

    place = await _client(handler).reverse(-27.13, -48.51)
    assert place is not None
    assert place.name == "Bombinhas"


async def test_reverse_without_a_match_returns_none() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": "Unable to geocode"})

    assert await _client(handler).reverse(0.0, 0.0) is None


async def test_coastline_prefers_overpass() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(
            200,
            json={
                "elements": [
                    {
                        "type": "way",
                        "geometry": [
                            {"lat": -27.17, "lon": -48.49},
                            {"lat": -27.16, "lon": -48.49},
                        ],
                    }
                ]
            },
        )

    coastline = await _client(handler).coastline(-27.16, -48.492)
    assert coastline.source == "osm:overpass"
    assert len(coastline.segments) == 1


async def test_coastline_falls_back_to_the_map_api() -> None:
    xml = """<?xml version="1.0"?><osm version="0.6">
      <node id="1" lat="-27.17" lon="-48.49"/>
      <node id="2" lat="-27.16" lon="-48.49"/>
      <way id="9"><nd ref="1"/><nd ref="2"/><tag k="natural" v="coastline"/></way>
    </osm>"""

    async def handler(request: httpx.Request) -> httpx.Response:
        if "overpass" in str(request.url):
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, content=xml.encode())

    coastline = await _client(handler).coastline(-27.16, -48.492)
    assert coastline.source == "osm:map-api"
    assert len(coastline.segments) == 1


async def test_coastline_skips_a_busy_overpass_mirror() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if "overpass" in str(request.url):
            return httpx.Response(
                200, text="<html>too many requests</html>", headers={"content-type": "text/html"}
            )
        xml = (
            "<?xml version='1.0'?><osm version='0.6'>"
            "<node id='1' lat='-27.17' lon='-48.49'/>"
            "<node id='2' lat='-27.16' lon='-48.49'/>"
            "<way id='9'><nd ref='1'/><nd ref='2'/>"
            "<tag k='natural' v='coastline'/></way></osm>"
        )
        return httpx.Response(200, content=xml.encode())

    coastline = await _client(handler).coastline(-27.16, -48.492)
    assert coastline.source == "osm:map-api"
    assert len(coastline.segments) == 1


async def test_coastline_parses_the_map_api_json_format() -> None:
    payload = {
        "version": "0.6",
        "elements": [
            {"type": "node", "id": 1, "lat": -27.17, "lon": -48.49},
            {"type": "node", "id": 2, "lat": -27.16, "lon": -48.49},
            {
                "type": "way",
                "id": 9,
                "nodes": [1, 2],
                "tags": {"natural": "coastline"},
            },
        ],
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if "overpass" in str(request.url):
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, json=payload)

    coastline = await _client(handler).coastline(-27.16, -48.492)
    assert coastline.source == "osm:map-api"
    assert len(coastline.segments) == 1


async def test_coastline_raises_when_both_sources_fail() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="down")

    with pytest.raises(OsmError):
        await _client(handler).coastline(-27.16, -48.492)


async def test_contact_email_is_used_in_user_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURF_PAL_CONTACT_EMAIL", "surfer@example.com")
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, json=NOMINATIM_RESPONSE)

    client = OsmClient(transport=httpx.MockTransport(handler), min_interval=0.0, cache_ttl=0)
    await client.search("Mariscal")
    assert seen
    assert "surf-pal" in seen[0]
    assert "surfer@example.com" in seen[0]


async def test_global_throttle_paces_requests_across_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("surf_pal.osm._LAST_REQUEST_AT", 0.0)
    timestamps: list[float] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        timestamps.append(time.monotonic())
        return httpx.Response(200, json=[NOMINATIM_RESPONSE[1]])

    first = OsmClient(transport=httpx.MockTransport(handler), min_interval=0.04, cache_ttl=0)
    second = OsmClient(transport=httpx.MockTransport(handler), min_interval=0.04, cache_ttl=0)
    await asyncio.gather(
        first.search("First Beach", limit=1),
        second.search("Second Beach", limit=1),
    )
    assert len(timestamps) == 2
    assert timestamps[1] - timestamps[0] >= 0.03
