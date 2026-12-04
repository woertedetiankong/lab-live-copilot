# Lab Live MCP (P0 Prototype)

> 完整产品方案、真机联调踩坑备忘与 P1/P2/P3 迭代路线图请见 **[PROJECT_PLAN.md](./PROJECT_PLAN.md)**（新会话继续开发时直接读取该文档即可无缝衔接）。

硬件无关（Hardware-Agnostic）的 **手机端 Gemini 4 Live 视觉/语音桥接 + Antigravity MCP App 侧边栏副驾** P0 最小可运行原型。

## 架构概览

- **手机端 PWA (`phone_pwa/index.html`)**：局域网扫码即用（免原生 App 打包），推送 16kHz 麦克风 PCM + 1fps 摄像头视频流，播放 Gemini 4 Live 24kHz 语音，并保留**全分辨率高清抓拍**通道。
- **本地 Bridge (`src/lab_live_mcp/bridge.py`, `live_session.py`)**：维护与 `gemini-4-live` 的长连接（含上下文压缩、会话恢复、非阻塞 Function Calling、`proactive_video` 主动盯防与动态任务更新），无 `GEMINI_API_KEY` 时自动降级为本地 Mock 模式方便联调。
- **Antigravity MCP Server + 侧边栏 UI (`mcp_server.py`, `mcp_app_ui/`)**：暴露 7 个模型工具 + 4 个侧边栏专用工具 + `ui://lab-copilot/app.html` 交互面板，支持将手机端语音工单直接推送到 Antigravity 当前对话。
- **通用实验目录 (`lab_runs/<run_id>/`)**：按时间戳自动归档 `vision/`（高清原图）、`transcript.md`（对话与告警时间线）与预留的 `telemetry/`（串口/示波器等外围遥测扩展目录）。

## 快速启动

### 1. 配置环境变量
```powershell
Copy-Item .env.example .env
# 在 .env 中填入你的 GEMINI_API_KEY（不填也可以 Mock 模式先跑通抓拍与 MCP 闭环）
```

### 2. 单独测试手机端 + Gemini 4 Live Bridge
```powershell
uv run lab-live-bridge
```
终端会打印局域网 HTTPS 地址（例如 `https://192.168.x.x:8765/`）。手机连接同一 Wi-Fi 打开该地址（首次访问自签名证书点击“继续前往”即可授权摄像头与麦克风）。

### 3. 接入 Antigravity（含侧边栏 MCP App）
将 `antigravity_plugin/` 文件夹复制到 `C:\Users\<你的用户名>\.gemini\config\plugins\lab-live-copilot\`，并在 `mcp_config.json` 中填入你的 `GEMINI_API_KEY`。

Antigravity 会自动发现该插件：
- 在对话中让 Antigravity 调用 `open_lab_copilot`，或直接从侧边栏 `+` 菜单打开 **Lab Live Copilot**。
- 手机扫描侧边栏里的二维码即可连入当前实验会话。

## 已暴露的核心 MCP Tools
- `open_lab_copilot`：打开/刷新侧边栏面板（二维码、状态、工单、高清图预览）
- `live_get_context`：拉取最近对话转录、待处理现场工单与高清图路径
- `live_capture_hd`：触发手机拍一张全分辨率原图并落盘返回本地路径
- `live_speak`：通过手机扬声器向现场工程师语音播报结论
- `live_watch_experiment` / `live_get_watch_status`：下发异步视觉盯防任务（动态切换关注点与 `proactive_video`）
- `live_log_note`：硬件无关遥测扩展槽（把外部串口/示波器日志挂载到当前 `lab_runs` 时间线）
