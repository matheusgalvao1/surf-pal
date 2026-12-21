"""Persistent daily Open-Meteo outbound call budget tests."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import surf_pal.server as server
from surf_pal.cache import BUDGET_FILE_NAME, DailyCallBudget
from surf_pal.config import get_daily_call_budget
from surf_pal.providers.base import (
    ForecastQuery,
    ProviderQuotaError,
    ProviderRequestError,
    TideQuery,
)
from surf_pal.providers.openmeteo import OpenMeteoClient, OpenMeteoProvider
from surf_pal.store import cache_dir

FIXTURES = Path(__file__).parent / "fixtures" / "providers" / "openmeteo"
QUERY = TideQuery(
    lat=-22.97,
    lng=-43.03,
    start=datetime(2026, 12, 8, 0, tzinfo=UTC),
    end=datetime(2026, 12, 8, 5, tzinfo=UTC),
)


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _client(handler: Any, **kwargs: Any) -> OpenMeteoClient:
    options: dict[str, Any] = {
        "transport": httpx.MockTransport(handler),
        "cache_ttl": 0,
        "backoff_seconds": 0,
        "cooldown_seconds": 0,
    }
    options.update(kwargs)
    return OpenMeteoClient(**options)


def test_daily_budget_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SURF_PAL_DAILY_CALL_BUDGET", raising=False)
    assert get_daily_call_budget() == 9000
    monkeypatch.setenv("SURF_PAL_DAILY_CALL_BUDGET", "3")
    assert get_daily_call_budget() == 3
    monkeypatch.setenv("SURF_PAL_DAILY_CALL_BUDGET", "0")
    assert get_daily_call_budget() == 0
    monkeypatch.setenv("SURF_PAL_DAILY_CALL_BUDGET", "invalid")
    assert get_daily_call_budget() == 9000


async def test_budget_persists_across_restarts_and_blocks_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURF_PAL_DAILY_CALL_BUDGET", "2")
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_fixture("sea_level"))

    first = OpenMeteoProvider(_client(handler))
    await first.fetch_sea_level(QUERY)
    await first.fetch_sea_level(QUERY)
    with pytest.raises(ProviderQuotaError, match="daily call budget exhausted"):
        await first.fetch_sea_level(QUERY)
    assert calls == 2

    budget_file = cache_dir() / BUDGET_FILE_NAME
    assert budget_file.is_file()
    assert DailyCallBudget(2, budget_file).used() == 2

    blocked = 0

    async def blocked_handler(request: httpx.Request) -> httpx.Response:
        nonlocal blocked
        blocked += 1
        return httpx.Response(200, json=_fixture("sea_level"))

    restarted = OpenMeteoProvider(_client(blocked_handler))
    with pytest.raises(ProviderQuotaError, match="daily call budget exhausted"):
        await restarted.fetch_sea_level(QUERY)
    assert blocked == 0


async def test_budget_resets_on_next_utc_day() -> None:
    current = [date(2026, 12, 21)]
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_fixture("sea_level"))

    provider = OpenMeteoProvider(
        _client(
            handler,
            daily_budget=1,
            budget_today=lambda: current[0],
        )
    )
    await provider.fetch_sea_level(QUERY)
    with pytest.raises(ProviderQuotaError, match="budget exhausted"):
        await provider.fetch_sea_level(QUERY)
    current[0] = date(2026, 12, 22)
    await provider.fetch_sea_level(QUERY)
    assert calls == 2


async def test_budget_concurrent_reservations_are_atomic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURF_PAL_DAILY_CALL_BUDGET", "2")
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return httpx.Response(200, json=_fixture("sea_level"))

    provider = OpenMeteoProvider(_client(handler, max_attempts=1))
    results = await asyncio.gather(
        *(provider.fetch_sea_level(QUERY) for _ in range(5)),
        return_exceptions=True,
    )
    successes = [result for result in results if not isinstance(result, Exception)]
    failures = [result for result in results if isinstance(result, Exception)]
    assert len(successes) == 2
    assert len(failures) == 3
    assert all(isinstance(error, ProviderQuotaError) for error in failures)
    assert calls == 2


async def test_budget_counts_every_retry_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SURF_PAL_DAILY_CALL_BUDGET", "2")
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "0"},
            json={"error": True, "reason": "limit"},
        )

    provider = OpenMeteoProvider(
        _client(handler, max_attempts=3, backoff_seconds=0, cooldown_seconds=30)
    )
    with pytest.raises(ProviderQuotaError, match="daily call budget exhausted"):
        await provider.fetch_sea_level(QUERY)
    assert calls == 2
    assert DailyCallBudget(2).used() == 2


async def test_cached_resources_still_work_when_budget_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURF_PAL_DAILY_CALL_BUDGET", "1")
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_fixture("sea_level"))

    monkeypatch.setattr(server, "_provider", OpenMeteoProvider(_client(handler)))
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
    assert calls == 1

    cached = await server.mcp.call_tool("tide_sea_level", args)
    assert cached.structured_content is not None
    assert cached.structured_content["data"]["cached"] is True
    assert calls == 1

    with pytest.raises(ToolError, match="daily call budget exhausted"):
        await server.mcp.call_tool("tide_sea_level", {**args, "end": "2026-12-08T04:00"})
    assert calls == 1


async def test_forecast_snapshot_still_works_when_budget_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A forecast reserves 2 units for marine (12 variables) and 1 for weather.
    monkeypatch.setenv("SURF_PAL_DAILY_CALL_BUDGET", "3")
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path.endswith("/marine"):
            return httpx.Response(200, json=_fixture("marine_forecast"))
        return httpx.Response(200, json=_fixture("weather_forecast"))

    monkeypatch.setattr(server, "_provider", OpenMeteoProvider(_client(handler)))
    args = {
        "lat": -22.97,
        "lng": -43.03,
        "start": "2026-12-08T00:00",
        "end": "2026-12-08T02:00",
        "interval_hours": 1,
        "timezone": "UTC",
        "units": "metric",
    }
    first = await server.mcp.call_tool("surf_forecast", args)
    assert first.structured_content is not None
    assert first.structured_content["data"]["requests_used"] == 2
    assert calls == 2

    second = await server.mcp.call_tool("surf_forecast", args)
    assert second.structured_content is not None
    assert second.structured_content["data"]["requests_used"] == 0
    assert calls == 2


async def test_marine_forecast_reserves_conservative_quota_units(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/marine"):
            return httpx.Response(200, json=_fixture("marine_forecast"))
        return httpx.Response(200, json=_fixture("weather_forecast"))

    query = ForecastQuery(
        lat=-22.97,
        lng=-43.03,
        start=datetime(2026, 12, 8, 0, tzinfo=UTC),
        end=datetime(2026, 12, 9, 0, tzinfo=UTC),
        model="all",
    )

    budget_one = tmp_path / "budget-one.sqlite3"
    provider_one = OpenMeteoProvider(
        _client(handler, daily_budget=1, budget_path=budget_one, max_attempts=1)
    )
    with pytest.raises(ProviderQuotaError, match="daily call budget exhausted"):
        await provider_one.fetch_forecast(query)
    assert calls == []

    budget_two = tmp_path / "budget-two.sqlite3"
    provider_two = OpenMeteoProvider(
        _client(handler, daily_budget=2, budget_path=budget_two, max_attempts=1)
    )
    with pytest.raises(ProviderQuotaError, match="daily call budget exhausted"):
        await provider_two.fetch_forecast(query)
    assert len(calls) == 1
    assert DailyCallBudget(2, budget_two).used() == 2

    calls.clear()
    budget_three = tmp_path / "budget-three.sqlite3"
    provider_three = OpenMeteoProvider(
        _client(handler, daily_budget=3, budget_path=budget_three, max_attempts=1)
    )
    bundle = await provider_three.fetch_forecast(query)
    assert len(bundle.hours) == 2
    assert len(calls) == 2
    assert DailyCallBudget(3, budget_three).used() == 3


async def test_openmeteo_does_not_follow_redirects(tmp_path: Path) -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/next"}, text="")

    budget_path = tmp_path / "redirect-budget.sqlite3"
    provider = OpenMeteoProvider(
        _client(handler, daily_budget=5, budget_path=budget_path, max_attempts=1)
    )
    with pytest.raises(ProviderRequestError):
        await provider.fetch_sea_level(QUERY)
    assert calls == 1
    assert DailyCallBudget(5, budget_path).used() == 1


def test_budget_reservations_are_transactional_across_processes(tmp_path: Path) -> None:
    db_path = tmp_path / "shared-budget.sqlite3"
    go_path = tmp_path / "go"
    script = (
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "from surf_pal.cache import DailyCallBudget\n"
        "from surf_pal.providers.base import ProviderQuotaError\n"
        "path = Path(sys.argv[1]); go = Path(sys.argv[2])\n"
        "while not go.exists():\n"
        "    time.sleep(0.002)\n"
        "budget = DailyCallBudget(1, path)\n"
        "try:\n"
        "    budget.reserve()\n"
        "    print('ok')\n"
        "except ProviderQuotaError:\n"
        "    print('quota')\n"
        "except Exception as exc:\n"
        "    print('other', type(exc).__name__, exc)\n"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(db_path), str(go_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        )
        for _ in range(5)
    ]
    go_path.write_text("go", encoding="utf-8")
    outputs = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, stderr
        outputs.append(stdout.strip())
    assert outputs.count("ok") == 1
    assert outputs.count("quota") == 4


async def test_budget_storage_failure_rejects_uncached_but_cache_hits_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    broken_budget = tmp_path / "budget.sqlite3"
    broken_budget.mkdir()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_fixture("sea_level"))

    provider = OpenMeteoProvider(
        _client(handler, daily_budget=5, budget_path=broken_budget, max_attempts=1)
    )
    with pytest.raises(ProviderQuotaError, match="budget|persist"):
        await provider.fetch_sea_level(QUERY)
    assert calls == 0

    # Seed the resource cache with budgeting disabled, then break the budget
    # store; the cached read must not need the provider or SQLite.
    monkeypatch.setattr(
        server,
        "_provider",
        OpenMeteoProvider(
            _client(handler, daily_budget=0, budget_path=broken_budget, max_attempts=1)
        ),
    )
    args = {
        "lat": -22.97,
        "lng": -43.03,
        "start": "2026-12-08T00:00",
        "end": "2026-12-08T03:00",
        "timezone": "UTC",
        "units": "metric",
    }
    seeded = await server.mcp.call_tool("tide_sea_level", args)
    assert seeded.structured_content is not None
    assert calls == 1

    async def forbidden(request: httpx.Request) -> httpx.Response:
        raise AssertionError("cache hit should not touch the provider")

    monkeypatch.setattr(
        server,
        "_provider",
        OpenMeteoProvider(
            _client(forbidden, daily_budget=5, budget_path=broken_budget, max_attempts=1)
        ),
    )
    cached = await server.mcp.call_tool("tide_sea_level", args)
    assert cached.structured_content is not None
    assert cached.structured_content["data"]["cached"] is True
    with pytest.raises(ToolError, match="budget|persist"):
        await server.mcp.call_tool("tide_sea_level", {**args, "end": "2026-12-08T01:00"})
