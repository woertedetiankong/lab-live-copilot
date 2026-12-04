from __future__ import annotations

import datetime
import logging
import os
import queue
import re
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import serial
from serial.tools import list_ports

logger = logging.getLogger("serial_monitor_mcp.monitor")


DEFAULT_TRIGGER_PATTERNS: list[str] = [
    "FAULT",
    "OVERCURRENT",
    "HardFault",
    "Assertion",
    "WATCHDOG",
    "OVERVOLTAGE",
    "PANIC",
    "ERROR",
]


def _now_ts() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]


def _iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip())[:32].strip("_")
    return cleaned or "serial"


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


@dataclass(slots=True)
class SerialLine:
    seq: int
    timestamp: str
    text: str

    def format(self, include_timestamps: bool = True) -> str:
        return f"[{self.timestamp}] {self.text}" if include_timestamps else self.text


@dataclass(slots=True)
class TriggerConfig:
    patterns: list[str] = field(default_factory=lambda: list(DEFAULT_TRIGGER_PATTERNS))
    cooldown_seconds: float = 5.0
    auto_capture_hd: bool = True
    speak_alert: bool = True
    create_dispatch: bool = False
    bridge_url: str = field(
        default_factory=lambda: os.getenv("LAB_LIVE_BRIDGE_URL", "https://127.0.0.1:8765").rstrip("/")
    )


@dataclass(slots=True)
class TriggerHit:
    timestamp: str
    port: str
    pattern: str
    line: str
    bridge_delivered: bool
    bridge_response: dict[str, Any] | None = None
    bridge_error: str | None = None


class SerialPortSession:
    """Manages one background reader thread + ring buffer for a physical COM or mock:// port."""

    def __init__(
        self,
        port: str,
        baudrate: int,
        label: str,
        log_file: Path | None,
        on_line: Any,
        max_lines: int = 5000,
    ) -> None:
        self.port = port
        self.baudrate = baudrate
        self.label = label or port
        self.log_file = log_file
        self.is_mock = port.lower().startswith("mock://")
        self._on_line = on_line

        self._lock = threading.Lock()
        self._lines: deque[SerialLine] = deque(maxlen=max_lines)
        self._seq: int = 0
        self._stop_event = threading.Event()
        self._mock_queue: queue.Queue[str] = queue.Queue()
        self._serial: serial.Serial | None = None
        self._thread: threading.Thread | None = None
        self.connected_at = _iso_now()
        self.last_error: str | None = None
        self.bytes_received: int = 0

    def start(self) -> None:
        if self.log_file is not None:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.is_mock:
            self._serial = serial.Serial(
                port=self.port,
                baudrate=self.baudrate,
                timeout=0.25,
                write_timeout=1.0,
            )
        self._thread = threading.Thread(
            target=self._reader_loop,
            name=f"serial-reader-{_slug(self.port)}",
            daemon=True,
        )
        self._thread.start()
        if self.is_mock:
            self.enqueue_mock_line(f"[MOCK] Connected virtual UART `{self.port}` at {self.baudrate} bps")

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_mock:
            try:
                self._mock_queue.put_nowait("")
            except queue.Full:
                pass
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _record_line(self, raw_text: str) -> None:
        text = raw_text.rstrip("\r\n")
        if not text:
            return
        ts = _now_ts()
        with self._lock:
            self._seq += 1
            entry = SerialLine(seq=self._seq, timestamp=ts, text=text)
            self._lines.append(entry)
            self.bytes_received += len(text.encode("utf-8", errors="replace")) + 1
            context_tail = [item.format(True) for item in list(self._lines)[-30:]]

        if self.log_file is not None:
            try:
                with self.log_file.open("a", encoding="utf-8") as f:
                    f.write(entry.format(True) + "\n")
            except OSError as exc:
                logger.warning("Failed writing serial log file %s: %s", self.log_file, exc)

        self._on_line(self, entry, context_tail)

    def _reader_loop(self) -> None:
        if self.is_mock:
            while not self._stop_event.is_set():
                try:
                    line = self._mock_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if self._stop_event.is_set():
                    break
                if line:
                    self._record_line(line)
            return

        assert self._serial is not None
        while not self._stop_event.is_set():
            try:
                raw = self._serial.readline()
                if not raw:
                    continue
                decoded = raw.decode("utf-8", errors="replace")
                self._record_line(decoded)
            except serial.SerialException as exc:
                self.last_error = str(exc)
                logger.warning("Serial read error on %s: %s", self.port, exc)
                break
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("Unexpected serial error on %s: %s", self.port, exc)
                time.sleep(0.2)

    def enqueue_mock_line(self, line: str) -> None:
        if not self.is_mock:
            raise ValueError(f"Port `{self.port}` is a physical serial port, not a mock:// port.")
        self._mock_queue.put(line)

    def write_line(self, data: str, line_ending: str = "\n") -> int:
        payload = (data + line_ending).encode("utf-8")
        if self.is_mock:
            self.enqueue_mock_line(f"[TX] {data}")
            return len(payload)
        if self._serial is None or not self._serial.is_open:
            raise RuntimeError(f"Serial port `{self.port}` is not open.")
        written = self._serial.write(payload)
        self._serial.flush()
        return int(written or 0)

    def read_tail(
        self,
        lines: int = 80,
        pattern: str = "",
        include_timestamps: bool = True,
    ) -> list[str]:
        limit = max(1, min(lines, 1000))
        with self._lock:
            items = list(self._lines)
        if pattern.strip():
            try:
                rx = re.compile(pattern, re.IGNORECASE)
            except re.error:
                rx = re.compile(re.escape(pattern), re.IGNORECASE)
            items = [item for item in items if rx.search(item.text)]
        return [item.format(include_timestamps) for item in items[-limit:]]

    def info(self) -> dict[str, Any]:
        with self._lock:
            line_count = len(self._lines)
            total_seq = self._seq
        return {
            "port": self.port,
            "label": self.label,
            "baudrate": self.baudrate,
            "is_mock": self.is_mock,
            "connected_at": self.connected_at,
            "buffered_lines": line_count,
            "total_lines": total_seq,
            "bytes_received": self.bytes_received,
            "log_file": str(self.log_file) if self.log_file else None,
            "last_error": self.last_error,
        }


class SerialMonitorManager:
    """Manages multiple serial ports, regex fault triggers, and Lab Live Copilot webhook linkage."""

    def __init__(self, http_transport: httpx.BaseTransport | None = None) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, SerialPortSession] = {}
        self.triggers = TriggerConfig()
        self._compiled_triggers: list[tuple[str, re.Pattern[str]]] = []
        self._cooldown_map: dict[tuple[str, str], float] = {}
        self._recent_hits: deque[TriggerHit] = deque(maxlen=50)
        self._http_transport = http_transport
        self._webhook_threads: list[threading.Thread] = []
        self._recompile_triggers()

    def _recompile_triggers(self) -> None:
        compiled: list[tuple[str, re.Pattern[str]]] = []
        for pat in self.triggers.patterns:
            clean = pat.strip()
            if not clean:
                continue
            try:
                rx = re.compile(clean, re.IGNORECASE)
            except re.error:
                rx = re.compile(re.escape(clean), re.IGNORECASE)
            compiled.append((clean, rx))
        self._compiled_triggers = compiled

    def list_ports(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in list_ports.comports():
            out.append(
                {
                    "device": p.device,
                    "name": p.name,
                    "description": p.description,
                    "hwid": p.hwid,
                    "vid": f"0x{p.vid:04X}" if p.vid is not None else None,
                    "pid": f"0x{p.pid:04X}" if p.pid is not None else None,
                    "manufacturer": p.manufacturer,
                    "serial_number": p.serial_number,
                }
            )
        return out

    def connect(
        self,
        port: str,
        baudrate: int = 115200,
        log_file: str = "",
        label: str = "",
    ) -> dict[str, Any]:
        clean_port = port.strip()
        if not clean_port:
            raise ValueError("port is required (e.g., 'COM5', '/dev/ttyUSB0', or 'mock://motor_bench').")

        with self._lock:
            existing = self._sessions.pop(clean_port, None)
        if existing is not None:
            existing.stop()

        log_path = Path(log_file).expanduser().resolve() if log_file.strip() else None
        sess = SerialPortSession(
            port=clean_port,
            baudrate=baudrate,
            label=label.strip() or clean_port,
            log_file=log_path,
            on_line=self._handle_incoming_line,
        )
        sess.start()
        with self._lock:
            self._sessions[clean_port] = sess
        return sess.info()

    def disconnect(self, port: str | None = None) -> list[str]:
        removed: list[str] = []
        with self._lock:
            if port and port.strip():
                sess = self._sessions.pop(port.strip(), None)
                targets = [sess] if sess else []
            else:
                targets = list(self._sessions.values())
                self._sessions.clear()
        for sess in targets:
            sess.stop()
            removed.append(sess.port)
        return removed

    def _resolve_session(self, port: str | None) -> SerialPortSession:
        with self._lock:
            if port and port.strip():
                sess = self._sessions.get(port.strip())
                if not sess:
                    raise KeyError(f"Serial port `{port}` is not connected.")
                return sess
            if len(self._sessions) == 1:
                return next(iter(self._sessions.values()))
            if not self._sessions:
                raise KeyError("No serial ports connected. Call `serial_connect` first.")
            raise ValueError(
                f"Multiple ports connected ({', '.join(self._sessions.keys())}); specify `port` explicitly."
            )

    def read_tail(
        self,
        port: str | None = None,
        lines: int = 80,
        pattern: str = "",
        include_timestamps: bool = True,
    ) -> dict[str, Any]:
        sess = self._resolve_session(port)
        out = sess.read_tail(lines=lines, pattern=pattern, include_timestamps=include_timestamps)
        return {
            "port": sess.port,
            "label": sess.label,
            "returned_lines": len(out),
            "pattern": pattern or None,
            "lines": out,
        }

    def emit_mock_line(self, line: str, port: str = "mock://motor_bench") -> dict[str, Any]:
        sess = self._resolve_session(port)
        sess.enqueue_mock_line(line)
        return {"ok": True, "port": sess.port, "emitted": line}

    def send_line(
        self,
        port: str,
        data: str,
        line_ending: str = "\n",
        confirm_write: bool = False,
    ) -> dict[str, Any]:
        if not confirm_write:
            return {
                "ok": False,
                "blocked": True,
                "error": (
                    "Serial monitor is read-only by default to protect hardware. "
                    "Verify physical safety (call `live_confirm_safety` for power/motor boards) "
                    "and re-call with `confirm_write=True` to transmit."
                ),
            }
        sess = self._resolve_session(port)
        nbytes = sess.write_line(data=data, line_ending=line_ending)
        return {"ok": True, "port": sess.port, "bytes_written": nbytes, "sent": data}

    def set_triggers(
        self,
        patterns: list[str] | None = None,
        cooldown_seconds: float | None = None,
        auto_capture_hd: bool | None = None,
        speak_alert: bool | None = None,
        create_dispatch: bool | None = None,
        bridge_url: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if patterns is not None:
                self.triggers.patterns = [p.strip() for p in patterns if p.strip()]
                self._recompile_triggers()
            if cooldown_seconds is not None:
                self.triggers.cooldown_seconds = max(0.2, float(cooldown_seconds))
            if auto_capture_hd is not None:
                self.triggers.auto_capture_hd = bool(auto_capture_hd)
            if speak_alert is not None:
                self.triggers.speak_alert = bool(speak_alert)
            if create_dispatch is not None:
                self.triggers.create_dispatch = bool(create_dispatch)
            if bridge_url is not None and bridge_url.strip():
                self.triggers.bridge_url = bridge_url.strip().rstrip("/")
            return asdict(self.triggers)

    def _post_bridge_event(self, payload: dict[str, Any]) -> tuple[bool, dict[str, Any] | None, str | None]:
        base = self.triggers.bridge_url.rstrip("/")
        candidates = [base]
        if base.startswith("https://") and _is_loopback_url(base) and self._http_transport is None:
            candidates.append("http://" + base[len("https://") :])

        last_err: str | None = None
        for url_base in candidates:
            endpoint = f"{url_base}/api/telemetry/event"
            verify = False if (url_base.startswith("https://") and _is_loopback_url(url_base)) else True
            try:
                client_kwargs: dict[str, Any] = {"timeout": 8.0, "verify": verify}
                if self._http_transport is not None:
                    client_kwargs["transport"] = self._http_transport
                with httpx.Client(**client_kwargs) as client:
                    resp = client.post(endpoint, json=payload)
                if resp.status_code < 300:
                    return True, resp.json(), None
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
            except Exception as exc:
                last_err = str(exc)
        return False, None, last_err

    def push_snapshot(
        self,
        port: str | None = None,
        lines: int = 50,
        summary: str = "Serial log snapshot",
        trigger_hd_capture: bool = False,
    ) -> dict[str, Any]:
        sess = self._resolve_session(port)
        excerpt = sess.read_tail(lines=lines, include_timestamps=True)
        payload = {
            "source": f"serial:{sess.label}",
            "category": "serial",
            "severity": "info",
            "summary": summary.strip() or f"Serial snapshot ({sess.label})",
            "detail": "\n".join(excerpt) + ("\n" if excerpt else ""),
            "file_name": f"serial_{_slug(sess.label)}_snapshot.log",
            "trigger_hd_capture": bool(trigger_hd_capture),
            "speak_message": None,
            "create_dispatch": False,
        }
        ok, resp, err = self._post_bridge_event(payload)
        return {
            "ok": ok,
            "port": sess.port,
            "lines_pushed": len(excerpt),
            "bridge_response": resp,
            "error": err,
        }

    def _handle_incoming_line(
        self,
        sess: SerialPortSession,
        entry: SerialLine,
        context_tail: list[str],
    ) -> None:
        matched_pattern: str | None = None
        with self._lock:
            triggers_copy = list(self._compiled_triggers)
            cooldown = self.triggers.cooldown_seconds
        for pat_name, rx in triggers_copy:
            if rx.search(entry.text):
                matched_pattern = pat_name
                break
        if matched_pattern is None:
            return

        now_mono = time.monotonic()
        key = (sess.port, matched_pattern)
        with self._lock:
            last_hit = self._cooldown_map.get(key, 0.0)
            if now_mono - last_hit < cooldown:
                return
            self._cooldown_map[key] = now_mono
            auto_hd = self.triggers.auto_capture_hd
            speak_alert = self.triggers.speak_alert
            create_dispatch = self.triggers.create_dispatch

        severity = (
            "critical"
            if any(k in matched_pattern.upper() for k in ("HARDFAULT", "OVERCURRENT", "PANIC", "FAULT", "OVERVOLTAGE"))
            else "high"
        )
        speak_msg = None
        if speak_alert:
            capture_hint = "，已自动抓拍现场照片" if auto_hd else ""
            speak_msg = f"串口 {sess.label} 检测到 {matched_pattern} 告警{capture_hint}。"

        payload = {
            "source": f"serial:{sess.label}",
            "category": "serial_alert",
            "severity": severity,
            "summary": f"[{matched_pattern}] {entry.text[:140]}",
            "detail": "\n".join(context_tail) + "\n",
            "file_name": f"serial_{_slug(sess.label)}_{_slug(matched_pattern)}.log",
            "trigger_hd_capture": auto_hd,
            "speak_message": speak_msg,
            "create_dispatch": create_dispatch,
        }

        def _dispatch() -> None:
            ok, resp, err = self._post_bridge_event(payload)
            hit = TriggerHit(
                timestamp=_iso_now(),
                port=sess.port,
                pattern=matched_pattern,
                line=entry.text,
                bridge_delivered=ok,
                bridge_response=resp,
                bridge_error=err,
            )
            with self._lock:
                self._recent_hits.append(hit)

        t = threading.Thread(target=_dispatch, name=f"serial-webhook-{_slug(matched_pattern)}", daemon=True)
        t.start()
        with self._lock:
            self._webhook_threads = [th for th in self._webhook_threads if th.is_alive()]
            self._webhook_threads.append(t)

    def wait_pending_webhooks(self, timeout: float = 5.0) -> None:
        with self._lock:
            threads = list(self._webhook_threads)
        deadline = time.monotonic() + timeout
        for t in threads:
            rem = max(0.0, deadline - time.monotonic())
            t.join(timeout=rem)

    def status(self) -> dict[str, Any]:
        with self._lock:
            ports = [s.info() for s in self._sessions.values()]
            triggers = asdict(self.triggers)
            hits = [asdict(h) for h in list(self._recent_hits)[-15:]]
        return {
            "connected_ports": ports,
            "triggers": triggers,
            "recent_trigger_hits": hits,
        }
