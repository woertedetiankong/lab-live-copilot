from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import threading
from typing import Any

import uvicorn

from .bridge import LabBridgeRuntime, create_bridge_app
from .config import LabConfig, ensure_self_signed_cert
from .mcp_server import create_mcp_server


def _configure_logging() -> None:
    # CRITICAL: Never write logs to stdout because MCP stdio uses stdout for JSON-RPC.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


class EmbeddedBridgeThread:
    """Runs the FastAPI phone gateway in a background daemon thread with its own event loop."""

    def __init__(self, runtime: LabBridgeRuntime) -> None:
        self.runtime = runtime
        self.loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._server: uvicorn.Server | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="lab-bridge-http", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop

        app = create_bridge_app(self.runtime)
        uv_kwargs: dict[str, Any] = {
            "host": self.runtime.config.bridge_host,
            "port": self.runtime.config.bridge_port,
            "log_level": "warning",
            "log_config": None,  # Prevent uvicorn from installing stdout handlers
        }
        if self.runtime.config.bridge_https:
            cert_path, key_path = ensure_self_signed_cert(
                self.runtime.config.certs_dir, self.runtime.config.lan_ip
            )
            uv_kwargs["ssl_certfile"] = str(cert_path)
            uv_kwargs["ssl_keyfile"] = str(key_path)

        config = uvicorn.Config(app, **uv_kwargs)
        self._server = uvicorn.Server(config)
        self._ready.set()
        try:
            loop.run_until_complete(self._server.serve())
        except Exception as exc:
            logging.getLogger("lab_live_mcp.bridge").error("Bridge server stopped: %s", exc)


def main() -> None:
    _configure_logging()
    parser = argparse.ArgumentParser(description="Lab Live MCP Server (with embedded Phone/Gemini 4 Live Bridge)")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP transport mode (default: stdio for Antigravity)",
    )
    parser.add_argument("--no-ssl", action="store_true", help="Disable self-signed HTTPS on the phone bridge")
    parser.add_argument("--port", type=int, default=None, help="Override phone bridge port (default: 8765)")
    args = parser.parse_args()

    cfg = LabConfig.from_env()
    if args.no_ssl:
        cfg.bridge_https = False
    if args.port:
        cfg.bridge_port = args.port

    runtime = LabBridgeRuntime(cfg)
    bridge_thread = EmbeddedBridgeThread(runtime)
    bridge_thread.start()

    logging.getLogger("lab_live_mcp").info(
        "Lab Live Bridge listening on %s (model=%s, has_api_key=%s)",
        cfg.phone_url,
        cfg.gemini_live_model,
        cfg.has_api_key,
    )

    mcp = create_mcp_server(runtime, bridge_loop_getter=lambda: bridge_thread.loop)
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
