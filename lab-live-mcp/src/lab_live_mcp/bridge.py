from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections import deque
from typing import Any

from fastapi import FastAPI, File, Form, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from .config import LabConfig, generate_qr_svg
from .live_session import (
    THINKING_LEVELS,
    GeminiLiveManager,
    get_model_profile,
    list_available_models,
)
from .state import CaptureRecord, LabStateStore

logger = logging.getLogger("lab_live_mcp.bridge")


class DispatchBody(BaseModel):
    summary: str
    user_request: str
    capture_path: str | None = None


class CaptureBase64Body(BaseModel):
    image_base64: str
    label: str = "manual"
    mime_type: str = "image/jpeg"
    width: int | None = None
    height: int | None = None
    request_id: str | None = None
    thumbnail_data_uri: str | None = None


class ModelConfigBody(BaseModel):
    model: str | None = None
    thinking_level: str | None = None


class TelemetryEventBody(BaseModel):
    source: str = "external"
    category: str = "telemetry"
    severity: str = "info"  # "info" | "warning" | "high" | "critical"
    summary: str
    detail: str = ""
    file_name: str | None = None
    file_path: str | None = None
    trigger_hd_capture: bool = False
    speak_message: str | None = None
    create_dispatch: bool = False
    notify_live: bool = False


_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


class LabBridgeRuntime:
    """Shared runtime coordinating phone WebSockets, Gemini 4 Live, and MCP Server."""

    def __init__(self, config: LabConfig | None = None) -> None:
        self.config = config or LabConfig.from_env()
        profile = get_model_profile(self.config.gemini_live_model)
        thinking = (self.config.gemini_thinking_level or "MINIMAL").upper()
        if thinking not in THINKING_LEVELS:
            thinking = "MINIMAL"
        self.state = LabStateStore(
            self.config.runs_dir,
            active_model=profile["id"],
            thinking_level=thinking,
            output_modality=profile["output_modality"],
        )
        self._phone_ws: WebSocket | None = None
        self._ws_lock = asyncio.Lock()
        self._out_audio: deque[bytes] = deque(maxlen=64)
        self._out_events: deque[dict[str, Any]] = deque(maxlen=128)
        self._out_wakeup = asyncio.Event()
        self._phone_sender_task: asyncio.Task[None] | None = None
        self.qr_svg = generate_qr_svg(self.config.phone_url)
        self.live = GeminiLiveManager(
            config=self.config,
            state=self.state,
            on_audio_out=self.send_audio_to_phone,
            on_event_out=self.send_event_to_phone,
            on_request_hd_capture=self.request_hd_capture_path,
        )

    def _stop_phone_sender(self) -> None:
        if self._phone_sender_task and not self._phone_sender_task.done():
            self._phone_sender_task.cancel()
        self._phone_sender_task = None
        self._out_audio.clear()
        self._out_events.clear()
        self._out_wakeup.clear()

    async def _phone_sender_loop(self, ws: WebSocket) -> None:
        """Single-writer non-blocking outbound pump so slow phone Wi-Fi never stalls Gemini Live."""
        try:
            while self._phone_ws is ws:
                if not self._out_events and not self._out_audio:
                    self._out_wakeup.clear()
                    await self._out_wakeup.wait()
                    continue

                if self._out_events:
                    payload = self._out_events.popleft()
                    await ws.send_text(json.dumps(payload, ensure_ascii=False))
                    continue

                if self._out_audio:
                    # Coalesce adjacent small PCM chunks up to 9600 bytes (~200ms @ 24kHz) to cut Wi-Fi overhead
                    first = self._out_audio.popleft()
                    if self._out_audio and len(first) < 9600:
                        buf = bytearray(first)
                        while self._out_audio and len(buf) + len(self._out_audio[0]) <= 9600:
                            buf.extend(self._out_audio.popleft())
                        await ws.send_bytes(bytes(buf))
                    else:
                        await ws.send_bytes(first)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("Phone WS outbound sender ended: %s", exc)

    async def attach_phone(self, ws: WebSocket, client_info: str = "") -> None:
        async with self._ws_lock:
            self._stop_phone_sender()
            self._phone_ws = ws
            self.state.phone_connected = True
            self.state.phone_client_info = client_info
            self.state.bump_version()
            self._phone_sender_task = asyncio.create_task(
                self._phone_sender_loop(ws),
                name="phone-ws-sender",
            )
        self.state.add_transcript("system", f"Phone connected ({client_info or 'mobile browser'}).")
        await self.live.start()

    async def detach_phone(self, ws: WebSocket) -> None:
        was_active = False
        async with self._ws_lock:
            if self._phone_ws is ws:
                was_active = True
                self._stop_phone_sender()
                self._phone_ws = None
                self.state.phone_connected = False
                self.state.bump_version()
        if was_active:
            self.state.add_transcript("system", "Phone disconnected.")
            await self.live.stop()

    async def send_audio_to_phone(self, pcm_bytes: bytes) -> None:
        if self._phone_ws is None or not pcm_bytes:
            return
        self._out_audio.append(pcm_bytes)
        self._out_wakeup.set()

    async def send_event_to_phone(self, payload: dict[str, Any]) -> None:
        if self._phone_ws is None:
            return
        ev_type = payload.get("type")
        # Immediately flush queued outbound audio on barge-in or run reset so phone stops talking instantly
        if ev_type in ("interrupted", "new_run"):
            self._out_audio.clear()
        # Coalesce rapid streaming transcript updates for the same bubble id
        if (
            ev_type == "transcript"
            and payload.get("id")
            and self._out_events
            and self._out_events[-1].get("type") == "transcript"
            and self._out_events[-1].get("id") == payload.get("id")
        ):
            self._out_events[-1] = payload
        else:
            self._out_events.append(payload)
        self._out_wakeup.set()

    async def request_hd_capture(self, label: str = "manual", timeout: float = 8.0) -> CaptureRecord | None:
        if not self.state.phone_connected or self._phone_ws is None:
            return None
        request_id, fut = self.state.create_capture_waiter()
        await self.send_event_to_phone(
            {"type": "capture_hd", "request_id": request_id, "label": label}
        )
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self.state.cancel_capture_waiter(request_id)
            return None

    async def request_hd_capture_path(self, label: str = "auto") -> str | None:
        rec = await self.request_hd_capture(label=label, timeout=6.0)
        return rec.file_path if rec else None

    async def control_camera(
        self,
        torch: bool | None = None,
        zoom: float | None = None,
    ) -> bool:
        if not self.state.phone_connected or self._phone_ws is None:
            return False
        payload: dict[str, Any] = {"type": "camera_control"}
        if torch is not None:
            payload["torch"] = bool(torch)
        if zoom is not None:
            payload["zoom"] = float(zoom)
        await self.send_event_to_phone(payload)
        return True

    async def start_new_run(self, reason: str = "") -> dict[str, str]:
        prev_run_dir = str(self.state.run_dir)
        new_run_id = self.state.start_new_run(reason=reason)
        await self.live.reset_session_memory()
        await self.send_event_to_phone(
            {
                "type": "new_run",
                "run_id": new_run_id,
                "previous_run_dir": prev_run_dir,
            }
        )
        return {
            "new_run_id": new_run_id,
            "new_run_dir": str(self.state.run_dir),
            "previous_run_dir": prev_run_dir,
        }


def create_bridge_app(runtime: LabBridgeRuntime) -> FastAPI:
    app = FastAPI(title="Lab Live MCP Bridge", version="0.1.0")

    @app.get("/", response_class=HTMLResponse)
    async def phone_index() -> HTMLResponse:
        html_path = runtime.config.phone_pwa_dir / "index.html"
        if not html_path.exists():
            return HTMLResponse("<h1>phone_pwa/index.html not found</h1>", status_code=404)
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        profile = get_model_profile(runtime.state.active_model)
        return {
            "ok": True,
            "run_id": runtime.state.run_id,
            "phone_url": runtime.config.phone_url,
            "model": runtime.state.active_model,
            "thinking_level": runtime.state.thinking_level,
            "output_modality": runtime.state.output_modality,
            "supports_proactive_video": profile["supports_proactive_video"],
            "has_api_key": runtime.config.has_api_key,
            "phone_connected": runtime.state.phone_connected,
            "live_connected": runtime.state.live_connected,
            "live_mode": runtime.state.live_mode,
        }

    @app.get("/api/state")
    async def get_state(limit: int = 20) -> dict[str, Any]:
        profile = get_model_profile(runtime.state.active_model)
        return {
            "phone_url": runtime.config.phone_url,
            "has_api_key": runtime.config.has_api_key,
            "supports_proactive_video": profile["supports_proactive_video"],
            "available_models": list_available_models(runtime.state.active_model),
            "thinking_levels": list(THINKING_LEVELS),
            **runtime.state.snapshot(transcript_limit=limit, include_thumbnails=False),
        }

    @app.post("/api/model_config")
    async def set_model_config_http(body: ModelConfigBody) -> JSONResponse:
        try:
            result = await runtime.live.update_model_config(
                model=body.model,
                thinking_level=body.thinking_level,
            )
            return JSONResponse({"ok": True, **result})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.post("/api/captures")
    async def upload_capture_multipart(
        file: UploadFile = File(...),
        label: str = Form("manual"),
        request_id: str | None = Form(None),
        width: int | None = Form(None),
        height: int | None = Form(None),
        thumbnail_data_uri: str | None = Form(None),
    ) -> JSONResponse:
        data = await file.read()
        rec = await asyncio.to_thread(
            runtime.state.save_hd_capture,
            image_bytes=data,
            label=label,
            mime_type=file.content_type or "image/jpeg",
            width=width,
            height=height,
            request_id=request_id,
            thumbnail_data_uri=thumbnail_data_uri,
        )
        await runtime.send_event_to_phone(
            {
                "type": "capture_saved",
                "id": rec.id,
                "label": rec.label,
                "file_path": rec.file_path,
                "size_bytes": rec.size_bytes,
            }
        )
        return JSONResponse(
            {
                "ok": True,
                "id": rec.id,
                "file_path": rec.file_path,
                "size_bytes": rec.size_bytes,
            }
        )

    @app.post("/api/captures/base64")
    async def upload_capture_base64(body: CaptureBase64Body) -> JSONResponse:
        raw = body.image_base64.split(",", 1)[-1]
        data = base64.b64decode(raw)
        rec = await asyncio.to_thread(
            runtime.state.save_hd_capture,
            image_bytes=data,
            label=body.label,
            mime_type=body.mime_type,
            width=body.width,
            height=body.height,
            request_id=body.request_id,
            thumbnail_data_uri=body.thumbnail_data_uri,
        )
        return JSONResponse(
            {
                "ok": True,
                "id": rec.id,
                "file_path": rec.file_path,
                "size_bytes": rec.size_bytes,
            }
        )

    @app.post("/api/dispatch")
    async def manual_dispatch(body: DispatchBody) -> dict[str, Any]:
        req = runtime.state.add_dispatch(
            summary=body.summary,
            user_request=body.user_request,
            capture_path=body.capture_path,
        )
        return {"ok": True, "id": req.id, "timestamp": req.timestamp}

    @app.post("/api/telemetry/event")
    async def ingest_telemetry_event(body: TelemetryEventBody, request: Request) -> JSONResponse:
        """Hardware-agnostic local webhook for external instrument MCPs (serial, scope, CAN, ROS2)."""
        client_host = request.client.host if request.client else ""
        if client_host not in _LOOPBACK_HOSTS:
            return JSONResponse(
                {"ok": False, "error": "Telemetry event webhook is restricted to localhost clients."},
                status_code=403,
            )

        severity = (body.severity or "info").strip().lower()
        saved_file = body.file_path.strip() if body.file_path else None
        if not saved_file and body.detail.strip():
            ext = ".log"
            label = body.file_name or f"{body.category}_{body.source}"
            if body.file_name and "." in body.file_name:
                dot = body.file_name.rfind(".")
                label = body.file_name[:dot]
                ext = body.file_name[dot:]
            saved_path = runtime.state.save_telemetry_artifact(
                content=body.detail,
                label=label,
                ext=ext,
            )
            saved_file = str(saved_path)

        capture_path: str | None = None
        if body.trigger_hd_capture and runtime.state.phone_connected:
            rec = await runtime.request_hd_capture(label=f"evt_{body.source}", timeout=5.0)
            if rec is not None:
                capture_path = rec.file_path

        note_text = f"[{body.source}:{severity.upper()}] {body.summary.strip()}"
        if capture_path:
            note_text += f" (HD capture: {capture_path})"
        note_rec = runtime.state.add_telemetry_note(
            note=note_text,
            category=body.category or "telemetry",
            file_path=saved_file,
        )

        if severity in ("high", "critical"):
            runtime.state.add_transcript("alert", note_text)
            await runtime.send_event_to_phone(
                {
                    "type": "alert",
                    "severity": severity,
                    "observation": f"[{body.source}] {body.summary.strip()}",
                    "capture_path": capture_path,
                    "file_path": saved_file,
                }
            )

        spoken = False
        if body.speak_message and body.speak_message.strip():
            await runtime.live.speak(body.speak_message.strip())
            spoken = True
        elif body.notify_live:
            await runtime.live.send_text(f"[Telemetry:{body.category}] {note_text}")

        dispatch_id: str | None = None
        if body.create_dispatch:
            req_body = body.summary.strip()
            if saved_file:
                req_body += f"\nTelemetry log: {saved_file}"
            if body.detail.strip():
                req_body += f"\n\nExcerpt:\n{body.detail.strip()[-1200:]}"
            disp = runtime.state.add_dispatch(
                summary=f"[{body.source}] {body.summary.strip()[:48]}",
                user_request=req_body,
                capture_path=capture_path,
            )
            dispatch_id = disp.id

        return JSONResponse(
            {
                "ok": True,
                "run_id": runtime.state.run_id,
                "note_id": note_rec.id,
                "telemetry_file": saved_file,
                "capture_path": capture_path,
                "spoken": spoken,
                "dispatch_id": dispatch_id,
            }
        )

    @app.websocket("/ws/phone")
    async def phone_ws(ws: WebSocket) -> None:
        await ws.accept()
        ua = ws.headers.get("user-agent", "")[:80]
        await runtime.attach_phone(ws, client_info=ua)
        await runtime.send_event_to_phone(
            {
                "type": "status",
                "run_id": runtime.state.run_id,
                "model": runtime.state.active_model,
                "thinking_level": runtime.state.thinking_level,
                "output_modality": runtime.state.output_modality,
                "has_api_key": runtime.config.has_api_key,
                "live_mode": runtime.state.live_mode,
                "live_connected": runtime.state.live_connected,
                "proactive_video": runtime.state.proactive_video,
            }
        )
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    payload: bytes = msg["bytes"]
                    if len(payload) < 2:
                        continue
                    kind = payload[0]
                    body = payload[1:]
                    if kind == 0x01:
                        await runtime.live.send_audio(body)
                    elif kind == 0x02:
                        await runtime.live.send_video(body)
                elif msg.get("text"):
                    data = json.loads(msg["text"])
                    mtype = data.get("type")
                    if mtype == "ping":
                        await runtime.send_event_to_phone({"type": "pong", "ts": data.get("ts")})
                    elif mtype == "audio_end":
                        await runtime.live.send_audio_end()
                    elif mtype == "text" and data.get("text"):
                        await runtime.live.send_text(str(data["text"]))
                    elif mtype == "dispatch" and data.get("user_request"):
                        req = runtime.state.add_dispatch(
                            summary=str(data.get("summary") or str(data["user_request"])[:48]),
                            user_request=str(data["user_request"]),
                            capture_path=data.get("capture_path"),
                        )
                        await runtime.send_event_to_phone(
                            {"type": "dispatch_ack", "id": req.id, "summary": req.summary}
                        )
                    elif mtype == "toggle_proactive":
                        await runtime.live.set_proactive_video(bool(data.get("enabled", False)))
                    elif mtype == "set_model_config":
                        try:
                            await runtime.live.update_model_config(
                                model=data.get("model"),
                                thinking_level=data.get("thinking_level"),
                            )
                        except ValueError as exc:
                            await runtime.send_event_to_phone({"type": "error", "message": str(exc)})
                    elif mtype == "phone_state":
                        runtime.state.update_phone_state(data)
        except WebSocketDisconnect:
            pass
        finally:
            await runtime.detach_phone(ws)

    return app
