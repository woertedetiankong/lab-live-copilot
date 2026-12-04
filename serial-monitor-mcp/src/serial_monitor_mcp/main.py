from __future__ import annotations

import logging
import sys

from .mcp_server import create_mcp_server
from .monitor import SerialMonitorManager


def main() -> None:
    """MCP stdio entrypoint — NEVER write anything to stdout (all logs go strictly to stderr)."""
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
    )
    manager = SerialMonitorManager()
    mcp = create_mcp_server(manager)
    try:
        mcp.run(transport="stdio")
    finally:
        manager.disconnect()


if __name__ == "__main__":
    main()
