from __future__ import annotations

import argparse
import logging
import sys
from typing import Any

import uvicorn

from .bridge import LabBridgeRuntime, create_bridge_app
from .config import LabConfig, ensure_self_signed_cert


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="Run only the Lab Live Phone/Gemini 4 Live Bridge for quick testing")
    parser.add_argument("--no-ssl", action="store_true", help="Run over plain HTTP instead of self-signed HTTPS")
    parser.add_argument("--port", type=int, default=None, help="Override bridge port")
    args = parser.parse_args()

    cfg = LabConfig.from_env()
    if args.no_ssl:
        cfg.bridge_https = False
    if args.port:
        cfg.bridge_port = args.port

    runtime = LabBridgeRuntime(cfg)
    app = create_bridge_app(runtime)

    uv_kwargs: dict[str, Any] = {
        "host": cfg.bridge_host,
        "port": cfg.bridge_port,
        "log_level": "info",
    }
    if cfg.bridge_https:
        cert_path, key_path = ensure_self_signed_cert(cfg.certs_dir, cfg.lan_ip)
        uv_kwargs["ssl_certfile"] = str(cert_path)
        uv_kwargs["ssl_keyfile"] = str(key_path)

    print(f"\n=== Lab Live Bridge Ready ===", file=sys.stderr)
    print(f"Phone URL : {cfg.phone_url}", file=sys.stderr)
    print(f"Local URL : {cfg.local_url}", file=sys.stderr)
    print(f"Live Model: {cfg.gemini_live_model} (api_key={'SET' if cfg.has_api_key else 'NOT SET -> mock mode'})", file=sys.stderr)
    print(f"Run Dir   : {runtime.state.run_dir}\n", file=sys.stderr)

    uvicorn.run(app, **uv_kwargs)


if __name__ == "__main__":
    main()
