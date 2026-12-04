from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient
from google.genai import types as genai_types

from lab_live_mcp.bridge import LabBridgeRuntime, create_bridge_app
from lab_live_mcp.config import LabConfig, ensure_self_signed_cert
from lab_live_mcp.mcp_server import APP_URI, create_mcp_server


def run_smoke_test() -> None:
    cfg = LabConfig.from_env()
    cfg.gemini_api_key = ""  # Force deterministic local mock mode for smoke test
    cfg.runs_dir = (Path(__file__).resolve().parents[1] / "lab_runs_test").resolve()

    # 1. Verify self-signed cert generation
    cert_path, key_path = ensure_self_signed_cert(cfg.certs_dir, cfg.lan_ip)
    assert cert_path.exists() and key_path.exists(), "TLS cert generation failed"

    # 2. Verify FastAPI bridge endpoints + phone WebSocket + HD capture + dispatch
    runtime = LabBridgeRuntime(cfg)
    app = create_bridge_app(runtime)
    client = TestClient(app)

    r_home = client.get("/")
    assert r_home.status_code == 200 and "Lab Live Copilot" in r_home.text

    r_health = client.get("/api/health")
    assert r_health.status_code == 200 and r_health.json()["ok"] is True

    with client.websocket_connect("/ws/phone") as ws:
        first_msg = json.loads(ws.receive_text())
        assert first_msg["type"] == "status"

        # Verify ping/pong heartbeat
        ws.send_text(json.dumps({"type": "ping", "ts": 12345}))
        got_pong = False
        for _ in range(5):
            ev = json.loads(ws.receive_text())
            if ev.get("type") == "pong" and ev.get("ts") == 12345:
                got_pong = True
                break
        assert got_pong, "Did not receive pong heartbeat"

        # Upload a synthetic HD capture with a lightweight phone-generated thumbnail
        fake_jpeg = b"\xff\xd8\xff\xe0" + b"0" * 128 + b"\xff\xd9"
        r_cap = client.post(
            "/api/captures",
            files={"file": ("scope.jpg", fake_jpeg, "image/jpeg")},
            data={
                "label": "oscilloscope_ch1",
                "width": "1920",
                "height": "1080",
                "thumbnail_data_uri": "data:image/jpeg;base64,/9j/4AAQSkZJRg==",
            },
        )
        assert r_cap.status_code == 200
        cap_json = r_cap.json()
        assert Path(cap_json["file_path"]).exists()

        # Report phone hardware capabilities & state
        ws.send_text(
            json.dumps(
                {
                    "type": "phone_state",
                    "torch_on": False,
                    "torch_supported": True,
                    "zoom": 1.0,
                    "zoom_supported": True,
                    "mic_muted": False,
                    "ptt_mode": True,
                    "wake_lock": True,
                }
            )
        )

        # Submit a field dispatch from phone
        ws.send_text(
            json.dumps(
                {
                    "type": "dispatch",
                    "summary": "Check FOC iq_kp overshoot",
                    "user_request": "Current loop has overshoot; inspect scope capture and reduce iq_kp.",
                    "capture_path": cap_json["file_path"],
                }
            )
        )
        # Drain until dispatch_ack
        got_ack = False
        for _ in range(5):
            ev = json.loads(ws.receive_text())
            if ev.get("type") == "dispatch_ack":
                got_ack = True
                break
        assert got_ack, "Did not receive dispatch_ack over WebSocket"
        assert runtime.state.phone_hardware["wake_lock"] is True
        assert runtime.state.phone_hardware["ptt_mode"] is True

    # 2b. Verify universal /api/telemetry/event webhook (used by external serial/scope MCPs)
    r_evt = client.post(
        "/api/telemetry/event",
        json={
            "source": "serial:COM5",
            "category": "serial_alert",
            "severity": "critical",
            "summary": "DRV8323 OVERCURRENT fault_reg=0x04",
            "detail": "[15:20:01.002] iq_meas=12.4A\n[15:20:01.012] [ERR] DRV8323 OVERCURRENT fault_reg=0x04\n",
            "file_name": "serial_COM5_fault.log",
            "trigger_hd_capture": False,
            "speak_message": "串口检测到过流故障",
            "create_dispatch": True,
        },
    )
    assert r_evt.status_code == 200
    evt_json = r_evt.json()
    assert evt_json["ok"] is True
    assert evt_json["telemetry_file"] and Path(evt_json["telemetry_file"]).exists()
    assert evt_json["spoken"] is True
    assert evt_json["dispatch_id"] is not None

    # 3. Verify MCP Server tools & UI resource
    mcp = create_mcp_server(runtime, bridge_loop_getter=lambda: None)

    async def verify_mcp() -> None:
        tools = await mcp.list_tools()
        tool_names = {t.name for t in tools}
        expected = {
            "open_lab_copilot",
            "live_get_context",
            "live_capture_hd",
            "live_speak",
            "live_watch_experiment",
            "live_get_watch_status",
            "live_log_note",
            "live_camera_control",
            "live_export_lab_report",
            "live_new_run",
            "live_confirm_safety",
            "live_set_model_config",
            "app_get_dashboard_state",
            "app_request_capture",
            "app_toggle_proactive",
            "app_ack_dispatch",
            "app_control_camera",
            "app_export_report",
            "app_new_run",
            "app_set_model_config",
        }
        assert expected.issubset(tool_names), f"Missing tools: {expected - tool_names}"

        resources = await mcp.list_resources()
        res_uris = {str(r.uri) for r in resources}
        assert APP_URI in res_uris, f"Missing UI resource {APP_URI}"

        ui_contents = await mcp.read_resource(APP_URI)
        assert len(ui_contents) >= 1 and "Lab Live Copilot" in str(ui_contents[0].content)

        # Call open_lab_copilot
        res_open = await mcp.call_tool("open_lab_copilot", {})
        assert res_open is not None

        # Verify versioned delta polling & thumbnail cache skipping
        ver_now = runtime.state.version
        res_same = await mcp.call_tool("app_get_dashboard_state", {"since_version": ver_now})
        assert res_same is not None
        known_ids = [c.id for c in runtime.state.captures]
        res_delta = await mcp.call_tool(
            "app_get_dashboard_state",
            {"since_version": 0, "include_static": False, "known_capture_ids": known_ids},
        )
        assert res_delta is not None
        snap_cached = runtime.state.snapshot(include_thumbnails=True, known_capture_ids=set(known_ids))
        assert all("thumbnail_data_uri" not in c for c in snap_cached["captures"])

        # Call live_log_note (telemetry extension slot)
        await mcp.call_tool(
            "live_log_note",
            {"note": "UART fault register 0x04 (overcurrent)", "category": "serial"},
        )

        # Call live_watch_experiment + live_get_watch_status
        await mcp.call_tool(
            "live_watch_experiment",
            {"mission": "Watch driver fault LED for 5s", "duration_seconds": 5, "enable_proactive": True},
        )
        assert runtime.state.active_watch_id is not None

        # Call live_speak
        await mcp.call_tool("live_speak", {"message": "iq_kp updated to 0.32"})

        # Call live_confirm_safety (graceful fallback without interactive client session)
        await mcp.call_tool(
            "live_confirm_safety",
            {"action_description": "Energize 24V motor bus rail"},
        )

        # Call live_export_lab_report and verify Markdown report generation
        await mcp.call_tool(
            "live_export_lab_report",
            {"title": "FOC Bench Test", "summary": "Reduced iq_kp by 20%, overshoot cleared."},
        )
        report_file = runtime.state.run_dir / "lab_report.md"
        assert report_file.exists(), "lab_report.md was not generated"
        report_txt = report_file.read_text(encoding="utf-8")
        assert "FOC Bench Test" in report_txt and "oscilloscope_ch1" in report_txt and "UART fault register" in report_txt

        snap = runtime.state.snapshot()
        assert len(snap["captures"]) >= 1
        assert len(snap["pending_dispatches"]) >= 1
        assert len(snap["telemetry_notes"]) >= 1
        assert Path(snap["transcript_path"]).exists()

        # Verify P3 dynamic thinking level & multi-model switching (including Robotics ER 2 TEXT modality)
        runtime.live._resume_handle = "dummy_handle_123"
        await mcp.call_tool("live_set_model_config", {"thinking_level": "HIGH"})
        assert runtime.state.active_model == "gemini-4-live"
        assert runtime.state.thinking_level == "HIGH"
        assert runtime.state.output_modality == "AUDIO"
        assert runtime.live._resume_handle == "dummy_handle_123"
        cfg_audio_high = runtime.live._build_connect_config(proactive_video=True)
        validated_audio = genai_types.LiveConnectConfig.model_validate(cfg_audio_high)
        assert cfg_audio_high["response_modalities"] == ["AUDIO"]
        assert validated_audio.thinking_config is not None
        assert str(validated_audio.thinking_config.thinking_level).endswith("HIGH")

        await mcp.call_tool(
            "app_set_model_config",
            {"model": "gemini-robotics-er-2-streaming-preview", "thinking_level": "LOW"},
        )
        assert runtime.state.active_model == "gemini-robotics-er-2-streaming-preview"
        assert runtime.state.thinking_level == "LOW"
        assert runtime.state.output_modality == "TEXT"
        assert runtime.live._resume_handle is None, "Resume handle must be cleared on model switch"
        assert runtime.state.proactive_video is False, "Proactive video must auto-disable in TEXT model"
        cfg_er2 = runtime.live._build_connect_config(proactive_video=True)
        validated_er2 = genai_types.LiveConnectConfig.model_validate(cfg_er2)
        assert cfg_er2["response_modalities"] == ["TEXT"]
        assert "speech_config" not in cfg_er2
        assert "output_audio_transcription" not in cfg_er2
        assert "proactivity" not in cfg_er2
        assert validated_er2.thinking_config is not None
        assert str(validated_er2.thinking_config.thinking_level).endswith("LOW")

        # Switch back to gemini-4-live and verify AUDIO restoration
        await mcp.call_tool(
            "live_set_model_config",
            {"model": "gemini-4-live", "thinking_level": "MINIMAL"},
        )
        assert runtime.state.active_model == "gemini-4-live"
        assert runtime.state.thinking_level == "MINIMAL"
        assert runtime.state.output_modality == "AUDIO"

        # Verify live_new_run archives old files intact and resets in-memory session
        old_run_id = runtime.state.run_id
        old_report = report_file
        await mcp.call_tool("live_new_run", {"reason": "Switch to next PCB"})
        assert runtime.state.run_id != old_run_id
        assert old_report.exists(), "Old run report must remain untouched on disk"
        assert len(runtime.state.captures) == 0 and len(runtime.state.dispatches) == 0

    asyncio.run(verify_mcp())
    print("ALL SMOKE TESTS PASSED!")
    print(f"Verified run directory: {runtime.state.run_dir}")


if __name__ == "__main__":
    run_smoke_test()
