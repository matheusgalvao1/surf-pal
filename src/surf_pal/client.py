"""Thin async client for the Stormglass v2 API.

Two things make this worth more than a bare ``GET``:

* **Errors are typed.** The agent gets "your key is invalid" or "daily quota
  exceeded (10/10)" instead of a status code. The shared error types live in
  :mod:`surf_pal.providers.base`.
* **Responses are cached per process.** The free tier allows 10 requests/day, so
  asking again for the same window in the same session costs nothing.
"""

from __future__ import annotations

import copy
import json
import os
import time
from typing import Any

import httpx2 as httpx  # the httpx 2.x distribution ships under this name

from .providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderQuotaError,
    ProviderRequestError,
)

DEFAULT_BASE_URL = "https://api.stormglass.io/v2"
DEFAULT_CACHE_TTL = 900.0
USER_AGENT = "surf-pal/0.1 (+mcp)"

#: Shared provider error names, kept as aliases for existing imports.
StormglassError = ProviderError
StormglassAuthError = ProviderAuthError
StormglassQuotaError = ProviderQuotaError
StormglassRequestError = ProviderRequestError


def _cache_ttl_from_env() -> float:
    raw = os.environ.get("SURF_PAL_CACHE_TTL", "").strip()
    if not raw:
        return DEFAULT_CACHE_TTL
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_CACHE_TTL


class StormglassClient:
    """Calls Stormglass endpoints and normalises the awkward parts."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        cache_ttl: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_cache_entries: int = 128,
    ) -> None:
        self.api_key = (api_key or os.environ.get("STORMGLASS_API_KEY", "")).strip()
        self.base_url = (
            base_url or os.environ.get("STORMGLASS_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.cache_ttl = _cache_ttl_from_env() if cache_ttl is None else cache_ttl
        self.max_cache_entries = max(1, max_cache_entries)
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self.quota: dict[str, Any] | None = None
        self.network_requests = 0

    # -- plumbing ---------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.base_url,
                headers={
                    "Authorization": self.api_key,
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
                timeout=httpx.Timeout(25.0, connect=10.0),
                follow_redirects=True,
                transport=self._transport,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def clear_cache(self) -> None:
        self._cache.clear()

    @property
    def remaining(self) -> int | None:
        """Requests left today, from the last response's meta block."""
        meta = self.quota
        if not isinstance(meta, dict):
            return None
        daily = meta.get("dailyQuota")
        used = meta.get("requestCount")
        if isinstance(daily, (int, float)) and isinstance(used, (int, float)):
            return max(0, int(daily - used))
        return None

    @property
    def quota_exhausted(self) -> bool:
        return self.remaining == 0

    # -- API --------------------------------------------------------------

    async def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        ttl: float | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """GET ``path`` from the API and return the decoded JSON body."""
        if not self.api_key:
            raise StormglassAuthError(
                "STORMGLASS_API_KEY is not set. Add it to the MCP server environment "
                "(or a .env file next to the project) and restart the server."
            )

        query = self._clean_params(params or {})
        cache_key = path + "?" + json.dumps(query, sort_keys=True)
        effective_ttl = self.cache_ttl if ttl is None else ttl
        if use_cache and effective_ttl > 0:
            hit = self._cache.get(cache_key)
            if hit and hit[0] > time.monotonic():
                return copy.deepcopy(hit[1])

        data = await self._request(path, query)
        if effective_ttl > 0 and use_cache:
            if cache_key not in self._cache and len(self._cache) >= self.max_cache_entries:
                self._cache.pop(next(iter(self._cache)), None)
            self._cache[cache_key] = (time.monotonic() + effective_ttl, copy.deepcopy(data))
        return data

    async def _request(self, path: str, query: dict[str, Any]) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = await self._client().get(path, params=query)
            except httpx.TransportError as exc:
                last_error = exc
                if attempt == 0:
                    continue
                raise StormglassRequestError(
                    f"Could not reach Stormglass ({type(exc).__name__}: {exc})."
                ) from exc

            self.network_requests += 1
            data = self._decode(response)
            if response.status_code == 200:
                if isinstance(data, dict) and isinstance(data.get("meta"), dict):
                    self.quota = data["meta"]
                return data if isinstance(data, dict) else {"data": data}

            if response.status_code >= 500 and attempt == 0:
                last_error = StormglassRequestError(
                    f"Stormglass returned HTTP {response.status_code}"
                )
                continue

            raise self._error_for(response.status_code, data)

        raise StormglassRequestError(f"Stormglass request failed: {last_error}")

    @staticmethod
    def _clean_params(params: dict[str, Any]) -> dict[str, Any]:
        cleaned: dict[str, Any] = {}
        for key, value in params.items():
            if value is None:
                continue
            if isinstance(value, (list, tuple, set)):
                cleaned[key] = ",".join(str(item) for item in value)
            elif isinstance(value, bool):
                cleaned[key] = "true" if value else "false"
            else:
                cleaned[key] = value
        return cleaned

    @staticmethod
    def _decode(response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            return {"raw": response.text[:500]}

    @staticmethod
    def _error_for(status: int, data: Any) -> StormglassError:
        payload = data if isinstance(data, dict) else {}
        errors = payload.get("errors")
        detail = ""
        if isinstance(errors, dict):
            detail = "; ".join(f"{key}: {value}" for key, value in errors.items())
        elif isinstance(errors, str):
            detail = errors
        if not detail:
            raw = payload.get("raw")
            detail = str(raw) if raw else "no details"

        if status in (401, 403):
            return StormglassAuthError(
                f"Stormglass rejected the API key (HTTP {status}: {detail}). "
                "Double-check STORMGLASS_API_KEY."
            )
        if status == 402:
            meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
            used = meta.get("requestCount", "?")
            quota = meta.get("dailyQuota", "?")
            return StormglassQuotaError(
                f"Stormglass daily quota exhausted ({used}/{quota} requests today). "
                "Wait for the UTC day to roll over or upgrade the plan.",
                meta=meta,
            )
        if status == 422:
            return StormglassRequestError(f"Stormglass could not process the request: {detail}")
        return StormglassRequestError(f"Stormglass returned HTTP {status}: {detail}")
