# Lab Live MCP — 产品方案与迭代交接文档

> **文档用途**：记录 **Lab Live MCP（Lab Live Copilot）** 的产品定位、技术架构、P0 已完成现状、真机联调踩坑总结以及 P1/P2/P3 后续路线图，方便后续在新会话中无缝衔接继续开发。
>
> **最后更新**：2026-12-04  
> **当前阶段**：**P0 + P1 + P2（通用串口日志 MCP 与视觉时间线自动联动）+ P3（动态思考深度 & Robotics ER 2 多模型切换）均已完成并通过端到端验证**

---

## 一、产品定位与核心价值

**目标用户**：硬件工程师、电机控制工程师、机器人工程师等需要面对物理实验台的研发人员。  
**核心痛点**：实验台调试时**双手被物理世界占用**（握探头、表笔、烙铁、扶机器），但代码库、原理图、Datasheet、编译烧录与日志全在电脑里，二者严重割裂。  
**核心原则**：**硬件无关（Hardware-Agnostic）**——本工具专注做好“通用的物理现场感官层（眼睛 + 耳朵 + 嘴巴）”，不绑死任何特定 MCU、示波器或机器人框架；所有外围仪器通过独立的 MCP 或脚本接入统一的实验时间线与目录。

### 双脑协同架构（快慢系统分离）

```mermaid
flowchart LR
    Phone["手机端 PWA 网页\n摄像头 / 麦克风 / 扬声器 / 高清抓拍"]

    subgraph Bridge["本地 Lab Bridge 服务 (Python)"]
        WS["局域网 HTTPS + WebSocket 网关"]
        LiveMgr["Gemini 4 Live 会话管理\n异步音视频队列 + 上下文压缩 + 断线续连"]
        Store["状态存储与实验归档\nlab_runs/<run_id>/vision|telemetry|transcript.md"]
        MCP["MCP 2.x Server + MCP App\nTools / ui:// 侧边栏面板"]
    end

    Gemini["Gemini 4 Live API (v1beta)\n0.39s 语音 + 1fps 视频\nproactive_video + send_context_update"]

    subgraph AGY["Antigravity (电脑端大脑)"]
        Agent["Antigravity Agent\n代码库 / 原理图 / 编译烧录 / 外部仪表"]
        Pane["MCP App 侧边栏 (aux_pane)\n二维码 / 实时字幕 / 高清图 / 自动发送工单"]
    end

    Phone <-->|"PCM音频 + 1fps流 + 高清原图"| WS
    WS <--> LiveMgr
    LiveMgr <-->|"WebSocket (v1beta)"| Gemini
    LiveMgr <--> Store
    Store <--> MCP
    MCP <-->|"MCP Tools"| Agent
    MCP <-->|"ui:// 面板 + app-only工具"| Pane
    Pane -.->|"现场语音工单 自动推送到当前对话"| Agent
```

- **快系统（手机 + Gemini 4 Live）**：前线副驾。负责低延迟实时语音对话、1fps 持续观看现场、按需开启 `proactive_video` 主动异常提醒，以及听懂复杂任务后通过非阻塞 Function Calling (`dispatch_to_brain`) 甩给电脑端。
- **慢系统（Antigravity 大脑）**：后方总工。读取手机回传的全分辨率高清原图、结合本地代码库/原理图/手册做深度推理与改码、并通过 `live_speak` 把结论播报回手机。

---

## 二、当前目录结构与部署位置

### 1. 代码仓库：`d:\llm\llmvideo\lab-live-mcp`
```text
lab-live-mcp/
├── PROJECT_PLAN.md                 # 本文档（产品方案 + 踩坑备忘 + 路线图）
├── README.md                       # 快速启动说明
├── pyproject.toml                  # Python 依赖 (mcp>=2.3, google-genai>=3.7, fastapi, segno, cryptography)
├── .env / .env.example             # 统一配置中心（GEMINI_API_KEY 等，已 gitignore）
├── src/lab_live_mcp/
│   ├── config.py                   # 环境变量加载、跳过 TUN 网卡的局域网 IP 识别、自签 TLS 证书、矢量 SVG 二维码
│   ├── state.py                    # LabStateStore：lab_runs 归档、高清图异步等待、工单队列、流式气泡合并与封口
│   ├── live_session.py             # Gemini 4 Live 会话管理（v1beta、多回合循环、异步非阻塞音视频发送队列、工具调用）
│   ├── bridge.py                   # FastAPI 局域网 HTTPS/WS 网关（1-byte 二进制头音视频流 + 高清抓拍上传）
│   ├── mcp_server.py               # MCP 2.x Server（7 个模型工具 + 4 个 app-only 工具 + ui://lab-copilot/app.html）
│   ├── main.py                     # MCP stdio 入口（后台线程内嵌 HTTPS Bridge，日志严格走 stderr）
│   └── bridge_cli.py               # 独立运行 Bridge 的调试入口（uv run lab-live-bridge）
├── phone_pwa/
│   └── index.html                  # 零构建手机端 PWA（AudioWorklet 16k 采集 + 160ms 防抖 24k 播放 + 高清抓拍）
├── mcp_app_ui/                     # Antigravity 侧边栏 UI (Vite + @modelcontextprotocol/ext-apps + vite-plugin-singlefile)
│   ├── index.html
│   ├── src/main.ts                 # 扫码面板、工单队列与“自动发送到对话”、高清图侧边栏预览、按需增量重绘
│   └── dist/index.html             # 单文件构建产物（无外链，符合默认 CSP）
├── antigravity_plugin/             # 插件配置模板
└── tests/test_smoke.py             # 端到端冒烟测试
```

### 2. Antigravity 已安装插件路径
- `C:\Users\EDY\.gemini\config\plugins\lab-live-copilot\plugin.json`
- `C:\Users\EDY\.gemini\config\plugins\lab-live-copilot\mcp_config.json`
  - 直接指向 `d:/llm/llmvideo/lab-live-mcp/.venv/Scripts/lab-live-mcp.exe`（可编辑安装，改 Python 代码只需在 Antigravity 的 **MCP Servers** 里 Restart `lab-live-copilot_lab_live` 即可生效）。
  - 改了 `mcp_app_ui/` 后需执行：`cd d:\llm\llmvideo\lab-live-mcp\mcp_app_ui; npm run build`。
  - 统一从 `d:\llm\llmvideo\lab-live-mcp\.env` 读取 `GEMINI_API_KEY`（**不要**在 `mcp_config.json` 放占位 Key 覆盖它）。

---

## 三、P0 已完成功能与真机验证记录

- [x] **手机端局域网直连**：自动识别真实 Wi-Fi IP，自动签发含 LAN IP SAN 的本地 HTTPS 证书，扫码/浏览器即可授权摄像头和麦克风。
- [x] **Gemini 4 Live 实时多轮双向通话**：`gemini-4-live` 语音 + 1fps 视频流持续在线不断连，单气泡打字机式流式字幕。
- [x] **双画质通道分离**：实时流为 `448px` 低带宽压缩帧；需要精读细节时通过独立 HTTP POST 抓拍全分辨率高清原图落盘 `lab_runs/<run_id>/vision/`。
- [x] **Antigravity 全自动双向闭环**：
  - 手机语音触发 `dispatch_to_brain` → 手机自动高清抓拍 → 侧边栏勾选“自动发送到对话”后自动唤醒 Antigravity → Antigravity 读取高清图分析 → `live_speak` 语音播报回手机（已真机端到端实测通过）。
- [x] **主动视频盯防（`proactive_video`）与动态任务下发**：支持 `live_watch_experiment` / `live_get_watch_status` 及侧边栏一键开关。
- [x] **硬件无关遥测扩展槽**：统一目录 `lab_runs/<run_id>/telemetry/` + `live_log_note` 工具 + 侧边栏展示区。

---

## 四、关键技术踩坑备忘（新会话必读，避免重踩！）

1. **`google-genai 3.7.0` 默认 `api_version='v1'` 会导致 Live API 404**
   - 必须显式传 `genai.Client(api_key=..., http_options={"api_version": "v1beta"})`。
2. **`session.receive()` 在 `google-genai` 中只迭代单个 Turn**
   - 收到 `turn_complete` 后 `async for response in session.receive()` 会正常退出；外层**必须套 `while not self._stop_event.is_set():`**，否则回复完第一句就会关掉连接并导致手机断连。
3. **`proactive_video` 的 `turn_coverage` 位置**
   - 在 `google-genai 3.7.0` 中 `turn_coverage` 不在 `LiveConnectConfig` 顶层，而是在 `realtime_input_config={"turn_coverage": "TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO"}` 下。
4. **不要串行 `await` 转发手机音视频帧**
   - 必须用独立的异步音频小队列（满丢旧包）+ 视频单帧覆盖槽（只保留最新 1 帧），否则稍有网络波动就会积压雪崩。
5. **跳过代理 TUN 虚拟网卡 IP**
   - Windows 开 Clash/Mihomo TUN 时，UDP 探测会返回 `198.18.0.1`（Fake-IP 段），必须在 `get_lan_ip()` 里过滤 `198.18.0.0/15` 并优先选择 `192.168.0.0/16`。
6. **`segno` SVG 二维码裁切问题**
   - 必须传 `omitsize=True, border=4`，输出带 `viewBox` 的响应式矢量 SVG，否则放进固定大小容器会被切掉定位角。
7. **`mcp 2.3.0` API 变更**
   - `FastMCP` 已重命名为 `from mcp.server.mcpserver import MCPServer`；`CallToolResult` 字段为 `structured_content`；MCP `stdio` 模式下严禁向 `stdout` 打印任何日志（全部走 `stderr`）。
8. **Antigravity MCP App 权限差异**
   - 只有在**当前对话右侧边栏（`aux_pane`）**打开时才有 `message` 权限（可显示并使用“自动发送到对话”）；从最左侧全局视图（`global`）打开时无绑定对话。
9. **`gemini-robotics-er-2-streaming-preview` 为 TEXT 输出模态**
   - 该模型支持 Live API（音频/视频/文本输入 + 思考 + Function Calling），但**不支持原生音频输出（Output 仅 `TEXT`）**，也不能携带 `speech_config` / `output_audio_transcription` / 音频原生 `proactivity`；切换模型时必须同时清空 `session_resumption` 的 `_resume_handle`，手机端通过 `transcript_complete` / `speak_text` 触发浏览器本地 `speechSynthesis` 朗读以保持免手操作。

---

## 五、后续开发路线图（P1 / P2 / P3）

### 阶段 P1：实验台实战化打磨（已完成）
- [x] **手机端防息屏（Screen Wake Lock API）**：开始连接自动保持常亮，切回前台自动续锁，断开自动释放。
- [x] **远程手电筒补光（Torch）+ 变焦控制**：手机端支持 `🔦 补光` 与 `1.0x/2.0x/3.0x` 变焦，同时支持 Antigravity 通过 `live_camera_control` 与侧边栏一键远程控制。
- [x] **实验室防噪控制**：新增 `🎤 静音` 与 `🎙 按住说话（PTT）` 触控条（松开发送 `audio_end` 触发 Hybrid VAD），底部文字输入框默认折叠省出屏幕空间。
- [x] **内置插件 `SKILL.md` + 一键实验调试报告**：新增 `live_export_lab_report` / 侧边栏“📝 导出报告”（自动生成图文 `lab_report.md` 并在侧边栏打开预览），插件内置 `skills/lab-live-copilot/SKILL.md` 固化实验台 SOP。
- [x] **MCP Elicitation 安全确认卡点**：新增 `live_confirm_safety`，调用 MCP 2.3 原生 `ctx.elicit` 表单确认（宿主不支持时自动降级为聊天安全清单）。
- [x] **无损“🆕 新建实验”与记忆重置**：新增 `live_new_run` / `app_new_run` 与侧边栏按钮，旧实验目录原封不动保留在硬盘，一键切到新 `run_id` 并清空 Gemini 4 Live `resume_handle` 和手机端气泡。

### 阶段 P2：最通用的外围硬件感官——独立“串口日志 MCP”（已完成）
- [x] **通用遥测事件总线（`lab-live-mcp`）**：在 `bridge.py` 新增仅限本机回环调用的 `POST /api/telemetry/event` 接口（及 `state.save_telemetry_artifact`），任意外部仪器 MCP/脚本发一条 JSON 即可自动完成：上下文落盘 `lab_runs/<run_id>/telemetry/` → 侧边栏一键“在侧边栏打开日志” → 可选自动触发手机高清抓拍、语音播报（`live_speak`）与工单入队。
- [x] **独立解耦串口服务（`d:\llm\llmvideo\serial-monitor-mcp\`）**：基于 `mcp 2.3.0` + `pyserial` + `httpx`，严格只读优先（`serial_send_line` 默认锁定，需显式 `confirm_write=True`），已注册到插件 `mcp_config.json` 为独立 MCP Server `serial_monitor`（含 9 个工具：`serial_list_ports` / `serial_connect` / `serial_disconnect` / `serial_status` / `serial_read_tail` / `serial_set_triggers` / `serial_push_snapshot` / `serial_emit_mock_line` / `serial_send_line`）。
- [x] **关键词故障自动联动 & 虚拟串口演练**：支持正则故障触发 + 冷却防抖 + `mock://motor_bench` 无硬件演练，已通过 `serial-monitor-mcp` 与 `lab-live-mcp` 双向真实 HTTP 联调测试。

### 阶段 P3：多模型切换与动态思考深度（已完成）
- [x] **模型能力表与模态自适应（`live_session.py` / `state.py`）**：内置 `gemini-4-live`（`AUDIO` 全双工语音+视觉）与 `gemini-robotics-er-2-streaming-preview`（`TEXT` 具身空间推理/仪表读数流）模型能力配置，切换模型自动清空 `_resume_handle`、自适应 `response_modalities` 与 `proactivity` 并平滑重连。
- [x] **思考深度动态调节**：支持 `MINIMAL` / `LOW` / `MEDIUM` / `HIGH` 实时切换（已实网验证 `gemini-4-live` 与 `gemini-robotics-er-2-streaming-preview` 双模型 `v1beta` Live 握手）。
- [x] **MCP 工具与双端 UI 联动**：新增 `live_set_model_config` / `app_set_model_config`（共 20 个工具）与 `/api/model_config`；Antigravity 侧边栏新增“模型 + 思考深度”下拉选择器与模态徽章；手机端 PWA 在 `TEXT` 流模式下自动显示并启用 `🔊 朗读: 开/关`（浏览器本地 `speechSynthesis` 朗读完整回复与大脑播报）。
- [ ] **按需扩展**：后续可按需接入示波器 SCPI（PyVISA）或 ROS2 遥测独立 MCP。

---

## 六、新会话快速衔接指令模板

下次重开 Antigravity 新会话继续开发时，直接发送类似下面的一句话即可：
> “请先阅读 `d:\llm\llmvideo\lab-live-mcp\PROJECT_PLAN.md`，我们接着做 **阶段 P2（独立通用串口日志 MCP）** 或 **阶段 P3（多模型切换）**。”
