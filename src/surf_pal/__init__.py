"""Surf Pal - an MCP server that turns Stormglass marine data into surf answers."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("surf-pal")
except PackageNotFoundError:  # pragma: no cover - source tree without an install
    __version__ = "0.0.0+unknown"
