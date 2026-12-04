from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from .monitor import SerialMonitorManager


def create_mcp_server(manager: SerialMonitorManager | None = None) -> MCPServer:
    """Create the hardware-agnostic Serial Monitor MCP 2.x server."""
    mgr = manager or SerialMonitorManager()

    mcp = MCPServer(
        name="serial-monitor-mcp",
        title="Serial Monitor MCP (UART Log Watcher)",
        instructions=(
            "You are connected to Serial Monitor MCP, a hardware-agnostic UART/COM serial log monitor. "
            "Use `serial_list_ports` to discover connected boards, `serial_connect` to open a read-only background listener "
            "(or `mock://motor_bench` to simulate a board without hardware), and `serial_read_tail` to inspect recent logs. "
            "When fault keywords match (`serial_set_triggers`), alerts are automatically forwarded to Lab Live Copilot's "
            "`/api/telemetry/event` webhook to archive log context, capture an HD photo, and speak a voice warning. "
            "Writing to a serial port (`serial_send_line`) is locked by default and requires explicit `confirm_write=True` "
            "(always run `live_confirm_safety` first on motor/power hardware)."
        ),
    )

    @mcp.tool(
        name="serial_list_ports",
        title="List Serial COM/UART Ports",
        description="Enumerate local USB/UART serial ports (COMx / ttyUSBx / ttyACMx) with USB chip descriptions and VID/PID.",
    )
    async def serial_list_ports() -> dict[str, Any]:
        ports = mgr.list_ports()
        return {
            "ok": True,
            "count": len(ports),
            "ports": ports,
            "mock_hint": "Use port='mock://motor_bench' with `serial_connect` to test without physical hardware.",
        }

    @mcp.tool(
        name="serial_connect",
        title="Connect to Serial Port (Read-Only Listener)",
        description=(
            "Open a background read-only serial listener on a physical port (e.g. 'COM5' at 115200) or virtual test port "
            "('mock://motor_bench'). Buffers up to 5000 timestamped lines and watches for fault keywords."
        ),
    )
    async def serial_connect(
        port: str,
        baudrate: int = 115200,
        log_file: str = "",
        label: str = "",
    ) -> dict[str, Any]:
        try:
            info = mgr.connect(port=port, baudrate=baudrate, log_file=log_file, label=label)
            return {"ok": True, "session": info, "triggers": mgr.status()["triggers"]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @mcp.tool(
        name="serial_disconnect",
        title="Disconnect Serial Port",
        description="Close one connected serial port (or omit `port` to close all open serial listeners).",
    )
    async def serial_disconnect(port: str | None = None) -> dict[str, Any]:
        removed = mgr.disconnect(port=port)
        return {"ok": True, "disconnected": removed}

    @mcp.tool(
        name="serial_status",
        title="Get Serial Monitor Status",
        description="Return open serial ports, line counts, active fault trigger rules, and recent Lab Live webhook deliveries.",
    )
    async def serial_status() -> dict[str, Any]:
        return {"ok": True, **mgr.status()}

    @mcp.tool(
        name="serial_read_tail",
        title="Read Recent Serial Log Lines",
        description="Read the most recent N lines from a connected serial port's ring buffer, optionally filtered by regex `pattern`.",
    )
    async def serial_read_tail(
        port: str | None = None,
        lines: int = 80,
        pattern: str = "",
        include_timestamps: bool = True,
    ) -> dict[str, Any]:
        try:
            return {"ok": True, **mgr.read_tail(port=port, lines=lines, pattern=pattern, include_timestamps=include_timestamps)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @mcp.tool(
        name="serial_set_triggers",
        title="Configure Fault Triggers & Lab Live Linkage",
        description=(
            "Configure keyword/regex fault triggers (e.g. ['FAULT', 'OVERCURRENT', 'HardFault']), cooldown防抖, "
            "and automatic Lab Live Copilot webhook actions (save log context, capture HD photo, speak alert, optional dispatch)."
        ),
    )
    async def serial_set_triggers(
        patterns: list[str] | None = None,
        cooldown_seconds: float | None = None,
        auto_capture_hd: bool | None = None,
        speak_alert: bool | None = None,
        create_dispatch: bool | None = None,
        bridge_url: str | None = None,
    ) -> dict[str, Any]:
        cfg = mgr.set_triggers(
            patterns=patterns,
            cooldown_seconds=cooldown_seconds,
            auto_capture_hd=auto_capture_hd,
            speak_alert=speak_alert,
            create_dispatch=create_dispatch,
            bridge_url=bridge_url,
        )
        return {"ok": True, "triggers": cfg}

    @mcp.tool(
        name="serial_push_snapshot",
        title="Push Serial Log Snapshot to Lab Live Timeline",
        description=(
            "Push the last N lines of a connected serial port directly to Lab Live Copilot's active `lab_runs/<run_id>/telemetry/` "
            "timeline (and optionally trigger an HD photo) via `POST /api/telemetry/event`."
        ),
    )
    async def serial_push_snapshot(
        port: str | None = None,
        lines: int = 50,
        summary: str = "Serial log snapshot",
        trigger_hd_capture: bool = False,
    ) -> dict[str, Any]:
        try:
            return mgr.push_snapshot(
                port=port,
                lines=lines,
                summary=summary,
                trigger_hd_capture=trigger_hd_capture,
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @mcp.tool(
        name="serial_emit_mock_line",
        title="Inject Line into Virtual Mock Serial Port",
        description="Simulate a microcontroller log line on a connected `mock://` port to test fault triggers and Lab Live linkage without hardware.",
    )
    async def serial_emit_mock_line(
        line: str,
        port: str = "mock://motor_bench",
    ) -> dict[str, Any]:
        try:
            return mgr.emit_mock_line(line=line, port=port)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @mcp.tool(
        name="serial_send_line",
        title="Send Command Line to Serial Port (Safety-Gated)",
        description=(
            "Transmit a single line to a connected serial port. Blocked by default unless `confirm_write=True` is explicitly set "
            "(always confirm hardware safety via `live_confirm_safety` before commanding live motor/power boards)."
        ),
    )
    async def serial_send_line(
        port: str,
        data: str,
        line_ending: str = "\n",
        confirm_write: bool = False,
    ) -> dict[str, Any]:
        try:
            return mgr.send_line(
                port=port,
                data=data,
                line_ending=line_ending,
                confirm_write=confirm_write,
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    return mcp
