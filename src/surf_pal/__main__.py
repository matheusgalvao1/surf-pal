"""Entry point: run the Surf Pal MCP server over stdio."""

from __future__ import annotations

import contextlib
import logging

from .config import load_dotenv


def main() -> None:
    """Start the server on stdio (stdout is reserved for the MCP protocol)."""
    load_dotenv()
    # HTTP client chatter belongs on stderr at most; keep it quiet.
    for noisy in ("httpx2", "httpcore2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    from .server import mcp

    with contextlib.suppress(KeyboardInterrupt):  # pragma: no cover - interactive shutdown
        mcp.run("stdio")


if __name__ == "__main__":
    main()
