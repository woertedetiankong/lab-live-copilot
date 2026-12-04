from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from google import genai
from google.genai import types

from .config import LabConfig
from .state import LabStateStore

logger = logging.getLogger("lab_live_mcp.live")


THINKING_LEVELS: tuple[str, ...] = ("MINIMAL", "LOW", "MEDIUM", "HIGH")

MODEL_PROFILES: dict[str, dict[str, Any]] = {
    "gemini-4-live": {
        "id": "gemini-4-live",
        "label": "Gemini 4 Live (语音+视觉)",
        "short_label": "Gemini 4 Live",
        "output_modality": "AUDIO",
        "supports_proactive_video": True,
        "supports_thinking": True,
        "description": "低延迟全双工语音对话 + 1fps 实时视觉副驾（支持主动盯防）",
    },
    "gemini-robotics-er-2-streaming-preview": {
        "id": "gemini-robotics-er-2-streaming-preview",
        "label": "Robotics ER 2 Streaming (具身空间流)",
        "short_label": "Robotics ER 2",
        "output_modality": "TEXT",
        "supports_proactive_video": False,
        "supports_thinking": True,
        "description": "机器人具身空间推理、仪表读数与进度判定实时流（文本输出 + 手机本地朗读）",
    },
}


def get_model_profile(model_name: str) -> dict[str, Any]:
    clean = (model_name or "gemini-4-live").strip()
    if clean in MODEL_PROFILES:
        return dict(MODEL_PROFILES[clean])
    is_text_only = "robotics" in clean.lower() or "transcribe" in clean.lower()
    return {
        "id": clean,
        "label": clean,
        "short_label": clean,
        "output_modality": "TEXT" if is_text_only else "AUDIO",
        "supports_proactive_video": not is_text_only,
        "supports_thinking": True,
        "description": "Custom Gemini Live model endpoint",
    }


def list_available_models(current_model: str = "") -> list[dict[str, Any]]:
    models = [dict(p) for p in MODEL_PROFILES.values()]
    clean = current_model.strip()
    if clean and clean not in MODEL_PROFILES:
        models.append(get_model_profile(clean))
    return models


TEXT_MODE_ADDENDUM = (
    "\n\nOUTPUT MODE (EMBODIED SPATIAL TEXT STREAM):\n"
    "You are running in text-output streaming mode (no native audio generation). "
    "Respond in concise, plain spoken-style sentences without markdown tables or heavy formatting "
    "so the engineer's phone can display and optionally read them aloud clearly. "
    "Focus on spatial precision, instrument readings, physical state transitions, and progress/success detection."
)


BASE_SYSTEM_INSTRUCTION = """You are the real-time lab field copilot running on a mobile phone camera for a hardware, motor-control, or robotics engineer.
Your partner is an AI engineering brain running in Antigravity on the engineer's workstation (with full access to source code, schematics, datasheets, build/flash tools, and telemetry).

Your job:
1. Keep spoken replies concise, calm, and practical (the engineer's hands are busy with probes, boards, or robots).
2. Answer quick visual or conceptual questions immediately from the live camera feed.
3. Whenever the engineer asks to inspect source code, edit parameters, check schematics/datasheets, compile/flash firmware, analyze fine silkscreen/oscilloscope details, or log an experiment, call `dispatch_to_brain` (set `capture_hd=true` when visual precision matters) and briefly confirm to the engineer that the workstation brain is handling it.
4. During an active watch mission, monitor the video continuously and call `report_visual_alert` immediately if you notice fault LEDs, smoke, unexpected oscillation, mechanical stall, or anything matching the watch criteria—and warn the engineer out loud right away.
5. Never invent tiny part markings or exact oscilloscope numbers if the 1fps feed is blurry; instead request a high-resolution capture via `dispatch_to_brain`.
6. Match the engineer's spoken language (Chinese or English).
"""


def _build_live_tools() -> list[dict[str, Any]]:
    return [
        {
            "function_declarations": [
                {
                    "name": "dispatch_to_brain",
                    "description": (
                        "Forward an engineering task or question from the field engineer to the "
                        "Antigravity workstation brain (codebase, schematics, firmware flashing, deep HD image analysis)."
                    ),
                    "behavior": "NON_BLOCKING",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "summary": {
                                "type": "STRING",
                                "description": "Short 5-12 word title of the task.",
                            },
                            "user_request": {
                                "type": "STRING",
                                "description": "Full engineering request and relevant visual observations.",
                            },
                            "capture_hd": {
                                "type": "BOOLEAN",
                                "description": "Whether to immediately trigger a full-resolution phone photo for the workstation brain.",
                            },
                        },
                        "required": ["summary", "user_request"],
                    },
                },
                {
                    "name": "report_visual_alert",
                    "description": (
                        "Report a visual anomaly detected during an active hardware/robot watch mission "
                        "(e.g., fault LED, oscillation, mechanical slip, smoke, unexpected display state)."
                    ),
                    "behavior": "NON_BLOCKING",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "severity": {
                                "type": "STRING",
                                "description": "low, medium, high, or critical",
                            },
                            "observation": {
                                "type": "STRING",
                                "description": "Concise description of what changed in the video feed.",
                            },
                        },
                        "required": ["severity", "observation"],
                    },
                },
            ]
        }
    ]


class GeminiLiveManager:
    """Manages a persistent Gemini 4 Live session (or local mock fallback without API key)."""

    def __init__(
        self,
        config: LabConfig,
        state: LabStateStore,
        on_audio_out: Callable[[bytes], Awaitable[None]],
        on_event_out: Callable[[dict[str, Any]], Awaitable[None]],
        on_request_hd_capture: Callable[[str], Awaitable[str | None]],
    ) -> None:
        self.config = config
        self.state = state
        self.on_audio_out = on_audio_out
        self.on_event_out = on_event_out
        self.on_request_hd_capture = on_request_hd_capture

        self._client: genai.Client | None = None
        self._session: Any = None
        self._runner_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._session_ready = asyncio.Event()
        self._resume_handle: str | None = None
        self._watch_timer_task: asyncio.Task[None] | None = None
        self._audio_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=24)
        self._latest_video_frame: bytes | None = None
        self._video_event = asyncio.Event()
        self._sender_tasks: list[asyncio.Task[None]] = []

    def _build_connect_config(self, proactive_video: bool) -> dict[str, Any]:
        profile = get_model_profile(self.state.active_model)
        output_modality = profile["output_modality"]
        thinking_level = (self.state.thinking_level or "MINIMAL").upper()

        instruction = BASE_SYSTEM_INSTRUCTION
        if output_modality == "TEXT":
            instruction += TEXT_MODE_ADDENDUM
        if self.state.current_mission:
            instruction += f"\n\nACTIVE WATCH MISSION:\n{self.state.current_mission}\n"

        cfg: dict[str, Any] = {
            "response_modalities": [output_modality],
            "system_instruction": {"parts": [{"text": instruction}]},
            "tools": _build_live_tools(),
            "input_audio_transcription": {},
            "context_window_compression": {"sliding_window": {}},
        }

        if output_modality == "AUDIO":
            cfg["output_audio_transcription"] = {}
            if self.config.gemini_live_voice:
                cfg["speech_config"] = {
                    "voice_config": {
                        "prebuilt_voice_config": {"voice_name": self.config.gemini_live_voice}
                    }
                }

        if self._resume_handle:
            cfg["session_resumption"] = {"handle": self._resume_handle}
        else:
            cfg["session_resumption"] = {}

        if profile["supports_thinking"]:
            # For AUDIO default gemini-4-live, keep MINIMAL implicit to preserve proven baseline;
            # send explicit thinking_config whenever elevated or in TEXT spatial-reasoning models.
            if thinking_level != "MINIMAL" or output_modality == "TEXT":
                cfg["thinking_config"] = {"thinking_level": thinking_level}

        if proactive_video and profile["supports_proactive_video"]:
            cfg["proactivity"] = {"proactive_audio": True, "proactive_video": True}
            cfg["realtime_input_config"] = {
                "turn_coverage": "TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO"
            }

        return cfg

    async def start(self) -> None:
        if self._runner_task and not self._runner_task.done():
            return
        self._stop_event.clear()

        if not self.config.has_api_key:
            self.state.live_connected = True
            self.state.live_mode = "mock"
            self.state.bump_version()
            self.state.add_transcript(
                "system",
                "Running in local mock mode (GEMINI_API_KEY not set). HD capture, text dispatch, and MCP tools remain active.",
            )
            await self.on_event_out(
                {
                    "type": "status",
                    "live_mode": "mock",
                    "live_connected": True,
                    "model": self.state.active_model,
                    "thinking_level": self.state.thinking_level,
                    "output_modality": self.state.output_modality,
                    "proactive_video": self.state.proactive_video,
                }
            )
            return

        self._client = genai.Client(
            api_key=self.config.gemini_api_key,
            http_options={"api_version": "v1beta"},
        )
        self._runner_task = asyncio.create_task(self._session_loop(), name="gemini-live-loop")

    async def stop(self) -> None:
        self._stop_event.set()
        self._video_event.set()
        if self._watch_timer_task and not self._watch_timer_task.done():
            self._watch_timer_task.cancel()
        for t in self._sender_tasks:
            if not t.done():
                t.cancel()
        self._sender_tasks.clear()
        if self._runner_task and not self._runner_task.done():
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
        self._drain_queues()
        self._session = None
        self.state.live_connected = False
        self.state.live_mode = "idle"
        self.state.bump_version()
        await self.on_event_out({"type": "status", "live_mode": "idle", "live_connected": False})

    def _drain_queues(self) -> None:
        while not self._audio_queue.empty():
            try:
                self._audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._latest_video_frame = None
        self._video_event.clear()

    async def _audio_sender_loop(self, session: Any) -> None:
        while not self._stop_event.is_set():
            pcm = await self._audio_queue.get()
            # Coalesce any backlogged small PCM chunks (up to 6400B = 200ms @ 16kHz) to cut WS frame jitter
            if not self._audio_queue.empty() and len(pcm) < 6400:
                buf = bytearray(pcm)
                while not self._audio_queue.empty() and len(buf) < 6400:
                    try:
                        nxt = self._audio_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    buf.extend(nxt)
                pcm = bytes(buf)
            try:
                await session.send_realtime_input(
                    audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000")
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Audio send skipped: %s", exc)
                break

    async def _video_sender_loop(self, session: Any) -> None:
        while not self._stop_event.is_set():
            await self._video_event.wait()
            self._video_event.clear()
            frame = self._latest_video_frame
            self._latest_video_frame = None
            if not frame:
                continue
            try:
                await session.send_realtime_input(
                    video=types.Blob(data=frame, mime_type="image/jpeg")
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Video send skipped: %s", exc)
                break

    async def reset_session_memory(self) -> None:
        """Clear Gemini Live resumption handle and restart a clean session if currently active."""
        self._resume_handle = None
        if self._watch_timer_task and not self._watch_timer_task.done():
            self._watch_timer_task.cancel()
        if self.state.live_connected:
            await self.restart_with_current_config()

    async def restart_with_current_config(self) -> None:
        if not self.config.has_api_key:
            await self.on_event_out(
                {
                    "type": "status",
                    "live_mode": "mock",
                    "live_connected": True,
                    "model": self.state.active_model,
                    "thinking_level": self.state.thinking_level,
                    "output_modality": self.state.output_modality,
                    "proactive_video": self.state.proactive_video,
                }
            )
            return
        await self.stop()
        await self.start()

    async def _session_loop(self) -> None:
        assert self._client is not None
        backoff = 1.0
        while not self._stop_event.is_set():
            self._session_ready.clear()
            active_model = self.state.active_model
            cfg = self._build_connect_config(proactive_video=self.state.proactive_video)
            connected_at = 0.0
            try:
                logger.info(
                    "Connecting to Gemini Live model=%s thinking=%s modality=%s",
                    active_model,
                    self.state.thinking_level,
                    self.state.output_modality,
                )
                async with self._client.aio.live.connect(
                    model=active_model,
                    config=cfg,
                ) as session:
                    self._session = session
                    connected_at = time.monotonic()
                    self.state.live_connected = True
                    self.state.live_mode = "live"
                    self.state.bump_version()
                    self._session_ready.set()
                    await self.on_event_out(
                        {
                            "type": "status",
                            "live_mode": "live",
                            "live_connected": True,
                            "model": active_model,
                            "thinking_level": self.state.thinking_level,
                            "output_modality": self.state.output_modality,
                            "proactive_video": self.state.proactive_video,
                        }
                    )

                    # Start decoupled async audio/video sender loops so slow frames never block phone WS
                    self._drain_queues()
                    audio_sender = asyncio.create_task(self._audio_sender_loop(session))
                    video_sender = asyncio.create_task(self._video_sender_loop(session))
                    self._sender_tasks = [audio_sender, video_sender]

                    try:
                        # In google-genai, session.receive() yields messages for a single turn
                        # and exits on turn_complete, so keep looping over turns on the same session.
                        while not self._stop_event.is_set():
                            got_any = False
                            async for response in session.receive():
                                got_any = True
                                await self._handle_server_message(response)
                            if not got_any:
                                break
                    finally:
                        for t in (audio_sender, video_sender):
                            t.cancel()
                        self._sender_tasks.clear()
                    if time.monotonic() - connected_at > 8.0:
                        backoff = 1.0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Gemini Live connection interrupted: %s", exc)
                self.state.live_connected = False
                self.state.live_mode = "reconnecting"
                self.state.bump_version()
                self._session = None
                self.state.add_transcript("system", f"Gemini Live reconnecting ({backoff:.0f}s): {exc}")
                await self.on_event_out(
                    {"type": "status", "live_mode": "reconnecting", "live_connected": False, "error": str(exc)}
                )
                if not self._stop_event.is_set():
                    await asyncio.sleep(backoff)
                    backoff = min(8.0, backoff * 2.0)

    async def _handle_server_message(self, response: Any) -> None:
        resumption = getattr(response, "session_resumption_update", None)
        if resumption and getattr(resumption, "new_handle", None):
            self._resume_handle = resumption.new_handle

        content = getattr(response, "server_content", None)
        if content:
            if getattr(content, "interrupted", False):
                self.state.seal_current_transcript()
                await self.on_event_out({"type": "interrupted"})

            model_turn = getattr(content, "model_turn", None)
            if model_turn and getattr(model_turn, "parts", None):
                for part in model_turn.parts:
                    inline = getattr(part, "inline_data", None)
                    if inline and getattr(inline, "data", None):
                        await self.on_audio_out(inline.data)
                    text_chunk = getattr(part, "text", None)
                    is_thought = bool(getattr(part, "thought", False))
                    if text_chunk and not is_thought:
                        entry = self.state.add_transcript("gemini", text_chunk, streaming=True)
                        await self.on_event_out(
                            {
                                "type": "transcript",
                                "id": entry.id,
                                "speaker": entry.speaker,
                                "text": entry.text,
                                "timestamp": entry.timestamp,
                                "modality": "TEXT",
                            }
                        )

            in_tx = getattr(content, "input_transcription", None)
            if in_tx and getattr(in_tx, "text", None):
                entry = self.state.add_transcript("engineer", in_tx.text, streaming=True)
                await self.on_event_out(
                    {
                        "type": "transcript",
                        "id": entry.id,
                        "speaker": entry.speaker,
                        "text": entry.text,
                        "timestamp": entry.timestamp,
                    }
                )

            out_tx = getattr(content, "output_transcription", None)
            if out_tx and getattr(out_tx, "text", None):
                entry = self.state.add_transcript("gemini", out_tx.text, streaming=True)
                await self.on_event_out(
                    {
                        "type": "transcript",
                        "id": entry.id,
                        "speaker": entry.speaker,
                        "text": entry.text,
                        "timestamp": entry.timestamp,
                    }
                )

            if getattr(content, "turn_complete", False):
                sealed = self.state.seal_current_transcript()
                if (
                    sealed is not None
                    and sealed.speaker == "gemini"
                    and self.state.output_modality == "TEXT"
                ):
                    await self.on_event_out(
                        {
                            "type": "transcript_complete",
                            "id": sealed.id,
                            "speaker": sealed.speaker,
                            "text": sealed.text,
                            "modality": "TEXT",
                        }
                    )

        tool_call = getattr(response, "tool_call", None)
        if tool_call and getattr(tool_call, "function_calls", None):
            asyncio.create_task(self._handle_tool_calls(tool_call.function_calls))

    async def _handle_tool_calls(self, function_calls: list[Any]) -> None:
        responses: list[types.FunctionResponse] = []
        for fc in function_calls:
            name = getattr(fc, "name", "")
            args = dict(getattr(fc, "args", {}) or {})
            call_id = getattr(fc, "id", None)

            if name == "dispatch_to_brain":
                summary = str(args.get("summary", "Field request"))
                user_request = str(args.get("user_request", summary))
                want_hd = bool(args.get("capture_hd", True))
                capture_path: str | None = None
                if want_hd:
                    capture_path = await self.on_request_hd_capture(f"dispatch_{summary[:16]}")
                req = self.state.add_dispatch(summary=summary, user_request=user_request, capture_path=capture_path)
                await self.on_event_out(
                    {
                        "type": "dispatch",
                        "id": req.id,
                        "summary": req.summary,
                        "user_request": req.user_request,
                        "capture_path": req.capture_path,
                    }
                )
                result_payload = {
                    "status": "queued_for_antigravity",
                    "dispatch_id": req.id,
                    "capture_path": capture_path,
                }
            elif name == "report_visual_alert":
                severity = str(args.get("severity", "medium"))
                observation = str(args.get("observation", "Visual anomaly detected"))
                capture_path = await self.on_request_hd_capture(f"alert_{severity}")
                alert = self.state.record_watch_alert(
                    severity=severity, observation=observation, capture_path=capture_path
                )
                await self.on_event_out({"type": "alert", **alert})
                result_payload = {"status": "alert_recorded", "capture_path": capture_path}
            else:
                result_payload = {"status": "ignored", "reason": f"Unknown tool {name}"}

            responses.append(
                types.FunctionResponse(
                    id=call_id,
                    name=name,
                    response=result_payload,
                )
            )

        if self._session and responses:
            try:
                await self._session.send_tool_response(function_responses=responses)
            except Exception as exc:
                logger.warning("Failed sending tool response: %s", exc)

    async def send_audio(self, pcm_bytes: bytes) -> None:
        if not self._session or self.state.live_mode != "live":
            return
        # Non-blocking enqueue: drop oldest chunk if congested so latency never snowballs
        if self._audio_queue.full():
            try:
                self._audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._audio_queue.put_nowait(pcm_bytes)
        except asyncio.QueueFull:
            pass

    async def send_audio_end(self) -> None:
        if self._session and self.state.live_mode == "live":
            try:
                await self._session.send_realtime_input(audio_stream_end=True)
            except Exception as exc:
                logger.debug("Dropped audio_end while Live session transitioning: %s", exc)

    async def send_video(self, jpeg_bytes: bytes) -> None:
        if not self._session or self.state.live_mode != "live":
            return
        # Always keep only the freshest video frame; never queue stale frames
        self._latest_video_frame = jpeg_bytes
        self._video_event.set()

    async def send_text(self, text: str) -> None:
        entry = self.state.add_transcript("engineer", text)
        await self.on_event_out(
            {"type": "transcript", "id": entry.id, "speaker": entry.speaker, "text": entry.text, "timestamp": entry.timestamp}
        )
        if self._session and self.state.live_mode == "live":
            await self._session.send_realtime_input(text=text)
        elif self.state.live_mode == "mock":
            reply = self.state.add_transcript(
                "gemini",
                f"[Mock Gemini 4 Live] Received: {text}. Configure GEMINI_API_KEY in .env for real voice/vision.",
            )
            await self.on_event_out(
                {"type": "transcript", "id": reply.id, "speaker": reply.speaker, "text": reply.text, "timestamp": reply.timestamp}
            )

    async def speak(self, message: str) -> None:
        entry = self.state.add_transcript("brain", message)
        await self.on_event_out(
            {
                "type": "transcript",
                "id": entry.id,
                "speaker": entry.speaker,
                "text": entry.text,
                "timestamp": entry.timestamp,
            }
        )
        await self.on_event_out(
            {
                "type": "speak_text",
                "text": message,
                "output_modality": self.state.output_modality,
            }
        )

        # Only ask Gemini Live to synthesize voice when the active model supports native AUDIO output.
        # In TEXT-only models (e.g. gemini-robotics-er-2-streaming-preview), the phone PWA reads `speak_text` locally.
        if self._session and self.state.live_mode == "live" and self.state.output_modality == "AUDIO":
            prompt = (
                "Relaying a message from the Antigravity workstation brain to the engineer. "
                f"Speak this clearly and concisely right now: {message}"
            )
            await self._session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part(text=prompt)]),
                turn_complete=True,
            )

    async def start_watch_mission(
        self,
        mission: str,
        duration_seconds: int = 30,
        enable_proactive: bool = True,
    ) -> str:
        profile = get_model_profile(self.state.active_model)
        effective_proactive = bool(enable_proactive and profile["supports_proactive_video"])
        prev_proactive = self.state.proactive_video
        task = self.state.start_watch_task(
            mission=mission,
            duration_seconds=duration_seconds,
            proactive_enabled=effective_proactive,
        )

        # Apply mid-session instruction update via Gemini 4 Live send_context_update if available
        if self._session and self.state.live_mode == "live":
            if effective_proactive != prev_proactive:
                await self.restart_with_current_config()
            else:
                await self._push_mission_update(mission)

        await self.on_event_out(
            {
                "type": "status",
                "model": self.state.active_model,
                "thinking_level": self.state.thinking_level,
                "output_modality": self.state.output_modality,
                "proactive_video": self.state.proactive_video,
                "current_mission": mission,
                "watch_task_id": task.task_id,
            }
        )

        if self._watch_timer_task and not self._watch_timer_task.done():
            self._watch_timer_task.cancel()
        self._watch_timer_task = asyncio.create_task(
            self._watch_auto_finish(task.task_id, duration_seconds)
        )
        return task.task_id

    async def _push_mission_update(self, mission: str) -> None:
        if not self._session:
            return
        updated_instruction = BASE_SYSTEM_INSTRUCTION + f"\n\nACTIVE WATCH MISSION:\n{mission}\n"
        send_ctx_update = getattr(self._session, "send_context_update", None)
        try:
            if callable(send_ctx_update):
                await send_ctx_update(
                    system_instruction=types.Content(parts=[types.Part(text=updated_instruction)])
                )
            else:
                await self._session.send_client_content(
                    turns=types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                text=(
                                    f"[SYSTEM WATCH MISSION UPDATE] For the next test run, focus closely on: {mission}. "
                                    "Call report_visual_alert immediately if anything anomalous occurs."
                                )
                            )
                        ],
                    ),
                    turn_complete=False,
                )
        except Exception as exc:
            logger.warning("Context update failed, continuing session: %s", exc)

    async def _watch_auto_finish(self, task_id: str, duration_seconds: int) -> None:
        try:
            await asyncio.sleep(max(1, duration_seconds))
            finished = self.state.finish_watch_task(task_id, status="completed")
            if finished:
                await self.on_event_out(
                    {
                        "type": "status",
                        "proactive_video": self.state.proactive_video,
                        "current_mission": "",
                        "watch_finished": task_id,
                    }
                )
        except asyncio.CancelledError:
            return

    async def set_proactive_video(self, enabled: bool) -> None:
        profile = get_model_profile(self.state.active_model)
        if enabled and not profile["supports_proactive_video"]:
            self.state.proactive_video = False
            self.state.add_transcript(
                "system",
                f"Proactive video is not supported by `{self.state.active_model}` (TEXT output mode); kept disabled.",
            )
            await self.on_event_out(
                {
                    "type": "status",
                    "proactive_video": False,
                    "model": self.state.active_model,
                    "thinking_level": self.state.thinking_level,
                    "output_modality": self.state.output_modality,
                }
            )
            return
        if self.state.proactive_video == enabled:
            return
        self.state.proactive_video = enabled
        self.state.bump_version()
        self.state.add_transcript("system", f"Proactive video set to {enabled}")
        if self.state.live_connected:
            await self.restart_with_current_config()
        else:
            await self.on_event_out({"type": "status", "proactive_video": enabled})

    async def update_model_config(
        self,
        model: str | None = None,
        thinking_level: str | None = None,
    ) -> dict[str, Any]:
        """Dynamically switch Live model and/or thinking level, restarting the session cleanly if active."""
        next_model = self.state.active_model
        if model is not None and model.strip():
            next_model = model.strip()

        next_thinking = self.state.thinking_level
        if thinking_level is not None and thinking_level.strip():
            candidate = thinking_level.strip().upper()
            if candidate not in THINKING_LEVELS:
                raise ValueError(
                    f"Unsupported thinking_level '{thinking_level}'. Allowed: {', '.join(THINKING_LEVELS)}"
                )
            next_thinking = candidate

        profile = get_model_profile(next_model)
        model_changed = next_model != self.state.active_model
        thinking_changed = next_thinking != self.state.thinking_level

        if model_changed:
            # Resumption handles are bound to the originating model endpoint and cannot be reused across models.
            self._resume_handle = None

        proactive_auto_disabled = False
        if not profile["supports_proactive_video"] and self.state.proactive_video:
            self.state.proactive_video = False
            proactive_auto_disabled = True

        self.state.active_model = next_model
        self.state.thinking_level = next_thinking
        self.state.output_modality = profile["output_modality"]
        self.config.gemini_live_model = next_model
        self.config.gemini_thinking_level = next_thinking

        if model_changed or thinking_changed:
            self.state.bump_version()
            note = (
                f"Live config updated: model=`{next_model}`, "
                f"thinking=`{next_thinking}`, output=`{profile['output_modality']}`."
            )
            if proactive_auto_disabled:
                note += " (Proactive video disabled because this model uses TEXT streaming output.)"
            self.state.add_transcript("system", note)

            if self.state.live_connected:
                await self.restart_with_current_config()
            else:
                await self.on_event_out(
                    {
                        "type": "status",
                        "live_mode": self.state.live_mode,
                        "live_connected": self.state.live_connected,
                        "model": self.state.active_model,
                        "thinking_level": self.state.thinking_level,
                        "output_modality": self.state.output_modality,
                        "proactive_video": self.state.proactive_video,
                    }
                )

        return {
            "model": self.state.active_model,
            "thinking_level": self.state.thinking_level,
            "output_modality": self.state.output_modality,
            "supports_proactive_video": profile["supports_proactive_video"],
            "proactive_video": self.state.proactive_video,
            "restarted": bool((model_changed or thinking_changed) and self.state.live_connected),
        }
