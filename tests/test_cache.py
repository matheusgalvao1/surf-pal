"""Persistent resource caching, single-flight coalescing and refresh guarding."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from fake_provider import FakeProvider

import surf_pal.server as server
from surf_pal.cache import (
    ASTRONOMY_CACHE_TTL_HOURS,
    SEA_LEVEL_CACHE_TTL_HOURS,
    TIDE_CACHE_TTL_HOURS,
    DiskCache,
    cache_key,
    cached_call,
    cached_call_with_meta,
    coord_key,
)
from surf_pal.config import geocoder_url
from surf_pal.osm import OsmClient
from surf_pal.providers.base import ProviderQuotaError, ProviderRequestError
from surf_pal.providers.openmeteo import OpenMeteoClient, OpenMeteoProvider
from surf_pal.store import Snapshot, SnapshotStore, cache_dir

FIXTURES = Path(__file__).parent / "fixtures" / "providers" / "openmeteo"

SURF_CALL = {
    "lat": -22.97,
    "lng": -43.03,
    "start": "2026-12-08T00:00",
    "end": "2026-12-08T06:00",
    "interval_hours": 1,
    "timezone": "UTC",
    "units": "metric",
}


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _openmeteo_provider(handler: Any) -> OpenMeteoProvider:
    return OpenMeteoProvider(
        OpenMeteoClient(
            transport=httpx.MockTransport(handler),
            cache_ttl=0,
            backoff_seconds=0,
            cooldown_seconds=0,
        )
    )


def _resource_handler(requests: list[httpx.Request]) -> Any:
    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/marine"):
            return httpx.Response(200, json=_fixture("sea_level"))
        if request.url.path.endswith("/forecast"):
            return httpx.Response(200, json=_fixture("astronomy"))
        return httpx.Response(404, json={"error": True, "reason": "unexpected"})

    return handler


async def test_resource_caches_survive_fresh_provider_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []
    handler = _resource_handler(requests)
    monkeypatch.setattr(server, "_provider", _openmeteo_provider(handler))

    call_args = {
        "lat": -22.97,
        "lng": -43.03,
        "start": "2026-12-08T00:00",
        "end": "2026-12-08T03:00",
        "timezone": "UTC",
        "units": "metric",
    }
    first = await server.mcp.call_tool("tide_sea_level", call_args)
    assert first.structured_content is not None
    assert len(requests) == 1

    astro_args = {
        "lat": -22.97,
        "lng": -43.03,
        "start": "2026-12-08T00:00",
        "days": 1,
        "timezone": "UTC",
    }
    astro = await server.mcp.call_tool("astronomy", astro_args)
    assert astro.structured_content is not None
    assert len(requests) == 2

    extremes_args = {
        "lat": -22.97,
        "lng": -43.03,
        "start": "2026-12-08T00:00",
        "end": "2026-12-08T05:00",
        "timezone": "UTC",
        "units": "metric",
    }
    extremes = await server.mcp.call_tool("tide_extremes", extremes_args)
    assert extremes.structured_content is not None
    assert len(requests) == 3

    namespaces = {path.name for path in cache_dir().iterdir() if path.is_dir()}
    assert {"tide_sea_level", "astronomy", "tide_extremes"} <= namespaces

    # A brand-new provider/client instance still reads the same disk entries.
    fresh_provider = _openmeteo_provider(_resource_handler(requests))
    monkeypatch.setattr(server, "_provider", fresh_provider)
    second_sea = await server.mcp.call_tool("tide_sea_level", call_args)
    second_astro = await server.mcp.call_tool("astronomy", astro_args)
    second_extremes = await server.mcp.call_tool("tide_extremes", extremes_args)
    assert len(requests) == 3
    for first_result, second_result in (
        (first, second_sea),
        (astro, second_astro),
        (extremes, second_extremes),
    ):
        first_payload = first_result.structured_content
        second_payload = second_result.structured_content
        assert first_payload is not None and second_payload is not None
        assert {k: v for k, v in first_payload.items() if k != "data"} == {
            k: v for k, v in second_payload.items() if k != "data"
        }
        assert first_payload["data"]["cached"] is False
        assert first_payload["data"]["stale"] is False
        assert second_payload["data"]["cached"] is True
        assert second_payload["data"]["stale"] is False
        assert "age_minutes" in second_payload["data"]
        assert "fetched_at_local" in second_payload["data"]


async def test_resource_cache_serves_stale_when_provider_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []
    monkeypatch.setattr(server, "_provider", _openmeteo_provider(_resource_handler(requests)))
    args = {
        "lat": -22.97,
        "lng": -43.03,
        "start": "2026-12-08T00:00",
        "end": "2026-12-08T03:00",
        "timezone": "UTC",
        "units": "metric",
    }
    first = await server.mcp.call_tool("tide_sea_level", args)
    assert first.structured_content is not None
    assert len(requests) == 1

    monkeypatch.setattr(server, "SEA_LEVEL_CACHE_TTL_HOURS", 0.0)

    # A 429 failure is absorbed by the stale disk entry instead of surfacing.
    async def rate_limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, headers={"Retry-After": "0"}, json={"error": True, "reason": "limit"}
        )

    monkeypatch.setattr(server, "_provider", _openmeteo_provider(rate_limited))
    second = await server.mcp.call_tool("tide_sea_level", args)
    first_payload = first.structured_content
    second_payload = second.structured_content
    assert first_payload is not None and second_payload is not None
    assert {k: v for k, v in first_payload.items() if k != "data"} == {
        k: v for k, v in second_payload.items() if k != "data"
    }
    assert second_payload["data"]["stale"] is True
    assert second_payload["data"]["cached"] is True
    assert first_payload["data"]["stale"] is False


async def test_forecast_single_flight_shares_one_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = FakeProvider()
    calls = 0
    original = provider.fetch_forecast

    async def slow_fetch(query: Any) -> Any:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return await original(query)

    provider.fetch_forecast = slow_fetch  # type: ignore[method-assign]
    monkeypatch.setattr(server, "_provider", provider)

    first, second = await asyncio.gather(
        server.mcp.call_tool("surf_forecast", SURF_CALL),
        server.mcp.call_tool("surf_forecast", SURF_CALL),
    )
    first_payload, second_payload = first.structured_content, second.structured_content
    assert first_payload is not None and second_payload is not None
    assert calls == 1
    assert len(provider.calls) == 1
    used = sorted([first_payload["data"]["requests_used"], second_payload["data"]["requests_used"]])
    assert used == [0, 1]


async def test_resource_single_flight_shares_one_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeProvider()
    calls = 0
    original = provider.fetch_sea_level

    async def slow_fetch(query: Any) -> Any:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return await original(query)

    provider.fetch_sea_level = slow_fetch  # type: ignore[method-assign]
    monkeypatch.setattr(server, "_provider", provider)

    args = {
        "lat": -22.97,
        "lng": -43.03,
        "start": "2026-12-08T00:00",
        "end": "2026-12-08T02:00",
        "timezone": "UTC",
    }
    first, second = await asyncio.gather(
        server.mcp.call_tool("tide_sea_level", args),
        server.mcp.call_tool("tide_sea_level", args),
    )
    assert calls == 1
    assert first.structured_content == second.structured_content


async def test_geocode_single_flight_shares_one_request() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(
            200,
            json=[
                {
                    "lat": "-27.158",
                    "lon": "-48.492",
                    "display_name": "Praia do Mariscal, Bombinhas",
                    "name": "Praia do Mariscal",
                    "class": "natural",
                    "type": "beach",
                    "importance": 0.31,
                    "address": {"city": "Bombinhas", "state": "Santa Catarina"},
                }
            ],
        )

    client = OsmClient(transport=httpx.MockTransport(handler), min_interval=0.0, cache_ttl=0)
    first, second = await asyncio.gather(
        client.search("Mariscal"),
        client.search("Mariscal"),
    )
    assert calls == 1
    assert first[0].name == second[0].name == "Praia do Mariscal"


async def test_geocode_cache_persists_and_serves_stale() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json=[
                {
                    "lat": "-27.158",
                    "lon": "-48.492",
                    "display_name": "Praia do Mariscal, Bombinhas",
                    "name": "Praia do Mariscal",
                    "class": "natural",
                    "type": "beach",
                    "importance": 0.31,
                    "address": {"city": "Bombinhas", "state": "Santa Catarina"},
                }
            ],
        )

    client = OsmClient(transport=httpx.MockTransport(handler), min_interval=0.0, cache_ttl=0)
    places = await client.search("Mariscal")
    assert [place.name for place in places] == ["Praia do Mariscal"]
    assert calls == 1

    async def forbidden(request: httpx.Request) -> httpx.Response:
        raise AssertionError("disk cache should answer")

    fresh = OsmClient(transport=httpx.MockTransport(forbidden), min_interval=0.0, cache_ttl=0)
    cached = await fresh.search("Mariscal")
    assert [place.name for place in cached] == ["Praia do Mariscal"]
    assert cached[0].importance == 0.31

    # Age the on-disk entry beyond fresh TTL but inside stale window.
    cache_files = list((cache_dir() / "osm").glob("*.json"))
    assert cache_files
    for path in cache_files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["fetched_at"] = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
        path.write_text(json.dumps(payload), encoding="utf-8")

    async def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    stale_client = OsmClient(transport=httpx.MockTransport(down), min_interval=0.0, cache_ttl=0)
    stale = await stale_client.search("Mariscal")
    assert [place.name for place in stale] == ["Praia do Mariscal"]


async def test_disk_cache_entry_roundtrip_and_corruption(tmp_path: Path) -> None:
    store = DiskCache("sample", directory=tmp_path)
    key = cache_key("k", coord_key(-22.97001, -43.03001))
    store.save(key, {"value": 1})
    entry = store.load(key)
    assert entry is not None
    assert entry.data == {"value": 1}
    assert entry.age_hours() < 0.01
    store.path(key).write_text("{not-json", encoding="utf-8")
    assert store.load(key) is None

    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        return "fresh"

    first = await cached_call(store, "x", ttl_hours=1, max_stale_hours=2, fetch=factory)
    second = await cached_call(store, "x", ttl_hours=1, max_stale_hours=2, fetch=factory)
    assert first == second == "fresh"
    assert calls == 1


async def test_cached_call_stale_fallback() -> None:
    store = DiskCache("stale-test")
    store.save("k", {"v": 1}, fetched_at=datetime.now(UTC) - timedelta(hours=5))

    async def fail() -> Any:
        raise ProviderQuotaError("429")

    result = await cached_call(
        store,
        "k",
        ttl_hours=1,
        max_stale_hours=48,
        fetch=fail,
        fallback_errors=(ProviderQuotaError,),
    )
    assert result == {"v": 1}
    assert TIDE_CACHE_TTL_HOURS > 0
    assert SEA_LEVEL_CACHE_TTL_HOURS > 0
    assert ASTRONOMY_CACHE_TTL_HOURS > 0


async def test_refresh_can_be_disabled_by_host(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = FakeProvider()
    monkeypatch.setattr(server, "_provider", provider)

    first = await server.mcp.call_tool("surf_forecast", SURF_CALL)
    assert first.structured_content is not None
    assert first.structured_content["data"]["requests_used"] == 1
    assert len(provider.calls) == 1

    monkeypatch.setenv("SURF_PAL_ALLOW_REFRESH", "0")
    second = await server.mcp.call_tool("surf_forecast", {**SURF_CALL, "refresh": True})
    payload = second.structured_content
    assert payload is not None
    assert payload["data"]["cached"] is True
    assert payload["data"]["requests_used"] == 0
    assert len(provider.calls) == 1

    # Without a fresh snapshot, refresh=true still behaves as a normal fetch.
    other = {**SURF_CALL, "lat": -27.158, "lng": -48.492, "refresh": True}
    third = await server.mcp.call_tool("surf_forecast", other)
    assert third.structured_content is not None
    assert third.structured_content["data"]["requests_used"] == 1
    assert len(provider.calls) == 2


async def test_forecast_single_flight_applies_stale_fallback_per_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeProvider(errors={"fetch_forecast": ProviderRequestError("upstream down")})
    calls = 0
    original = provider.fetch_forecast

    async def slow_fetch(query: Any) -> Any:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return await original(query)

    provider.fetch_forecast = slow_fetch  # type: ignore[method-assign]
    monkeypatch.setattr(server, "_provider", provider)

    hours = [
        hour for hour in FakeProvider().hours if hour.time <= datetime(2026, 12, 8, 6, tzinfo=UTC)
    ]
    snapshot = Snapshot(
        lat=-27.158,
        lng=-48.492,
        source="all",
        fetched_at=datetime.now(UTC) - timedelta(hours=4),
        hours=hours,
        meta={},
        provider="fake",
        models=["sg"],
        primary_model="sg",
    )
    SnapshotStore().save(snapshot)

    covered = {
        "lat": -27.158,
        "lng": -48.492,
        "start": "2026-12-08T00:00",
        "end": "2026-12-08T05:00",
        "timezone": "UTC",
    }
    uncovered = {**covered, "end": "2026-12-08T12:00"}
    results = await asyncio.gather(
        server.mcp.call_tool("surf_forecast", uncovered),
        server.mcp.call_tool("surf_forecast", covered),
        return_exceptions=True,
    )
    uncovered_result, covered_result = results
    assert calls == 1
    assert isinstance(uncovered_result, Exception)
    assert covered_result.structured_content is not None
    assert covered_result.structured_content["data"]["stale"] is True
    assert covered_result.structured_content["data"]["requests_used"] == 0


async def test_forecast_single_flight_survives_leader_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeProvider()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    original = provider.fetch_forecast

    async def blocking_fetch(query: Any) -> Any:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return await original(query)

    provider.fetch_forecast = blocking_fetch  # type: ignore[method-assign]
    monkeypatch.setattr(server, "_provider", provider)

    args = {
        "lat": -22.97,
        "lng": -43.03,
        "start": "2026-12-08T00:00",
        "end": "2026-12-08T06:00",
        "timezone": "UTC",
    }
    leader = asyncio.create_task(server.mcp.call_tool("surf_forecast", args))
    await started.wait()
    follower = asyncio.create_task(server.mcp.call_tool("surf_forecast", args))
    await asyncio.sleep(0.01)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    release.set()
    result = await follower
    payload = result.structured_content
    assert payload is not None
    assert payload["hours"]
    assert calls == 1


def test_disk_cache_evicts_by_count_and_stale_horizon(tmp_path: Path) -> None:
    store = DiskCache("evict", directory=tmp_path, stale_hours=24, max_entries=2, max_bytes=100_000)
    for index in range(4):
        store.save(f"key-{index}", {"value": index})
    files = list((tmp_path / "evict").glob("*.json"))
    assert len(files) == 2
    assert store.load("key-0") is None

    old_store = DiskCache(
        "old", directory=tmp_path, stale_hours=1, max_entries=10, max_bytes=100_000
    )
    old_store.save("old", {"value": 1}, fetched_at=datetime.now(UTC) - timedelta(hours=2))
    assert old_store.load("old") is None
    assert not old_store.path("old").exists()

    bytes_store = DiskCache(
        "bytes", directory=tmp_path, stale_hours=24, max_entries=100, max_bytes=500
    )
    for index in range(5):
        bytes_store.save(f"big-{index}", {"value": "x" * 200})
    total = sum(path.stat().st_size for path in (tmp_path / "bytes").glob("*.json"))
    assert total <= 500


async def test_cache_filesystem_failures_are_best_effort(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("file", encoding="utf-8")
    store = DiskCache("broken", directory=blocker)
    store.save("key", {"value": 1})
    assert store.load("key") is None

    calls = 0

    async def fetch() -> str:
        nonlocal calls
        calls += 1
        return "ok"

    result = await cached_call_with_meta(
        store,
        "key",
        ttl_hours=1,
        max_stale_hours=2,
        fetch=fetch,
    )
    assert result.value == "ok"
    assert calls == 1


def _nominatim_beach(name: str = "Praia do Mariscal") -> dict[str, Any]:
    return {
        "lat": "-27.158",
        "lon": "-48.492",
        "display_name": f"{name}, Bombinhas",
        "name": name,
        "class": "natural",
        "type": "beach",
        "importance": 0.31,
        "address": {"city": "Bombinhas", "state": "Santa Catarina"},
    }


async def test_reverse_upstream_failure_preserves_stale_cache() -> None:
    async def good(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_nominatim_beach())

    client = OsmClient(transport=httpx.MockTransport(good), min_interval=0.0, cache_ttl=0)
    place = await client.reverse(-27.158, -48.492)
    assert place is not None and place.name == "Praia do Mariscal"

    for path in (cache_dir() / "osm").glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["fetched_at"] = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
        path.write_text(json.dumps(payload), encoding="utf-8")

    calls = 0

    async def down(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="busy")

    stale_client = OsmClient(transport=httpx.MockTransport(down), min_interval=0.0, cache_ttl=0)
    stale = await stale_client.reverse(-27.158, -48.492)
    assert stale is not None and stale.name == "Praia do Mariscal"
    assert calls == 2
    # The failure did not overwrite the good cached entry with None.
    again = await OsmClient(
        transport=httpx.MockTransport(down), min_interval=0.0, cache_ttl=0
    ).reverse(-27.158, -48.492)
    assert again is not None and again.name == "Praia do Mariscal"


async def test_geocode_failures_are_not_cached_as_confirmed_misses() -> None:
    async def malformed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    with pytest.raises(Exception) as exc:
        await OsmClient(
            transport=httpx.MockTransport(malformed), min_interval=0.0, cache_ttl=0
        ).reverse(-27.158, -48.492)
    from surf_pal.osm import OsmError

    assert isinstance(exc.value, OsmError)

    async def limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="slow down")

    with pytest.raises(OsmError):
        await OsmClient(
            transport=httpx.MockTransport(limited), min_interval=0.0, cache_ttl=0
        ).reverse(-27.158, -48.492)

    async def malformed_search(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"not": "a list"})

    with pytest.raises(OsmError):
        await OsmClient(
            transport=httpx.MockTransport(malformed_search), min_interval=0.0, cache_ttl=0
        ).search("Mariscal")

    # A valid "no result" response is a confirmed miss and may be cached.
    async def confirmed_miss(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": "Unable to geocode"})

    miss_client = OsmClient(
        transport=httpx.MockTransport(confirmed_miss), min_interval=0.0, cache_ttl=0
    )
    assert await miss_client.reverse(-27.158, -48.492) is None

    async def forbidden(request: httpx.Request) -> httpx.Response:
        raise AssertionError("cached confirmed miss should answer")

    assert (
        await OsmClient(
            transport=httpx.MockTransport(forbidden), min_interval=0.0, cache_ttl=0
        ).reverse(-27.158, -48.492)
        is None
    )


async def test_osm_memory_cache_preserves_disk_freshness_deadline() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[_nominatim_beach()])

    first = OsmClient(transport=httpx.MockTransport(handler), min_interval=0.0, cache_ttl=0)
    await first.search("Mariscal", limit=5)
    for path in (cache_dir() / "osm").glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["fetched_at"] = (datetime.now(UTC) - timedelta(hours=23, minutes=30)).isoformat()
        path.write_text(json.dumps(payload), encoding="utf-8")

    async def forbidden(request: httpx.Request) -> httpx.Response:
        raise AssertionError("fresh disk entry should answer")

    fresh = OsmClient(
        transport=httpx.MockTransport(forbidden),
        min_interval=0.0,
        cache_ttl=24 * 3600,
    )
    places = await fresh.search("Mariscal", limit=5)
    assert [place.name for place in places] == ["Praia do Mariscal"]
    assert len(fresh._cache) == 1
    expiry, _ = next(iter(fresh._cache.values()))
    remaining = expiry - time.monotonic()
    assert 0 < remaining <= 45 * 60

    # A stale disk hit must not be promoted to a fresh in-memory entry.
    for path in (cache_dir() / "osm").glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["fetched_at"] = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
        path.write_text(json.dumps(payload), encoding="utf-8")

    async def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="busy")

    stale = OsmClient(
        transport=httpx.MockTransport(down),
        min_interval=0.0,
        cache_ttl=24 * 3600,
    )
    places = await stale.search("Mariscal", limit=5)
    assert [place.name for place in places] == ["Praia do Mariscal"]
    assert stale._cache == {}


async def test_search_does_not_mutate_cached_first_query_results() -> None:
    def place(kind: str, name: str) -> dict[str, Any]:
        item = _nominatim_beach(name)
        item["class"], item["type"] = kind.split(":")
        if kind.startswith("boundary"):
            item["lat"], item["lon"] = "-27.1360", "-48.5100"
        return item

    async def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("q", "")
        if query == "Mariscal":
            return httpx.Response(200, json=[place("boundary:administrative", "Bombinhas")])
        return httpx.Response(200, json=[place("natural:beach", "Praia do Mariscal")])

    client = OsmClient(transport=httpx.MockTransport(handler), min_interval=0.0, cache_ttl=60)
    results = await client.search("Mariscal", limit=5)
    assert any(place.kind.endswith("beach") for place in results)
    query_digest = hashlib.sha256(b"mariscal").hexdigest()
    cached_key = cache_key("search", geocoder_url(), query_digest, 5)
    cached_list = client._cache[cached_key][1]
    assert len(cached_list) == 1


async def test_geocoder_url_is_part_of_cache_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURF_PAL_GEOCODER_URL", "https://geo-one.example")
    calls = 0
    seen_url = ""

    async def handler_one(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=[_nominatim_beach("One")])

    first = OsmClient(transport=httpx.MockTransport(handler_one), min_interval=0.0, cache_ttl=0)
    assert (await first.search("Mariscal"))[0].name == "One"

    monkeypatch.setenv("SURF_PAL_GEOCODER_URL", "https://geo-two.example")

    async def handler_two(request: httpx.Request) -> httpx.Response:
        nonlocal calls, seen_url
        calls += 1
        seen_url = str(request.url)
        return httpx.Response(200, json=[_nominatim_beach("Two")])

    second = OsmClient(transport=httpx.MockTransport(handler_two), min_interval=0.0, cache_ttl=0)
    assert (await second.search("Mariscal"))[0].name == "Two"
    assert calls == 2
    assert seen_url.startswith("https://geo-two.example")


async def test_osm_memory_cache_is_bounded() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[_nominatim_beach()])

    client = OsmClient(
        transport=httpx.MockTransport(handler),
        min_interval=0.0,
        cache_ttl=60,
        max_cache_entries=2,
    )
    for query in ("one", "two", "three"):
        await client.search(query)
    assert len(client._cache) <= 2


async def test_invalid_200_forecast_payload_does_not_replace_stale_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fake_provider import default_hours

    hours = default_hours(start=datetime(2026, 12, 8, 0, tzinfo=UTC), count=7)
    snapshot = Snapshot(
        lat=-22.97,
        lng=-43.03,
        source="all",
        fetched_at=datetime.now(UTC) - timedelta(hours=4),
        hours=hours,
        meta={},
        provider="openmeteo",
        models=["best_match"],
        primary_model="best_match",
    )
    store = SnapshotStore()
    store.save(snapshot)
    original_file = store.load(-22.97, -43.03, "all", provider="openmeteo")
    assert original_file is not None

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/marine"):
            if mode[0] == "timestamps":
                return httpx.Response(
                    200,
                    json={
                        "hourly": {
                            "time": ["not-a-timestamp"],
                            "wave_height": [1.5],
                        }
                    },
                )
            if mode[0] == "overlap":
                # Valid marine response overall, but at the only timestamp shared
                # with weather the wave height is null.
                return httpx.Response(
                    200,
                    json={
                        "hourly": {
                            "time": [1796691600, 1796695200],
                            "wave_height": [None, 1.5],
                        }
                    },
                )
            # Invalid 200: not JSON at all.
            return httpx.Response(200, text="<html>bad gateway</html>")
        return httpx.Response(200, json=_fixture("weather_forecast"))

    mode = ["text"]
    client = OpenMeteoClient(
        transport=httpx.MockTransport(handler),
        cache_ttl=0,
        max_attempts=1,
        backoff_seconds=0,
        cooldown_seconds=0,
    )
    monkeypatch.setattr(server, "_provider", OpenMeteoProvider(client))
    args = {
        "lat": -22.97,
        "lng": -43.03,
        "start": "2026-12-08T00:00",
        "end": "2026-12-08T06:00",
        "interval_hours": 1,
        "timezone": "UTC",
        "units": "metric",
    }
    result = await server.mcp.call_tool("surf_forecast", args)
    payload = result.structured_content
    assert payload is not None
    assert payload["data"]["stale"] is True
    assert payload["data"]["requests_used"] == 0
    after = store.load(-22.97, -43.03, "all", provider="openmeteo")
    assert after is not None
    assert after.fetched_at == original_file.fetched_at
    assert [hour.time for hour in after.hours] == [hour.time for hour in original_file.hours]

    # Malformed timestamps in an otherwise numeric 200 must also fall back to stale.
    mode[0] = "timestamps"
    second = await server.mcp.call_tool("surf_forecast", {**args, "start": "2026-12-08T00:00"})
    second_payload = second.structured_content
    assert second_payload is not None
    assert second_payload["data"]["stale"] is True
    assert second_payload["data"]["requests_used"] == 0
    after2 = store.load(-22.97, -43.03, "all", provider="openmeteo")
    assert after2 is not None
    assert after2.fetched_at == original_file.fetched_at

    # A weather-only intersection with no usable wave data must also keep stale.
    mode[0] = "overlap"
    third = await server.mcp.call_tool("surf_forecast", args)
    third_payload = third.structured_content
    assert third_payload is not None
    assert third_payload["data"]["stale"] is True
    assert third_payload["data"]["requests_used"] == 0
    after3 = store.load(-22.97, -43.03, "all", provider="openmeteo")
    assert after3 is not None
    assert after3.fetched_at == original_file.fetched_at
    assert [hour.time for hour in after3.hours] == [hour.time for hour in original_file.hours]


async def test_corrupt_cache_bytes_are_treated_as_miss_and_replaced(
    tmp_path: Path,
) -> None:
    store = DiskCache("corrupt", directory=tmp_path)
    path = store.path("key")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe\x00not-utf8")
    assert store.load("key") is None

    calls = 0

    async def fetch() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"value": 7}

    result = await cached_call_with_meta(
        store,
        "key",
        ttl_hours=1,
        max_stale_hours=2,
        fetch=fetch,
        decode=lambda data: data,
    )
    assert result.value == {"value": 7}
    assert calls == 1
    replaced = store.load("key")
    assert replaced is not None
    assert replaced.data == {"value": 7}


async def test_search_query_phrases_are_not_persisted_in_cache() -> None:
    phrase = "my private secret beach phrase"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[_nominatim_beach()])

    client = OsmClient(transport=httpx.MockTransport(handler), min_interval=0.0, cache_ttl=0)
    await client.search(phrase)
    files = list((cache_dir() / "osm").glob("*.json"))
    assert files
    for path in files:
        assert phrase not in path.name
        content = path.read_text(encoding="utf-8")
        assert phrase not in content
        payload = json.loads(content)
        assert "key" not in payload
