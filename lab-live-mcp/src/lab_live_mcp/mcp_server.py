from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Any

from mcp import types
from mcp.server.mcpserver import Context, MCPServer
from pydantic import BaseModel, Field

from .bridge import LabBridgeRuntime
from .live_session import THINKING_LEVELS, get_model_profile, list_available_models


class SafetyConfirmationSchema(BaseModel):
    confirmed: bool = Field(
        default=False,
        description="Check to confirm all physical safety checks are complete and proceed.",
    )
    current_limit_amps: str = Field(
        default="",
        description="Optional: current-limited PSU setting or safety notes (e.g., '24V / 1.5A').",
    )


APP_URI = "ui://lab-copilot/app.html"

PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Lab Live Copilot"},
            {"type": "global", "title": "Lab Live Copilot"},
        ]
    },
}

APP_ONLY_META: dict[str, Any] = {
    "ui": {"visibility": ["app"]},
}

FALLBACK_APP_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8"><title>Lab Live Copilot</title></head>
<body style="font-family:system-ui,sans-serif;padding:16px;">
  <h3>Lab Live Copilot UI 尚未构建</h3>
  <p>请在 <code>mcp_app_ui/</code> 目录执行 <code>npm install &amp;&amp; npm run build</code>。</p>
</body>
</html>"""


def create_mcp_server(
    runtime: LabBridgeRuntime,
    bridge_loop_getter: Any,
) -> MCPServer:
    """Create the MCP 2.x Server exposing Gemini 4 Live field tools and side-pane UI."""

    mcp = MCPServer(
        name="lab-live-mcp",
        title="Lab Live Copilot (Gemini 4 Live)",
        instructions=(
            "You are connected to Lab Live Copilot, a hardware-agnostic mobile vision/voice bridge powered by Gemini 4 Live. "
            "Use `open_lab_copilot` to open the side pane with the phone QR code and live feed. "
            "Use `live_capture_hd` whenever you need to read fine PCB silkscreen, oscilloscope numbers, or wiring details instead of guessing from low-res video. "
            "Use `live_speak` to report concise conclusions back to the engineer's phone speaker when their hands are busy. "
            "Use `live_watch_experiment` to start proactive visual monitoring during power-on/motor/robot tests, and `live_log_note` to attach external serial/scope telemetry to the current lab run."
        ),
    )

    async def _run_on_bridge(coro: Any) -> Any:
        bridge_loop: asyncio.AbstractEventLoop | None = bridge_loop_getter()
        current_loop = asyncio.get_running_loop()
        if bridge_loop is None or bridge_loop is current_loop:
            return await coro
        fut = asyncio.run_coroutine_threadsafe(coro, bridge_loop)
        return await asyncio.wrap_future(fut)

    def _build_dashboard_payload(
        include_thumbnails: bool = True,
        include_static: bool = True,
        known_capture_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        profile = get_model_profile(runtime.state.active_model)
        payload: dict[str, Any] = {
            "phone_url": runtime.config.phone_url,
            "has_api_key": runtime.config.has_api_key,
            "supports_proactive_video": profile["supports_proactive_video"],
            **runtime.state.snapshot(
                transcript_limit=20,
                include_thumbnails=include_thumbnails,
                known_capture_ids=known_capture_ids,
            ),
        }
        if include_static:
            payload["qr_svg"] = runtime.qr_svg
            payload["available_models"] = list_available_models(runtime.state.active_model)
            payload["thinking_levels"] = list(THINKING_LEVELS)
        return payload

    # --- UI Resource ---
    @mcp.resource(
        APP_URI,
        name="Lab Live Copilot UI",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def lab_copilot_ui() -> str:
        html_path = runtime.config.mcp_app_html_path
        if html_path.exists():
            return html_path.read_text(encoding="utf-8")
        return FALLBACK_APP_HTML

    # --- Model-visible Tools ---
    @mcp.tool(
        name="open_lab_copilot",
        title="Open Lab Live Copilot",
        description="Open or refresh the Lab Live Copilot side pane showing the phone QR code, live transcripts, HD captures, and field dispatch queue.",
        meta=PANE_META,
    )
    async def open_lab_copilot() -> types.CallToolResult:
        payload = _build_dashboard_payload(include_thumbnails=True)
        summary = (
            f"Lab Live Copilot is running (run_id={payload['run_id']}).\n"
            f"- Phone URL: {payload['phone_url']}\n"
            f"- Phone connected: {payload['phone_connected']}\n"
            f"- Gemini Live mode: {payload['live_mode']} ({payload['model']}, thinking={payload['thinking_level']}, output={payload['output_modality']})\n"
            f"- Pending field dispatches: {len(payload['pending_dispatches'])}\n"
            f"- Saved HD captures: {len(payload['captures'])}"
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=summary)],
            structured_content=payload,
        )

    @mcp.tool(
        name="live_get_context",
        title="Get Live Field Context",
        description="Fetch recent voice transcripts, pending engineer requests, saved HD capture paths, and telemetry notes from the active lab run.",
    )
    async def live_get_context(limit: int = 20) -> dict[str, Any]:
        profile = get_model_profile(runtime.state.active_model)
        return {
            "phone_url": runtime.config.phone_url,
            "has_api_key": runtime.config.has_api_key,
            "supports_proactive_video": profile["supports_proactive_video"],
            "available_models": list_available_models(runtime.state.active_model),
            "thinking_levels": list(THINKING_LEVELS),
            **runtime.state.snapshot(transcript_limit=max(1, min(limit, 100)), include_thumbnails=False),
        }

    @mcp.tool(
        name="live_capture_hd",
        title="Capture HD Photo from Phone",
        description=(
            "Trigger a full-resolution camera photo on the connected phone and save it to the current lab run's vision directory. "
            "Returns the local file path so you can inspect fine PCB silkscreen, oscilloscope scales, or wiring details."
        ),
    )
    async def live_capture_hd(label: str = "inspection", timeout_seconds: float = 8.0) -> dict[str, Any]:
        if not runtime.state.phone_connected:
            return {
                "ok": False,
                "error": f"No phone connected. Ask the engineer to scan the QR code or open {runtime.config.phone_url}",
            }
        rec = await _run_on_bridge(
            runtime.request_hd_capture(label=label, timeout=max(2.0, min(timeout_seconds, 20.0)))
        )
        if rec is None:
            return {
                "ok": False,
                "error": "Timed out waiting for phone to upload the HD photo. Ensure camera streaming is active.",
            }
        return {
            "ok": True,
            "capture_id": rec.id,
            "label": rec.label,
            "file_path": rec.file_path,
            "width": rec.width,
            "height": rec.height,
            "size_bytes": rec.size_bytes,
            "timestamp": rec.timestamp,
        }

    @mcp.tool(
        name="live_speak",
        title="Speak to Field Engineer",
        description="Relay a concise spoken message to the engineer via the phone's Gemini 4 Live audio output.",
    )
    async def live_speak(message: str) -> dict[str, Any]:
        await _run_on_bridge(runtime.live.speak(message))
        return {
            "ok": True,
            "delivered_to_phone": runtime.state.phone_connected,
            "live_mode": runtime.state.live_mode,
            "message": message,
        }

    @mcp.tool(
        name="live_watch_experiment",
        title="Start Visual Watch Mission",
        description=(
            "Start an asynchronous visual watch mission on the phone camera using Gemini 4 Live (optionally enabling proactive_video). "
            "Returns a task_id immediately; check alerts and status with `live_get_watch_status`."
        ),
    )
    async def live_watch_experiment(
        mission: str,
        duration_seconds: int = 30,
        enable_proactive: bool = True,
    ) -> dict[str, Any]:
        clamped = max(5, min(duration_seconds, 300))
        task_id = await _run_on_bridge(
            runtime.live.start_watch_mission(
                mission=mission,
                duration_seconds=clamped,
                enable_proactive=enable_proactive,
            )
        )
        return {
            "ok": True,
            "task_id": task_id,
            "status": "running",
            "mission": mission,
            "duration_seconds": clamped,
            "proactive_video": runtime.state.proactive_video,
            "phone_connected": runtime.state.phone_connected,
        }

    @mcp.tool(
        name="live_get_watch_status",
        title="Get Watch Mission Status",
        description="Check the status and any visual anomaly alerts recorded for a watch mission task_id.",
    )
    async def live_get_watch_status(task_id: str | None = None) -> dict[str, Any]:
        target_id = task_id or runtime.state.active_watch_id
        if not target_id or target_id not in runtime.state.watch_tasks:
            return {
                "ok": False,
                "error": "No matching watch task found.",
                "known_tasks": list(runtime.state.watch_tasks.keys()),
            }
        return {"ok": True, "task": asdict(runtime.state.watch_tasks[target_id])}

    @mcp.tool(
        name="live_log_note",
        title="Attach Telemetry or Lab Note",
        description=(
            "Hardware-agnostic extension slot: attach external telemetry (serial logs, oscilloscope CSV/screenshots, "
            "ROS2 topic summaries, parameter changes) to the active lab run timeline and optionally inform Gemini 4 Live."
        ),
    )
    async def live_log_note(
        note: str,
        category: str = "telemetry",
        file_path: str = "",
        notify_live: bool = False,
    ) -> dict[str, Any]:
        rec = runtime.state.add_telemetry_note(
            note=note,
            category=category,
            file_path=file_path or None,
        )
        if notify_live:
            await _run_on_bridge(runtime.live.send_text(f"[Telemetry:{category}] {note}"))
        return {
            "ok": True,
            "note_id": rec.id,
            "timestamp": rec.timestamp,
            "telemetry_dir": str(runtime.state.telemetry_dir),
            "transcript_path": str(runtime.state.transcript_path),
        }

    @mcp.tool(
        name="live_camera_control",
        title="Control Phone Torch and Zoom",
        description=(
            "Remotely toggle the phone's rear flashlight (torch) or set camera zoom (e.g., 2.0) "
            "before calling `live_capture_hd` for dark enclosures or tiny PCB silkscreen markings."
        ),
    )
    async def live_camera_control(
        torch: bool | None = None,
        zoom: float | None = None,
    ) -> dict[str, Any]:
        if not runtime.state.phone_connected:
            return {"ok": False, "error": "No phone connected."}
        sent = await _run_on_bridge(runtime.control_camera(torch=torch, zoom=zoom))
        return {
            "ok": sent,
            "requested_torch": torch,
            "requested_zoom": zoom,
            "phone_hardware": dict(runtime.state.phone_hardware),
        }

    @mcp.tool(
        name="live_export_lab_report",
        title="Export Markdown Lab Report",
        description=(
            "Compile all HD captures, visual watch alerts, external telemetry notes, and voice transcripts "
            "from the current lab run into a clean Markdown report file (`lab_report.md`)."
        ),
    )
    async def live_export_lab_report(
        title: str = "",
        summary: str = "",
    ) -> dict[str, Any]:
        report_path = runtime.state.export_lab_report(title=title, summary=summary)
        return {
            "ok": True,
            "run_id": runtime.state.run_id,
            "report_path": str(report_path),
            "captures_included": len(runtime.state.captures),
            "telemetry_included": len(runtime.state.telemetry_notes),
        }

    @mcp.tool(
        name="live_new_run",
        title="Start New Lab Run (Reset Memory)",
        description=(
            "Archive the current lab run safely on disk (nothing is deleted), switch to a fresh timestamped run folder, "
            "and reset Gemini 4 Live session memory so a new board/experiment starts clean."
        ),
    )
    async def live_new_run(reason: str = "") -> dict[str, Any]:
        info = await _run_on_bridge(runtime.start_new_run(reason=reason))
        return {"ok": True, **info}

    @mcp.tool(
        name="live_set_model_config",
        title="Switch Live Model or Thinking Level",
        description=(
            "Dynamically switch the active Gemini Live model (e.g. `gemini-4-live` for low-latency voice+video, "
            "or `gemini-robotics-er-2-streaming-preview` for embodied spatial reasoning / instrument reading in TEXT output mode) "
            "and/or adjust `thinking_level` (`MINIMAL`, `LOW`, `MEDIUM`, `HIGH`). Restarts the Live session cleanly if connected."
        ),
    )
    async def live_set_model_config(
        model: str | None = None,
        thinking_level: str | None = None,
    ) -> dict[str, Any]:
        try:
            result = await _run_on_bridge(
                runtime.live.update_model_config(model=model, thinking_level=thinking_level)
            )
            return {"ok": True, **result}
        except ValueError as exc:
            return {
                "ok": False,
                "error": str(exc),
                "available_models": [m["id"] for m in list_available_models(runtime.state.active_model)],
                "thinking_levels": list(THINKING_LEVELS),
            }

    @mcp.tool(
        name="live_confirm_safety",
        title="Confirm Hardware Safety Gate",
        description=(
            "Pause and request explicit human safety confirmation (via MCP Elicitation) before high-risk "
            "hardware actions such as energizing high-voltage rails, flashing motor control firmware, or moving actuators."
        ),
    )
    async def live_confirm_safety(
        action_description: str,
        checklist: str = "1) Current-limited PSU enabled; 2) Motor/actuator mechanically clear; 3) Hardware E-Stop within reach.",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        prompt = (
            f"SAFETY GATE BEFORE: {action_description}\n"
            f"Verify checklist:\n{checklist}\n\n"
            "Only confirm if physical hardware safety protections are verified."
        )
        if ctx is not None:
            try:
                result = await ctx.elicit(message=prompt, schema=SafetyConfirmationSchema)
                action = getattr(result, "action", "cancel")
                data = getattr(result, "data", None)
                approved = action == "accept" and bool(getattr(data, "confirmed", False))
                note_extra = getattr(data, "current_limit_amps", "") if data else ""
                runtime.state.add_telemetry_note(
                    note=f"Safety gate ({'APPROVED' if approved else 'BLOCKED'}): {action_description}"
                    + (f" [{note_extra}]" if note_extra else ""),
                    category="safety",
                )
                return {
                    "ok": True,
                    "approved": approved,
                    "action": action,
                    "current_limit_amps": note_extra,
                    "mode": "mcp_elicitation",
                }
            except Exception as exc:
                # Graceful fallback if the host client does not support form elicitation
                return {
                    "ok": True,
                    "approved": False,
                    "requires_manual_chat_confirmation": True,
                    "checklist": checklist,
                    "message": (
                        f"Host does not support interactive elicitation ({exc}). "
                        f"Ask the engineer explicitly in chat/voice to confirm before executing: {action_description}"
                    ),
                }
        return {
            "ok": True,
            "approved": False,
            "requires_manual_chat_confirmation": True,
            "checklist": checklist,
            "message": f"Ask the engineer explicitly to confirm before executing: {action_description}",
        }

    # --- App-only Tools (hidden from model, called by Antigravity side-pane UI) ---
    @mcp.tool(
        name="app_get_dashboard_state",
        title="App Get Dashboard State",
        meta=APP_ONLY_META,
    )
    async def app_get_dashboard_state(
        since_version: int = 0,
        include_static: bool = True,
        known_capture_ids: list[str] | None = None,
    ) -> types.CallToolResult:
        if since_version > 0 and since_version == runtime.state.version:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="unchanged")],
                structured_content={"unchanged": True, "version": runtime.state.version},
            )
        known = set(known_capture_ids or ())
        payload = _build_dashboard_payload(
            include_thumbnails=True,
            include_static=include_static,
            known_capture_ids=known,
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structured_content=payload,
        )

    @mcp.tool(
        name="app_request_capture",
        title="App Request HD Capture",
        meta=APP_ONLY_META,
    )
    async def app_request_capture(label: str = "sidepane") -> dict[str, Any]:
        rec = await _run_on_bridge(runtime.request_hd_capture(label=label, timeout=8.0))
        return {"ok": rec is not None, "file_path": rec.file_path if rec else None}

    @mcp.tool(
        name="app_toggle_proactive",
        title="App Toggle Proactive Video",
        meta=APP_ONLY_META,
    )
    async def app_toggle_proactive(enabled: bool) -> dict[str, Any]:
        await _run_on_bridge(runtime.live.set_proactive_video(enabled))
        return {"ok": True, "proactive_video": runtime.state.proactive_video}

    @mcp.tool(
        name="app_ack_dispatch",
        title="App Acknowledge Dispatch",
        meta=APP_ONLY_META,
    )
    async def app_ack_dispatch(dispatch_id: str) -> dict[str, Any]:
        return {"ok": runtime.state.ack_dispatch(dispatch_id)}

    @mcp.tool(
        name="app_control_camera",
        title="App Control Phone Camera",
        meta=APP_ONLY_META,
    )
    async def app_control_camera(
        torch: bool | None = None,
        zoom: float | None = None,
    ) -> dict[str, Any]:
        sent = await _run_on_bridge(runtime.control_camera(torch=torch, zoom=zoom))
        return {"ok": sent, "phone_hardware": dict(runtime.state.phone_hardware)}

    @mcp.tool(
        name="app_export_report",
        title="App Export Lab Report",
        meta=APP_ONLY_META,
    )
    async def app_export_report(title: str = "", summary: str = "") -> dict[str, Any]:
        report_path = runtime.state.export_lab_report(title=title, summary=summary)
        return {"ok": True, "report_path": str(report_path)}

    @mcp.tool(
        name="app_new_run",
        title="App Start New Run",
        meta=APP_ONLY_META,
    )
    async def app_new_run(reason: str = "") -> dict[str, Any]:
        info = await _run_on_bridge(runtime.start_new_run(reason=reason))
        return {"ok": True, **info}

    @mcp.tool(
        name="app_set_model_config",
        title="App Set Model Config",
        meta=APP_ONLY_META,
    )
    async def app_set_model_config(
        model: str | None = None,
        thinking_level: str | None = None,
    ) -> dict[str, Any]:
        try:
            result = await _run_on_bridge(
                runtime.live.update_model_config(model=model, thinking_level=thinking_level)
            )
            return {"ok": True, **result}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

    return mcp
