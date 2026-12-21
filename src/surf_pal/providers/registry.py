"""Provider selection."""

from __future__ import annotations

from collections.abc import Callable

from ..config import get_provider_name
from .base import Provider
from .openmeteo import OpenMeteoProvider
from .stormglass import StormglassProvider

PROVIDER_FACTORIES: dict[str, Callable[[], Provider]] = {
    "stormglass": StormglassProvider,
    "openmeteo": OpenMeteoProvider,
}


def create_provider(name: str | None = None) -> Provider:
    chosen = (name or get_provider_name()).strip().lower().replace("-", "")
    factory = PROVIDER_FACTORIES.get(chosen)
    if factory is None:
        options = ", ".join(sorted(PROVIDER_FACTORIES))
        raise ValueError(f"Unknown provider '{chosen}'. Use one of: {options}.")
    return factory()
