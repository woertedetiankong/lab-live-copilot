# Serial Monitor MCP (`serial-monitor-mcp`)

面向硬件 / 电机控制 / 机器人实验台的**独立、硬件无关通用串口日志 MCP Server**，可单独运行，也可通过本地 Webhook (`POST /api/telemetry/event`) 与 **`lab-live-mcp`（Lab Live Copilot）** 自动联动。

## 核心能力
- **只读优先**：后台守护线程持续缓存串口输出（每端口 5000 行环形缓冲，带毫秒级时间戳），写入指令默认锁定（需显式 `confirm_write=True`）。
- **关键词告警自动联动**：命中 `FAULT` / `OVERCURRENT` / `HardFault` / `Assertion` / `ERROR` 等关键字（带冷却防抖）时，自动调用 `lab-live-mcp` 的 `POST /api/telemetry/event`：
  1. 将故障前后 30 行串口上下文落盘至 `lab_runs/<run_id>/telemetry/` 并上屏 Antigravity 侧边栏；
  2. 触发手机端抓拍故障瞬间高清照片；
  3. 通过 `live_speak` 语音提醒现场工程师。
- **内置虚拟串口 (`mock://motor_bench`)**：不插单片机也能端到端演练串口故障告警与视觉联动。

## 本地安装与测试
```powershell
cd d:\llm\llmvideo\serial-monitor-mcp
uv sync
uv run python tests/test_smoke.py
```
