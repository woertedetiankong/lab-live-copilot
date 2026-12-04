from __future__ import annotations

import asyncio
import base64
import datetime
import re
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip())[:32].strip("_")
    return cleaned or "capture"


@dataclass(slots=True)
class TranscriptEntry:
    id: str
    timestamp: str
    speaker: str  # "engineer" | "gemini" | "brain" | "system" | "alert"
    text: str


@dataclass(slots=True)
class CaptureRecord:
    id: str
    timestamp: str
    label: str
    file_path: str
    mime_type: str
    size_bytes: int
    width: int | None = None
    height: int | None = None
    thumbnail_data_uri: str | None = None


@dataclass(slots=True)
class DispatchRequest:
    id: str
    timestamp: str
    summary: str
    user_request: str
    capture_path: str | None = None
    acknowledged: bool = False


@dataclass(slots=True)
class WatchTaskRecord:
    task_id: str
    mission: str
    status: str  # "running" | "completed" | "alerted" | "stopped"
    started_at: str
    duration_seconds: int
    proactive_enabled: bool
    ended_at: str | None = None
    alerts: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class TelemetryNote:
    id: str
    timestamp: str
    category: str
    note: str
    file_path: str | None = None


class LabStateStore:
    """In-memory runtime state + structured on-disk lab run storage."""

    def __init__(
        self,
        runs_dir: Path,
        active_model: str = "gemini-4-live",
        thinking_level: str = "MINIMAL",
        output_modality: str = "AUDIO",
    ) -> None:
        self.runs_dir = runs_dir
        self.run_id = datetime.datetime.now().strftime("%Y-%m-%d_run_%H%M%S")
        self.run_dir = self.runs_dir / self.run_id
        self.vision_dir = self.run_dir / "vision"
        self.telemetry_dir = self.run_dir / "telemetry"
        self.transcript_path = self.run_dir / "transcript.md"

        self.vision_dir.mkdir(parents=True, exist_ok=True)
        self.telemetry_dir.mkdir(parents=True, exist_ok=True)
        self._init_transcript_file()

        self.phone_connected: bool = False
        self.phone_client_info: str = ""
        self.phone_hardware: dict[str, Any] = {
            "torch_on": False,
            "torch_supported": False,
            "zoom": 1.0,
            "zoom_supported": False,
            "mic_muted": False,
            "ptt_mode": False,
            "wake_lock": False,
        }
        self.live_connected: bool = False
        self.live_mode: str = "idle"  # "idle" | "live" | "mock"
        self.active_model: str = active_model
        self.thinking_level: str = thinking_level.upper()
        self.output_modality: str = output_modality.upper()
        self.proactive_video: bool = False
        self.current_mission: str = ""
        self.version: int = 1

        self.transcripts: deque[TranscriptEntry] = deque(maxlen=200)
        self._open_transcript_id: str | None = None
        self._open_transcript_written: bool = False
        self.captures: deque[CaptureRecord] = deque(maxlen=50)
        self.dispatches: deque[DispatchRequest] = deque(maxlen=50)
        self.telemetry_notes: deque[TelemetryNote] = deque(maxlen=100)
        self.watch_tasks: dict[str, WatchTaskRecord] = {}
        self.active_watch_id: str | None = None

        self._pending_captures: dict[str, asyncio.Future[CaptureRecord]] = {}

    def bump_version(self) -> int:
        self.version += 1
        return self.version

    def _init_transcript_file(self) -> None:
        if not self.transcript_path.exists():
            header = (
                f"# Lab Run `{self.run_id}`\n\n"
                f"- Created: {utc_now_iso()}\n"
                f"- Vision captures: `vision/`\n"
                f"- Telemetry artifacts: `telemetry/`\n\n"
                f"## Timeline\n\n"
            )
            self.transcript_path.write_text(header, encoding="utf-8")

    def _append_markdown(self, line: str) -> None:
        with self.transcript_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def seal_current_transcript(self) -> TranscriptEntry | None:
        """Finalize any in-progress streaming transcript bubble so the next turn starts a new one."""
        sealed: TranscriptEntry | None = None
        if self._open_transcript_id and not self._open_transcript_written and self.transcripts:
            prev = self.transcripts[-1]
            if prev.id == self._open_transcript_id:
                self._append_markdown(f"- `{prev.timestamp}` **[{prev.speaker}]** {prev.text}")
                self._open_transcript_written = True
                sealed = prev
        self._open_transcript_id = None
        return sealed

    def add_transcript(self, speaker: str, text: str, streaming: bool = False) -> TranscriptEntry:
        clean = text.strip()
        now_iso = utc_now_iso()

        # Merge streaming transcription chunks from the same speaker into one bubble until sealed
        if streaming and self.transcripts and speaker in ("engineer", "gemini"):
            prev = self.transcripts[-1]
            if prev.speaker == speaker and prev.id == self._open_transcript_id:
                sep = "" if (clean and ord(clean[0]) > 127) else " "
                prev.text = (prev.text + sep + clean).strip()
                prev.timestamp = now_iso
                self.version += 1
                return prev

        # Seal previous open streaming bubble before starting a different speaker or non-streaming entry
        if self._open_transcript_id is not None:
            self.seal_current_transcript()

        entry = TranscriptEntry(
            id=uuid.uuid4().hex[:8],
            timestamp=now_iso,
            speaker=speaker,
            text=clean,
        )
        self.transcripts.append(entry)
        self.version += 1
        if streaming and speaker in ("engineer", "gemini"):
            self._open_transcript_id = entry.id
            self._open_transcript_written = False
        else:
            self._append_markdown(f"- `{entry.timestamp}` **[{speaker}]** {clean}")
        return entry

    def create_capture_waiter(self) -> tuple[str, asyncio.Future[CaptureRecord]]:
        request_id = uuid.uuid4().hex[:10]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[CaptureRecord] = loop.create_future()
        self._pending_captures[request_id] = fut
        return request_id, fut

    def cancel_capture_waiter(self, request_id: str) -> None:
        self._pending_captures.pop(request_id, None)

    def save_hd_capture(
        self,
        image_bytes: bytes,
        label: str = "manual",
        mime_type: str = "image/jpeg",
        width: int | None = None,
        height: int | None = None,
        request_id: str | None = None,
        thumbnail_data_uri: str | None = None,
    ) -> CaptureRecord:
        ext = ".png" if "png" in mime_type else ".jpg"
        ts = datetime.datetime.now().strftime("%H%M%S")
        capture_id = uuid.uuid4().hex[:8]
        filename = f"{ts}_{_slug(label)}_{capture_id}{ext}"
        file_path = (self.vision_dir / filename).resolve()
        file_path.write_bytes(image_bytes)

        # Prefer lightweight phone-generated thumbnail; fallback to inline original only when modest (< 220 KB)
        thumb_uri: str | None = None
        if thumbnail_data_uri and thumbnail_data_uri.startswith("data:image/") and len(thumbnail_data_uri) <= 90_000:
            thumb_uri = thumbnail_data_uri
        elif len(image_bytes) <= 220_000:
            b64 = base64.b64encode(image_bytes).decode("ascii")
            thumb_uri = f"data:{mime_type};base64,{b64}"

        record = CaptureRecord(
            id=capture_id,
            timestamp=utc_now_iso(),
            label=label,
            file_path=str(file_path),
            mime_type=mime_type,
            size_bytes=len(image_bytes),
            width=width,
            height=height,
            thumbnail_data_uri=thumb_uri,
        )
        self.captures.append(record)
        self.version += 1
        self._append_markdown(
            f"- `{record.timestamp}` **[capture:{label}]** Saved `{file_path.name}` ({record.size_bytes} bytes)"
        )

        if request_id and request_id in self._pending_captures:
            fut = self._pending_captures.pop(request_id)
            if not fut.done():
                loop = fut.get_loop()
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is loop:
                    fut.set_result(record)
                else:
                    loop.call_soon_threadsafe(
                        lambda f=fut, r=record: f.set_result(r) if not f.done() else None
                    )
        return record

    def add_dispatch(
        self,
        summary: str,
        user_request: str,
        capture_path: str | None = None,
    ) -> DispatchRequest:
        req = DispatchRequest(
            id=uuid.uuid4().hex[:8],
            timestamp=utc_now_iso(),
            summary=summary.strip(),
            user_request=user_request.strip(),
            capture_path=capture_path,
            acknowledged=False,
        )
        self.dispatches.append(req)
        self.version += 1
        extra = f" (capture: `{capture_path}`)" if capture_path else ""
        self._append_markdown(
            f"- `{req.timestamp}` **[dispatch:{req.id}]** {req.summary} — {req.user_request}{extra}"
        )
        return req

    def ack_dispatch(self, dispatch_id: str) -> bool:
        for item in self.dispatches:
            if item.id == dispatch_id:
                item.acknowledged = True
                self.version += 1
                return True
        return False

    def save_telemetry_artifact(
        self,
        content: str,
        label: str = "telemetry",
        ext: str = ".log",
    ) -> Path:
        """Persist a text/log telemetry snippet under `lab_runs/<run_id>/telemetry/`."""
        clean_ext = ext if ext.startswith(".") else f".{ext}"
        ts = datetime.datetime.now().strftime("%H%M%S")
        artifact_id = uuid.uuid4().hex[:6]
        filename = f"{ts}_{_slug(label)}_{artifact_id}{clean_ext}"
        file_path = (self.telemetry_dir / filename).resolve()
        file_path.write_text(content, encoding="utf-8")
        return file_path

    def add_telemetry_note(
        self,
        note: str,
        category: str = "telemetry",
        file_path: str | None = None,
    ) -> TelemetryNote:
        rec = TelemetryNote(
            id=uuid.uuid4().hex[:8],
            timestamp=utc_now_iso(),
            category=category.strip() or "telemetry",
            note=note.strip(),
            file_path=file_path.strip() if file_path else None,
        )
        self.telemetry_notes.append(rec)
        self.version += 1
        file_suffix = f" (`{rec.file_path}`)" if rec.file_path else ""
        self._append_markdown(f"- `{rec.timestamp}` **[{rec.category}]** {rec.note}{file_suffix}")
        return rec

    def start_watch_task(
        self,
        mission: str,
        duration_seconds: int,
        proactive_enabled: bool,
    ) -> WatchTaskRecord:
        task_id = f"watch_{uuid.uuid4().hex[:8]}"
        task = WatchTaskRecord(
            task_id=task_id,
            mission=mission,
            status="running",
            started_at=utc_now_iso(),
            duration_seconds=duration_seconds,
            proactive_enabled=proactive_enabled,
        )
        self.watch_tasks[task_id] = task
        self.active_watch_id = task_id
        self.current_mission = mission
        self.proactive_video = proactive_enabled
        self.version += 1
        self._append_markdown(
            f"- `{task.started_at}` **[watch_start:{task_id}]** ({duration_seconds}s, proactive={proactive_enabled}) {mission}"
        )
        return task

    def record_watch_alert(
        self,
        severity: str,
        observation: str,
        capture_path: str | None = None,
    ) -> dict[str, Any]:
        alert = {
            "timestamp": utc_now_iso(),
            "severity": severity,
            "observation": observation,
            "capture_path": capture_path,
        }
        self.add_transcript("alert", f"[{severity.upper()}] {observation}")
        if self.active_watch_id and self.active_watch_id in self.watch_tasks:
            task = self.watch_tasks[self.active_watch_id]
            task.alerts.append(alert)
            if severity.lower() in ("high", "critical"):
                task.status = "alerted"
        return alert

    def finish_watch_task(self, task_id: str, status: str = "completed") -> WatchTaskRecord | None:
        task = self.watch_tasks.get(task_id)
        if not task:
            return None
        if task.status == "running":
            task.status = status
        task.ended_at = utc_now_iso()
        if self.active_watch_id == task_id:
            self.active_watch_id = None
            self.proactive_video = False
            self.current_mission = ""
        self.version += 1
        self._append_markdown(
            f"- `{task.ended_at}` **[watch_end:{task_id}]** status={task.status}, alerts={len(task.alerts)}"
        )
        return task

    def update_phone_state(self, data: dict[str, Any]) -> None:
        changed = False
        for key in (
            "torch_on",
            "torch_supported",
            "zoom",
            "zoom_supported",
            "mic_muted",
            "ptt_mode",
            "wake_lock",
        ):
            if key in data and self.phone_hardware.get(key) != data[key]:
                self.phone_hardware[key] = data[key]
                changed = True
        if changed:
            self.version += 1

    def start_new_run(self, reason: str = "") -> str:
        """Archive current run on disk without deleting anything and switch to a fresh run directory."""
        self.seal_current_transcript()
        if self.active_watch_id:
            self.finish_watch_task(self.active_watch_id, status="stopped")
        prev_run_id = self.run_id
        self._append_markdown(f"- `{utc_now_iso()}` **[system]** Archived run `{prev_run_id}` and started a new run.")

        # Ensure a distinct run_id even if triggered twice within the same second
        candidate = datetime.datetime.now().strftime("%Y-%m-%d_run_%H%M%S")
        if candidate == prev_run_id:
            candidate = f"{candidate}_{uuid.uuid4().hex[:4]}"

        self.run_id = candidate
        self.run_dir = self.runs_dir / self.run_id
        self.vision_dir = self.run_dir / "vision"
        self.telemetry_dir = self.run_dir / "telemetry"
        self.transcript_path = self.run_dir / "transcript.md"
        self.vision_dir.mkdir(parents=True, exist_ok=True)
        self.telemetry_dir.mkdir(parents=True, exist_ok=True)
        self._init_transcript_file()

        self.proactive_video = False
        self.current_mission = ""
        self.transcripts.clear()
        self._open_transcript_id = None
        self._open_transcript_written = False
        self.captures.clear()
        self.dispatches.clear()
        self.telemetry_notes.clear()
        self.watch_tasks.clear()
        self.active_watch_id = None

        note = f"New run started (previous run `{prev_run_id}` preserved on disk)."
        if reason.strip():
            note += f" Note: {reason.strip()}"
        self.add_transcript("system", note)
        return self.run_id

    def export_lab_report(
        self,
        title: str = "",
        summary: str = "",
        output_path: Path | None = None,
    ) -> Path:
        """Generate a clean Markdown lab debugging report for the current run."""
        self.seal_current_transcript()
        report_title = title.strip() or f"Lab Debugging Report — {self.run_id}"
        target = output_path or (self.run_dir / "lab_report.md")
        target.parent.mkdir(parents=True, exist_ok=True)

        lines: list[str] = [
            f"# {report_title}",
            "",
            f"- **Run ID**: `{self.run_id}`",
            f"- **Exported At**: {utc_now_iso()}",
            f"- **Run Directory**: `{self.run_dir}`",
            f"- **HD Captures**: {len(self.captures)} | **Telemetry Notes**: {len(self.telemetry_notes)} | **Watch Tasks**: {len(self.watch_tasks)}",
            "",
        ]

        if summary.strip():
            lines.extend(["## Executive Summary", "", summary.strip(), ""])

        lines.extend(["## HD Visual Captures", ""])
        if not self.captures:
            lines.append("_No HD captures recorded during this run._")
        else:
            for c in self.captures:
                rel = f"./vision/{Path(c.file_path).name}"
                dims = f"{c.width}x{c.height}" if c.width and c.height else "unknown"
                lines.append(
                    f"### `{c.label}` ({c.timestamp}) — {dims}, {round(c.size_bytes / 1024, 1)} KB"
                )
                lines.append(f"- Local path: `{c.file_path}`")
                lines.append(f"![{c.label}]({rel})")
                lines.append("")

        lines.extend(["## Telemetry & External Instrument Notes", ""])
        if not self.telemetry_notes:
            lines.append("_No external telemetry notes attached._")
        else:
            for n in self.telemetry_notes:
                extra = f" (`{n.file_path}`)" if n.file_path else ""
                lines.append(f"- `{n.timestamp}` **[{n.category}]** {n.note}{extra}")
        lines.append("")

        lines.extend(["## Visual Watch Missions & Alerts", ""])
        if not self.watch_tasks:
            lines.append("_No watch missions executed._")
        else:
            for wt in self.watch_tasks.values():
                lines.append(
                    f"- **`{wt.task_id}`** ({wt.status}, {wt.duration_seconds}s, proactive={wt.proactive_enabled}): {wt.mission}"
                )
                for al in wt.alerts:
                    lines.append(
                        f"  - ALERT `[{al['severity']}]` `{al['timestamp']}`: {al['observation']}"
                    )
        lines.append("")

        lines.extend(["## Conversation & Event Timeline", ""])
        if not self.transcripts:
            lines.append("_No transcripts recorded._")
        else:
            for t in self.transcripts:
                lines.append(f"- `{t.timestamp}` **[{t.speaker}]** {t.text}")
        lines.append("")

        target.write_text("\n".join(lines), encoding="utf-8")
        return target.resolve()

    def snapshot(
        self,
        transcript_limit: int = 20,
        include_thumbnails: bool = False,
        known_capture_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        captures_out: list[dict[str, Any]] = []
        known = known_capture_ids or set()
        for c in list(self.captures)[-10:]:
            d = asdict(c)
            if not include_thumbnails or c.id in known:
                d.pop("thumbnail_data_uri", None)
            captures_out.append(d)

        active_watch = (
            asdict(self.watch_tasks[self.active_watch_id])
            if self.active_watch_id and self.active_watch_id in self.watch_tasks
            else None
        )
        return {
            "version": self.version,
            "run_id": self.run_id,
            "run_dir": str(self.run_dir),
            "vision_dir": str(self.vision_dir),
            "telemetry_dir": str(self.telemetry_dir),
            "transcript_path": str(self.transcript_path),
            "phone_connected": self.phone_connected,
            "phone_client_info": self.phone_client_info,
            "phone_hardware": dict(self.phone_hardware),
            "live_connected": self.live_connected,
            "live_mode": self.live_mode,
            "model": self.active_model,
            "thinking_level": self.thinking_level,
            "output_modality": self.output_modality,
            "proactive_video": self.proactive_video,
            "current_mission": self.current_mission,
            "active_watch": active_watch,
            "transcripts": [asdict(t) for t in list(self.transcripts)[-transcript_limit:]],
            "captures": captures_out,
            "pending_dispatches": [asdict(d) for d in self.dispatches if not d.acknowledged],
            "telemetry_notes": [asdict(n) for n in list(self.telemetry_notes)[-10:]],
        }
