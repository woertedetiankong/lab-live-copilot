# Lab Live Copilot

> **Hardware-Agnostic Hands-Free Lab Bench Copilot**: Mobile Gemini Live Vision/Voice Bridge + Antigravity MCP App Side Pane + Decoupled UART Serial Monitor MCP.

面向**硬件 / 电机控制 / 机器人工程师**的免手实验台 AI 副驾。当你的双手正握着示波器探头、万用表表笔、烙铁或扶着机器人时，用一部手机扫码即可为电脑端的 Antigravity 接入“实时眼睛 + 耳朵 + 嘴巴 + 串口听诊器”。

---

## 核心特性

### 1. 双脑协同（快慢系统分离）
- **快系统（手机 PWA + Gemini Live API）**：
  - 局域网自签 HTTPS 扫码即用（零 App 打包，自动过滤 Clash/Mihomo TUN 虚拟网卡 IP 并生成矢量 SVG 二维码）；
  - 实时双向语音通话（`AudioWorklet` 16kHz 采集 + 独立音频线程 24kHz 环形缓冲播放，抗抖动无爆音）+ 1fps 低带宽视觉流；
  - 屏幕常亮（Wake Lock）、远程/本地补光灯（Torch）与变焦（Zoom）、静音与按住说话（PTT）、Wi-Fi 波动自动重连与心跳保活；
  - 语音触发非阻塞 `dispatch_to_brain` 自动抓拍**全分辨率高清原图**落盘，交给电脑端大脑深度分析。
- **慢系统（Antigravity + MCP App 侧边栏）**：
  - 结合本地源码、原理图、Datasheet、高清原图与串口日志做深度诊断；
  - 增量 DOM 局部刷新 + 版本号增量轮询 + 缩略图缓存，支持一键“自动发送到对话”与 `live_speak` 语音播报回手机；
  - 内置 `live_confirm_safety`（MCP 2.3 Elicitation 安全确认门控）、`live_export_lab_report`（导出图文 `lab_report.md`）与 `live_new_run`（无损归档旧实验并清空 Live 记忆）。

### 2. 多模型热切换与动态思考深度
- 侧边栏一键切换模型与思考深度（`MINIMAL` / `LOW` / `MEDIUM` / `HIGH`）：
  - **`gemini-4-live`**：默认低延迟全双工语音 + 1fps 视觉副驾，支持 `proactive_video` 主动异常盯防；
  - **`gemini-robotics-er-2-streaming-preview`**：机器人具身空间推理、仪表读数与进度判断实时流（自动切换 `TEXT` 输出模态，手机端自动启用本地语音朗读）。

### 3. 完全硬件无关的外部仪表联动（独立串口 MCP + 通用 Webhook）
- `lab-live-mcp` 暴露仅限本机回环的通用事件插座 `POST /api/telemetry/event`，不耦合任何特定 MCU 或示波器驱动；
- 附带独立解耦项目 **`serial-monitor-mcp`**（基于 `pyserial`）：后台只读缓冲 COM 口日志，命中 `FAULT` / `OVERCURRENT` / `HardFault` 等关键词时自动完成：**串口上下文落盘 `telemetry/` → 触发手机拍故障瞬间高清照 → 语音告警播报 → 侧边栏一键打开日志**（内置 `mock://motor_bench` 虚拟串口，无硬件也能端到端验证）。

---

## 仓库结构

```text
lab-live-copilot/
├── README.md
├── .gitignore
├── lab-live-mcp/               # 主服务：手机 PWA + 本地 HTTPS Bridge + Gemini Live + Antigravity MCP App
│   ├── PROJECT_PLAN.md         # 完整架构、踩坑备忘与路线图
│   ├── src/lab_live_mcp/       # Python MCP 2.3 Server & FastAPI HTTPS Bridge
│   ├── phone_pwa/              # 零构建手机端 PWA
│   ├── mcp_app_ui/             # Antigravity 侧边栏单文件 UI (Vite + vite-plugin-singlefile)
│   ├── antigravity_plugin/     # Antigravity 插件模板 (plugin.json / mcp_config.json / SKILL.md)
│   └── tests/test_smoke.py     # 端到端冒烟测试
└── serial-monitor-mcp/         # 独立通用串口日志 MCP Server（pyserial + 关键词联动 Webhook）
    ├── src/serial_monitor_mcp/
    └── tests/test_smoke.py
```

---

## 快速开始

### 1. 安装 `lab-live-mcp`
```powershell
cd lab-live-mcp
uv sync
Copy-Item .env.example .env
# 编辑 .env 填入 GEMINI_API_KEY（不填也可在本地 Mock 模式下体验抓拍与 MCP 闭环）
```

如需修改侧边栏 UI 并重新打包单文件：
```powershell
cd lab-live-mcp/mcp_app_ui
npm install
npm run build
```

### 2. 安装独立串口服务 `serial-monitor-mcp`（可选）
```powershell
cd serial-monitor-mcp
uv sync
```

### 3. 注册为 Antigravity 插件
将 `lab-live-mcp/antigravity_plugin/` 复制到 `~/.gemini/config/plugins/lab-live-copilot/`，把 `mcp_config.json` 中的可执行文件路径替换为你本机路径（注意：不要在 `mcp_config.json` 中放空的 `GEMINI_API_KEY` 覆盖 `.env`）。

在 Antigravity 中重启 MCP Server 后，打开 **Lab Live Copilot** 侧边栏，手机连接同一 Wi-Fi 扫码即可开始免手调试。

### 4. 运行自动化冒烟测试
```powershell
# 测试主服务（20 个 MCP 工具 + HTTPS Bridge + 模型/思考切换 + /api/telemetry/event）
cd lab-live-mcp
uv run python tests/test_smoke.py

# 测试独立串口 MCP（9 个工具 + 故障防抖 + 只读锁 + Webhook 联动）
cd ../serial-monitor-mcp
uv run python tests/test_smoke.py
```
