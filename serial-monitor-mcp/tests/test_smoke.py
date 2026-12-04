from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from serial_monitor_mcp.mcp_server import create_mcp_server
from serial_monitor_mcp.monitor import SerialMonitorManager


def run_smoke_test() -> None:
    received_events: list[dict[str, Any]] = []

    class FakeLabBridgeHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/api/telemetry/event":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw)
            received_events.append(body)
            resp = json.dumps(
                {
                    "ok": True,
                    "run_id": "2026-12-04_run_mock",
                    "note_id": f"note_{len(received_events)}",
                    "telemetry_file": f"D:/mock/telemetry/{body.get('file_name', 'fault.log')}",
                    "capture_path": "D:/mock/vision/alert_serial.jpg" if body.get("trigger_hd_capture") else None,
                    "spoken": bool(body.get("speak_message")),
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return  # Keep test output clean

    server = HTTPServer(("127.0.0.1", 0), FakeLabBridgeHandler)
    port_num = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    mgr = SerialMonitorManager()
    mcp = create_mcp_server(mgr)
    log_path = (Path(__file__).resolve().parents[1] / "test_mock_serial.log").resolve()
    if log_path.exists():
        log_path.unlink()

    async def verify() -> None:
        tools = await mcp.list_tools()
        names = {t.name for t in tools}
        expected = {
            "serial_list_ports",
            "serial_connect",
            "serial_disconnect",
            "serial_status",
            "serial_read_tail",
            "serial_set_triggers",
            "serial_push_snapshot",
            "serial_emit_mock_line",
            "serial_send_line",
        }
        assert expected.issubset(names), f"Missing tools: {expected - names}"

        # 1. List ports
        await mcp.call_tool("serial_list_ports", {})

        # 2. Configure triggers pointing to fake Lab Bridge HTTP endpoint
        await mcp.call_tool(
            "serial_set_triggers",
            {
                "patterns": ["OVERCURRENT", "HardFault"],
                "cooldown_seconds": 3.0,
                "auto_capture_hd": True,
                "speak_alert": True,
                "create_dispatch": True,
                "bridge_url": f"http://127.0.0.1:{port_num}",
            },
        )

        # 3. Connect virtual motor bench port
        await mcp.call_tool(
            "serial_connect",
            {
                "port": "mock://motor_bench",
                "baudrate": 115200,
                "log_file": str(log_path),
                "label": "FOC_STM32",
            },
        )

        # 4. Emit normal telemetry + a fault line + duplicate fault within cooldown
        await mcp.call_tool("serial_emit_mock_line", {"line": "[INFO] vbus=24.1V iq=1.8A rpm=1200"})
        await mcp.call_tool("serial_emit_mock_line", {"line": "[ERR] DRV8323 OVERCURRENT fault_reg=0x04"})
        await mcp.call_tool("serial_emit_mock_line", {"line": "[ERR] DRV8323 OVERCURRENT fault_reg=0x04"})
        time.sleep(0.4)
        mgr.wait_pending_webhooks(timeout=5.0)

        # Verify cooldown prevented duplicate webhook flood (exactly 1 fault event)
        assert len(received_events) == 1, f"Expected 1 alert event, got {len(received_events)}"
        ev = received_events[0]
        assert ev["source"] == "serial:FOC_STM32"
        assert ev["category"] == "serial_alert"
        assert ev["severity"] == "critical"
        assert ev["trigger_hd_capture"] is True
        assert ev["create_dispatch"] is True
        assert "OVERCURRENT" in ev["summary"]
        assert "vbus=24.1V" in ev["detail"]
        assert ev["speak_message"] and "OVERCURRENT" in ev["speak_message"]

        # 5. Verify ring buffer tail + regex filtering
        tail = mgr.read_tail(lines=20, pattern="OVERCURRENT")
        assert tail["returned_lines"] == 2

        # 6. Verify read-only write lock vs confirmed write
        blocked = mgr.send_line(port="mock://motor_bench", data="motor stop", confirm_write=False)
        assert blocked["ok"] is False and blocked.get("blocked") is True
        allowed = mgr.send_line(port="mock://motor_bench", data="status", confirm_write=True)
        assert allowed["ok"] is True

        # 7. Verify manual snapshot push
        snap_res = mgr.push_snapshot(lines=10, summary="Post-fault snapshot", trigger_hd_capture=False)
        assert snap_res["ok"] is True
        assert len(received_events) == 2
        assert received_events[1]["category"] == "serial"

        # 8. Verify status & log file persistence
        st = mgr.status()
        assert len(st["connected_ports"]) == 1
        assert len(st["recent_trigger_hits"]) == 1
        assert st["recent_trigger_hits"][0]["bridge_delivered"] is True
        assert log_path.exists() and "OVERCURRENT" in log_path.read_text(encoding="utf-8")

        # 9. Disconnect cleanly
        await mcp.call_tool("serial_disconnect", {})
        assert len(mgr.status()["connected_ports"]) == 0

    try:
        asyncio.run(verify())
    finally:
        mgr.disconnect()
        server.shutdown()
        if log_path.exists():
            log_path.unlink()

    print("ALL SERIAL MONITOR MCP SMOKE TESTS PASSED!")


if __name__ == "__main__":
    run_smoke_test()
