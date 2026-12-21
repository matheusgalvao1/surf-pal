"""Persistent resource caching, single-flight coalescing and refresh guarding."""

from __future__ import annotations

import asyncio
import json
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
    coord_key,
)
from surf_pal.osm import OsmClient
from surf_pal.providers.base import ProviderQuotaError
from surf_pal.providers.openmeteo import OpenMeteoClient, OpenMeteoProvider
from surf_pal.store import cache_dir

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
    assert second_sea.structured_content == first.structured_content
    assert second_astro.structured_content == astro.structured_content
    assert second_extremes.structured_content == extremes.structured_content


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
    assert second.structured_content == first.structured_content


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
