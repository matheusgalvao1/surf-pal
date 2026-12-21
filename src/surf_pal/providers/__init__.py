"""Forecast providers: one adapter per upstream API.

Every provider translates its wire format into the canonical model in
:mod:`surf_pal.providers.base` (SI units, UTC timestamps, directions as "from"
degrees). The rest of Surf Pal only sees that canonical model.

Import concrete adapters or the registry directly (for example
``surf_pal.providers.registry.create_provider``) so importing a transport client
does not create a package-level import cycle.
"""

from __future__ import annotations

from .base import (
    AstronomyDay,
    AstronomyQuery,
    Capability,
    CheckResult,
    Elevation,
    ForecastBundle,
    ForecastHour,
    ForecastQuery,
    Provider,
    ProviderAuthError,
    ProviderError,
    ProviderQuotaError,
    ProviderRequestError,
    RawPointData,
    RawPointQuery,
    SeaLevelPoint,
    SeaLevelSeries,
    Station,
    SwellComponent,
    TideExtreme,
    TideExtremes,
    TideQuery,
    UnsupportedCapability,
)

__all__ = [
    "AstronomyDay",
    "AstronomyQuery",
    "Capability",
    "CheckResult",
    "Elevation",
    "ForecastBundle",
    "ForecastHour",
    "ForecastQuery",
    "Provider",
    "ProviderAuthError",
    "ProviderError",
    "ProviderQuotaError",
    "ProviderRequestError",
    "RawPointData",
    "RawPointQuery",
    "SeaLevelPoint",
    "SeaLevelSeries",
    "Station",
    "SwellComponent",
    "TideExtreme",
    "TideExtremes",
    "TideQuery",
    "UnsupportedCapability",
]
