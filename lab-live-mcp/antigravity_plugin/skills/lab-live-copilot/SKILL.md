---
name: lab-live-copilot
description: Hardware-agnostic lab bench workflow using Lab Live Copilot (phone Gemini 4 Live vision/voice bridge). Use when debugging electronics, motor control, or robotics hardware with a connected phone camera, reading fine PCB markings/oscilloscope screens, enforcing hardware safety gates, or exporting lab debugging reports.
---

# Lab Live Copilot — Engineering Bench SOP

When working with the `lab-live-copilot_lab_live` MCP server on a physical hardware, motor-control, or robotics bench, follow these operational rules:

## 1. Visual Precision: Never Guess Tiny Markings from 1 FPS Video
- The live video stream sent to Gemini 4 Live is low-resolution (~448px, 1 FPS).
- Whenever you need to inspect **chip silkscreen, SMD resistors, jumper pins, oscilloscope scale numbers, or multimeter digits**:
  1. If the target is dark or inside an enclosure, call `live_camera_control(torch=True, zoom=2.0)` first (ask the engineer to hold steady via `live_speak`).
  2. Call `live_capture_hd(label="<descriptive_tag>")` to save a full-resolution JPEG.
  3. Inspect the saved image file directly with `read_file`, then turn off the torch (`live_camera_control(torch=False)`) when done.

## 2. Physical Safety Gate Before Energizing or Actuating
- Before instructing or executing any high-risk hardware action (flashing motor control / power stage firmware, raising bus voltage, commanding robot joint motion, or loosening current limits):
  1. Call `live_confirm_safety(action_description=..., checklist=...)` first.
  2. Never treat AI `proactive_video` as a hardware E-Stop. It is an auxiliary observer only.

## 3. Power-On / Dynamic Test Watch Loop
- During a short test run (e.g., 15–60s step response or initial power-on):
  1. Call `live_watch_experiment(mission="...", duration_seconds=30, enable_proactive=True)`.
  2. Check results with `live_get_watch_status`.
  3. Always keep `proactive_video` disabled outside active test windows to save tokens and avoid unnecessary interruptions.

## 4. Hands-Free Voice Reporting & Telemetry Alignment
- After completing any field dispatch from the phone, call `live_speak` with a **1–2 sentence concise spoken conclusion** so the engineer does not have to put down probes or walk back to the keyboard.
- Whenever you read external instrument data (serial UART logs, J-Link RTT, oscilloscope CSV, CAN frames, ROS2 topics) or change firmware parameters, call `live_log_note(note=..., category=..., file_path=...)` so everything stays aligned in `lab_runs/<run_id>/`.
- At the end of a debugging session, call `live_export_lab_report(title=..., summary=...)` to generate a clean Markdown report with all HD photos and timeline notes.

## 5. Dynamic Model & Thinking Level Selection
- Default to `gemini-4-live` with `thinking_level="MINIMAL"` for the lowest-latency hands-free voice dialogue and `proactive_video` watch missions.
- Call `live_set_model_config(thinking_level="MEDIUM" | "HIGH")` when you want the live field copilot itself to perform deeper multi-step reasoning during complex troubleshooting.
- Call `live_set_model_config(model="gemini-robotics-er-2-streaming-preview", thinking_level="LOW")` for embodied spatial reasoning, instrument dial/screen progress tracking, or robot manipulation monitoring. Note that Robotics ER 2 Streaming uses `TEXT` output mode (no native audio generation; the phone PWA automatically offers local browser speech readout and disables audio-native `proactive_video`). Switch back to `gemini-4-live` when full-duplex voice conversation is needed again.

## 6. Serial / UART Log Watcher Linkage (`serial_monitor`)
- When debugging an MCU or robot over USB-UART, use the decoupled `serial_monitor` MCP server:
  1. Call `serial_list_ports` to identify the board's COM port, then `serial_connect(port="COMx", baudrate=115200)` (read-only listener).
  2. Configure fault keywords with `serial_set_triggers(patterns=["FAULT", "OVERCURRENT", "HardFault", ...], auto_capture_hd=True, speak_alert=True)`. When a fault hits, `serial-monitor-mcp` automatically calls `POST /api/telemetry/event` on `lab-live-mcp` to save the surrounding 30 log lines under `lab_runs/<run_id>/telemetry/`, trigger an HD phone photo, and speak a warning.
  3. Use `serial_read_tail` or `serial_push_snapshot` to inspect/archive UART telemetry. Never transmit commands via `serial_send_line(confirm_write=True)` on energized motor/power boards without passing `live_confirm_safety` first.
