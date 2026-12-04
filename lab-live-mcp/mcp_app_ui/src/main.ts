import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import { z } from 'zod';

interface TranscriptItem {
  id: string;
  timestamp: string;
  speaker: string;
  text: string;
}

interface CaptureItem {
  id: string;
  timestamp: string;
  label: string;
  file_path: string;
  size_bytes: number;
  width?: number | null;
  height?: number | null;
  thumbnail_data_uri?: string | null;
}

interface DispatchItem {
  id: string;
  timestamp: string;
  summary: string;
  user_request: string;
  capture_path?: string | null;
}

interface TelemetryItem {
  id: string;
  timestamp: string;
  category: string;
  note: string;
  file_path?: string | null;
}

interface PhoneHardware {
  torch_on?: boolean;
  torch_supported?: boolean;
  zoom?: number;
  zoom_supported?: boolean;
  mic_muted?: boolean;
  ptt_mode?: boolean;
  wake_lock?: boolean;
}

interface ModelProfile {
  id: string;
  label: string;
  short_label: string;
  output_modality: string;
  supports_proactive_video: boolean;
  supports_thinking: boolean;
  description: string;
}

interface DashboardState {
  unchanged?: boolean;
  version?: number;
  phone_url?: string;
  qr_svg?: string;
  model?: string;
  thinking_level?: string;
  output_modality?: string;
  supports_proactive_video?: boolean;
  available_models?: ModelProfile[];
  thinking_levels?: string[];
  has_api_key?: boolean;
  run_id?: string;
  run_dir?: string;
  phone_connected?: boolean;
  phone_hardware?: PhoneHardware;
  live_connected?: boolean;
  live_mode?: string;
  proactive_video?: boolean;
  current_mission?: string;
  transcripts?: TranscriptItem[];
  captures?: CaptureItem[];
  pending_dispatches?: DispatchItem[];
  telemetry_notes?: TelemetryItem[];
}

const DEFAULT_MODELS: ModelProfile[] = [
  {
    id: 'gemini-4-live',
    label: 'Gemini 4 Live (语音+视觉)',
    short_label: 'Gemini 4 Live',
    output_modality: 'AUDIO',
    supports_proactive_video: true,
    supports_thinking: true,
    description: '',
  },
  {
    id: 'gemini-robotics-er-2-streaming-preview',
    label: 'Robotics ER 2 Streaming (具身空间流)',
    short_label: 'Robotics ER 2',
    output_modality: 'TEXT',
    supports_proactive_video: false,
    supports_thinking: true,
    description: '',
  },
];

const THINKING_LABELS: Record<string, string> = {
  MINIMAL: 'MINIMAL (极速)',
  LOW: 'LOW (轻思考)',
  MEDIUM: 'MEDIUM (均衡)',
  HIGH: 'HIGH (深度推理)',
};

const app = new App({ name: 'Lab Live Copilot', version: '0.1.0' }, {});
const root = document.getElementById('root')!;

let latestState: DashboardState | null = null;
let cachedQrSvg = '';
let cachedModels: ModelProfile[] = DEFAULT_MODELS;
let cachedThinkingLevels: string[] = ['MINIMAL', 'LOW', 'MEDIUM', 'HIGH'];
let lastVersion = 0;
let lastRunId = '';
let autoForward = false;
let canSendMessage = false;
let pollInFlight = false;
let shellMounted = false;
let modelSwitchBusy = false;

const sentDispatchIds = new Set<string>();
const thumbnailCache = new Map<string, string>();
const sectionSigs: Record<string, string> = {};

function esc(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function toFileUri(path: string): string {
  const normalized = path.replace(/\\/g, '/');
  return normalized.startsWith('/') ? `file://${normalized}` : `file:///${normalized}`;
}

async function openFileInAuxPane(filePath: string): Promise<void> {
  try {
    await app.request(
      {
        method: 'com.google.antigravity/toggle-aux-pane',
        params: { tabType: 'fileView', uri: toFileUri(filePath) },
      },
      z.object({ isError: z.boolean().optional() }).passthrough(),
    );
  } catch {
    // Host may not support toggle-aux-pane (e.g., global view)
  }
}

async function forwardDispatchToChat(item: DispatchItem): Promise<void> {
  if (!canSendMessage) return;
  sentDispatchIds.add(item.id);
  const captureNote = item.capture_path
    ? `\n\n附带现场高清抓拍文件：\`${item.capture_path}\`（请先读取该图片结合上下文分析）`
    : '';
  const msgText =
    `[来自手机端 Gemini 4 Live 现场工单 #${item.id}]\n` +
    `摘要：${item.summary}\n` +
    `工程师需求：${item.user_request}${captureNote}\n\n` +
    `处理完成后，请调用 \`live_speak\` 将简短结论语音播报给现场工程师。`;

  await app.sendMessage({
    role: 'user',
    content: [{ type: 'text', text: msgText }],
  });
  await app.callServerTool({
    name: 'app_ack_dispatch',
    arguments: { dispatch_id: item.id },
  });
  await pollState(true);
}

function patchListPreservingScroll(el: HTMLElement | null, sigKey: string, sig: string, html: string): void {
  if (!el || sectionSigs[sigKey] === sig) return;
  const prevScrollTop = el.scrollTop;
  sectionSigs[sigKey] = sig;
  el.innerHTML = html;
  if (prevScrollTop > 4) {
    el.scrollTop = prevScrollTop;
  }
}

function mountShell(): void {
  if (shellMounted) return;
  shellMounted = true;
  root.innerHTML = `
    <div class="header">
      <div class="title">Lab Live Copilot</div>
      <div id="headerPills" class="pills"></div>
    </div>

    <div class="card">
      <div class="card-title">
        <span>手机端接入（局域网扫码）</span>
        <span id="runIdText"></span>
      </div>
      <div class="qr-row">
        <div id="qrBox" class="qr-box"></div>
        <div style="flex:1;min-width:0;">
          <div class="muted">手机与电脑连同一 Wi-Fi，扫码打开网页即可推流摄像头与麦克风：</div>
          <div id="phoneUrlText" class="url-code"></div>
          <div class="btn-row" style="margin-top:8px;">
            <button id="captureBtn" class="primary" disabled>📸 抓拍高清图</button>
            <button id="torchBtn" disabled>🔦 开补光</button>
            <button id="zoomBtn" disabled>🔍 1.0x</button>
            <button id="proactiveBtn">👁 主动盯防: 关</button>
            <button id="exportBtn">📝 导出报告</button>
            <button id="newRunBtn" title="归档当前记录到硬盘并重置 Gemini Live 记忆">🆕 新建实验</button>
            <button id="refreshBtn">🔄 刷新</button>
          </div>
        </div>
      </div>
      <div class="model-bar">
        <div class="field-group" style="flex:1.5;">
          <span class="field-label">模型</span>
          <select id="modelSelect" title="切换实时流模型（Robotics ER 2 为文本空间流，手机端自动启用本地朗读）"></select>
        </div>
        <div class="field-group">
          <span class="field-label">思考深度</span>
          <select id="thinkingSelect" title="动态调节 Live 模型思考深度"></select>
        </div>
      </div>
      <div id="modalityHint" class="muted" style="margin-top:6px;display:none;"></div>
    </div>

    <div class="card">
      <div class="card-title">
        <span id="dispatchTitle">现场工单队列 (0)</span>
        <span id="autoFwdSlot"></span>
      </div>
      <div id="dispatchesList" class="list"></div>
    </div>

    <div class="card">
      <div class="card-title"><span id="captureTitle">高清视觉抓拍 (0)</span></div>
      <div id="capturesList" class="list"></div>
    </div>

    <div class="card">
      <div class="card-title"><span>实时对话与告警</span></div>
      <div id="transcriptsList" class="list"></div>
    </div>

    <div class="card">
      <div class="card-title"><span id="telemetryTitle">外部遥测 / 仪表扩展槽 (0)</span></div>
      <div id="telemetryList" class="list"></div>
    </div>
  `;

  document.getElementById('refreshBtn')?.addEventListener('click', () => void pollState(true));

  document.getElementById('captureBtn')?.addEventListener('click', async () => {
    const btn = document.getElementById('captureBtn') as HTMLButtonElement | null;
    if (btn) btn.disabled = true;
    try {
      await app.callServerTool({ name: 'app_request_capture', arguments: { label: 'sidepane' } });
      await pollState(true);
    } finally {
      if (btn && latestState?.phone_connected) btn.disabled = false;
    }
  });

  document.getElementById('torchBtn')?.addEventListener('click', async () => {
    const hw = latestState?.phone_hardware || {};
    await app.callServerTool({
      name: 'app_control_camera',
      arguments: { torch: !hw.torch_on },
    });
    await pollState(true);
  });

  document.getElementById('zoomBtn')?.addEventListener('click', async () => {
    const hw = latestState?.phone_hardware || {};
    const nextZoom = (hw.zoom || 1) >= 1.8 ? 1.0 : 2.0;
    await app.callServerTool({
      name: 'app_control_camera',
      arguments: { zoom: nextZoom },
    });
    await pollState(true);
  });

  document.getElementById('proactiveBtn')?.addEventListener('click', async () => {
    await app.callServerTool({
      name: 'app_toggle_proactive',
      arguments: { enabled: !latestState?.proactive_video },
    });
    await pollState(true);
  });

  document.getElementById('exportBtn')?.addEventListener('click', async () => {
    const res = await app.callServerTool({ name: 'app_export_report', arguments: {} });
    const text = res.content?.[0]?.type === 'text' ? res.content[0].text : '';
    try {
      const parsed = JSON.parse(text);
      if (parsed?.report_path) {
        await openFileInAuxPane(parsed.report_path);
      }
    } catch {
      // Ignore parse errors
    }
  });

  document.getElementById('newRunBtn')?.addEventListener('click', async () => {
    await app.callServerTool({
      name: 'app_new_run',
      arguments: { reason: 'Started from side pane' },
    });
    sentDispatchIds.clear();
    thumbnailCache.clear();
    lastVersion = 0;
    await pollState(true);
  });

  const modelSelect = document.getElementById('modelSelect') as HTMLSelectElement | null;
  const thinkingSelect = document.getElementById('thinkingSelect') as HTMLSelectElement | null;
  const applyModelConfig = async () => {
    if (modelSwitchBusy) return;
    modelSwitchBusy = true;
    if (modelSelect) modelSelect.disabled = true;
    if (thinkingSelect) thinkingSelect.disabled = true;
    try {
      await app.callServerTool({
        name: 'app_set_model_config',
        arguments: {
          model: modelSelect?.value,
          thinking_level: thinkingSelect?.value,
        },
      });
      lastVersion = 0;
      await pollState(true);
    } finally {
      modelSwitchBusy = false;
      if (modelSelect) modelSelect.disabled = false;
      if (thinkingSelect) thinkingSelect.disabled = false;
    }
  };
  modelSelect?.addEventListener('change', () => void applyModelConfig());
  thinkingSelect?.addEventListener('change', () => void applyModelConfig());

  // Single delegated click listener for dynamic list buttons (zero listener churn!)
  root.addEventListener('click', (ev) => {
    const target = (ev.target as HTMLElement | null)?.closest('button');
    if (!target) return;
    const dispatchId = target.dataset.dispatchId;
    if (dispatchId) {
      const found = (latestState?.pending_dispatches || []).find((d) => d.id === dispatchId);
      if (found) void forwardDispatchToChat(found);
      return;
    }
    const fp = target.dataset.openFile;
    if (fp) {
      void openFileInAuxPane(fp);
    }
  });
}

function updateAutoForwardSlot(): void {
  const slot = document.getElementById('autoFwdSlot');
  if (!slot) return;
  const sig = `${canSendMessage}`;
  if (sectionSigs.autoFwdSlot === sig) return;
  sectionSigs.autoFwdSlot = sig;
  if (!canSendMessage) {
    slot.innerHTML = '';
    return;
  }
  slot.innerHTML = `<label class="toggle"><input id="autoFwdToggle" type="checkbox" ${autoForward ? 'checked' : ''} />自动发送到对话</label>`;
  document.getElementById('autoFwdToggle')?.addEventListener('change', (ev) => {
    autoForward = (ev.target as HTMLInputElement).checked;
  });
}

function render(incoming: DashboardState): void {
  if (incoming.unchanged) {
    if (typeof incoming.version === 'number') lastVersion = incoming.version;
    return;
  }

  mountShell();

  if (incoming.qr_svg) cachedQrSvg = incoming.qr_svg;
  if (incoming.available_models && incoming.available_models.length > 0) {
    cachedModels = incoming.available_models;
  }
  if (incoming.thinking_levels && incoming.thinking_levels.length > 0) {
    cachedThinkingLevels = incoming.thinking_levels;
  }
  if (typeof incoming.version === 'number') {
    lastVersion = incoming.version;
  }
  if (incoming.run_id && lastRunId && incoming.run_id !== lastRunId) {
    thumbnailCache.clear();
    sentDispatchIds.clear();
  }
  if (incoming.run_id) lastRunId = incoming.run_id;

  const captures = incoming.captures || [];
  for (const c of captures) {
    if (c.thumbnail_data_uri) {
      thumbnailCache.set(c.id, c.thumbnail_data_uri);
    }
  }

  latestState = {
    ...incoming,
    qr_svg: cachedQrSvg,
    available_models: cachedModels,
    thinking_levels: cachedThinkingLevels,
  };

  const modelId = incoming.model || 'gemini-4-live';
  const thinkingLevel = (incoming.thinking_level || 'MINIMAL').toUpperCase();
  const outputModality = (incoming.output_modality || 'AUDIO').toUpperCase();
  const supportsProactive = incoming.supports_proactive_video !== false;
  const activeProfile = cachedModels.find((m) => m.id === modelId);
  const shortModelName = activeProfile?.short_label || modelId;
  const hw = incoming.phone_hardware || {};

  // 1. Header pills
  const pillsSig = JSON.stringify([
    incoming.phone_connected,
    incoming.live_mode,
    shortModelName,
    outputModality,
    thinkingLevel,
    hw.wake_lock,
    hw.torch_on,
    hw.mic_muted,
    hw.ptt_mode,
  ]);
  if (sectionSigs.pills !== pillsSig) {
    sectionSigs.pills = pillsSig;
    const phonePill = incoming.phone_connected
      ? `<span class="pill ok">手机已连</span>`
      : `<span class="pill">等待扫码</span>`;
    const livePill =
      incoming.live_mode === 'live'
        ? `<span class="pill ok">${esc(shortModelName)}</span>`
        : incoming.live_mode === 'mock'
          ? `<span class="pill warn">Mock (${esc(shortModelName)})</span>`
          : `<span class="pill">待机 · ${esc(shortModelName)}</span>`;
    const modalityPill =
      outputModality === 'TEXT'
        ? `<span class="pill info">📝 空间文本流</span>`
        : `<span class="pill">🔊 语音流</span>`;
    const thinkingPill =
      thinkingLevel !== 'MINIMAL' ? `<span class="pill info">思考: ${esc(thinkingLevel)}</span>` : '';
    const hwPills = [
      hw.wake_lock ? `<span class="pill ok">常亮</span>` : '',
      hw.torch_on ? `<span class="pill warn">补光开</span>` : '',
      hw.mic_muted ? `<span class="pill warn">已静音</span>` : '',
      hw.ptt_mode ? `<span class="pill">按住说话</span>` : '',
    ]
      .filter(Boolean)
      .join('');
    const headerPills = document.getElementById('headerPills');
    if (headerPills) headerPills.innerHTML = `${phonePill}${livePill}${modalityPill}${thinkingPill}${hwPills}`;
  }

  // 2. QR & static URL (patched essentially once!)
  const runIdEl = document.getElementById('runIdText');
  if (runIdEl && runIdEl.textContent !== (incoming.run_id || '')) {
    runIdEl.textContent = incoming.run_id || '';
  }
  const urlEl = document.getElementById('phoneUrlText');
  if (urlEl && urlEl.textContent !== (incoming.phone_url || '')) {
    urlEl.textContent = incoming.phone_url || '';
  }
  if (cachedQrSvg && sectionSigs.qr !== cachedQrSvg) {
    sectionSigs.qr = cachedQrSvg;
    const qrBox = document.getElementById('qrBox');
    if (qrBox) qrBox.innerHTML = cachedQrSvg;
  }

  // 3. Action buttons (property updates only, zero DOM rebuild)
  const phoneConnected = Boolean(incoming.phone_connected);
  const captureBtn = document.getElementById('captureBtn') as HTMLButtonElement | null;
  if (captureBtn) captureBtn.disabled = !phoneConnected;

  const torchBtn = document.getElementById('torchBtn') as HTMLButtonElement | null;
  if (torchBtn) {
    torchBtn.disabled = !phoneConnected;
    torchBtn.className = hw.torch_on ? 'warn' : '';
    torchBtn.textContent = `🔦 ${hw.torch_on ? '关补光' : '开补光'}`;
  }

  const zoomBtn = document.getElementById('zoomBtn') as HTMLButtonElement | null;
  if (zoomBtn) {
    zoomBtn.disabled = !phoneConnected;
    zoomBtn.textContent = `🔍 ${(hw.zoom || 1).toFixed(1)}x`;
  }

  const proactiveBtn = document.getElementById('proactiveBtn') as HTMLButtonElement | null;
  if (proactiveBtn) {
    proactiveBtn.disabled = !supportsProactive;
    proactiveBtn.className = incoming.proactive_video ? 'warn' : '';
    proactiveBtn.title = supportsProactive ? '' : '当前模型为文本流模式，不支持音频原生主动盯防';
    proactiveBtn.textContent = `👁 主动盯防: ${supportsProactive ? (incoming.proactive_video ? '开' : '关') : '不支持'}`;
  }

  // 4. Model & thinking dropdowns (never overwrite options or value while user has dropdown open!)
  const modelSelect = document.getElementById('modelSelect') as HTMLSelectElement | null;
  if (modelSelect) {
    const optsSig = cachedModels.map((m) => `${m.id}:${m.label}`).join('|');
    if (sectionSigs.modelOpts !== optsSig) {
      sectionSigs.modelOpts = optsSig;
      modelSelect.innerHTML = cachedModels
        .map((m) => `<option value="${esc(m.id)}">${esc(m.label)}</option>`)
        .join('');
    }
    if (!modelSwitchBusy && document.activeElement !== modelSelect && modelSelect.value !== modelId) {
      modelSelect.value = modelId;
    }
  }

  const thinkingSelect = document.getElementById('thinkingSelect') as HTMLSelectElement | null;
  if (thinkingSelect) {
    const tSig = cachedThinkingLevels.join('|');
    if (sectionSigs.thinkingOpts !== tSig) {
      sectionSigs.thinkingOpts = tSig;
      thinkingSelect.innerHTML = cachedThinkingLevels
        .map((lvl) => `<option value="${esc(lvl)}">${esc(THINKING_LABELS[lvl] || lvl)}</option>`)
        .join('');
    }
    if (!modelSwitchBusy && document.activeElement !== thinkingSelect && thinkingSelect.value !== thinkingLevel) {
      thinkingSelect.value = thinkingLevel;
    }
  }

  const modalityHint = document.getElementById('modalityHint');
  if (modalityHint) {
    if (outputModality === 'TEXT') {
      modalityHint.style.display = 'block';
      modalityHint.innerHTML = `当前为 <strong>${esc(shortModelName)}</strong> 具身空间文本流模式（无原生语音输出，手机端可开启本地朗读，支持空间推理、仪表读数与工具调度）。`;
    } else {
      modalityHint.style.display = 'none';
    }
  }

  // 5. Auto-forward toggle & Dispatches
  updateAutoForwardSlot();
  const dispatches = incoming.pending_dispatches || [];
  const dispatchTitle = document.getElementById('dispatchTitle');
  if (dispatchTitle) dispatchTitle.textContent = `现场工单队列 (${dispatches.length})`;
  const dispatchesSig = JSON.stringify([canSendMessage, dispatches.map((d) => d.id)]);
  const dispatchesHtml =
    dispatches.length === 0
      ? `<div class="muted">暂无待处理现场工单。工程师在手机端说话或点击“发大脑”后会出现在这里。</div>`
      : dispatches
          .map(
            (d) => `
          <div class="item">
            <div class="item-meta">#${esc(d.id)} · ${esc(d.timestamp)}</div>
            <div><strong>${esc(d.summary)}</strong></div>
            <div class="muted" style="margin:4px 0;">${esc(d.user_request)}</div>
            ${d.capture_path ? `<div class="url-code">${esc(d.capture_path)}</div>` : ''}
            <div class="btn-row" style="margin-top:6px;">
              ${
                canSendMessage
                  ? `<button class="primary" data-dispatch-id="${esc(d.id)}">发送到当前对话</button>`
                  : `<span class="muted">请在侧边栏对话视图中转发</span>`
              }
            </div>
          </div>`,
          )
          .join('');
  patchListPreservingScroll(document.getElementById('dispatchesList'), 'dispatches', dispatchesSig, dispatchesHtml);

  // 6. Captures (only patched when capture list changes; thumbnails served from local cache)
  const captureTitle = document.getElementById('captureTitle');
  if (captureTitle) captureTitle.textContent = `高清视觉抓拍 (${captures.length})`;
  const visibleCaptures = [...captures].reverse().slice(0, 4);
  const capturesSig = JSON.stringify(
    visibleCaptures.map((c) => [c.id, Boolean(c.thumbnail_data_uri || thumbnailCache.get(c.id))]),
  );
  const capturesHtml =
    visibleCaptures.length === 0
      ? `<div class="muted">暂无高清抓拍。点击上方按钮或在手机端点击“高清抓拍”。</div>`
      : visibleCaptures
          .map((c) => {
            const thumb = c.thumbnail_data_uri || thumbnailCache.get(c.id);
            return `
          <div class="item">
            <div class="item-meta">${esc(c.label)} · ${esc(c.timestamp)} · ${Math.round(c.size_bytes / 1024)} KB</div>
            <div class="url-code">${esc(c.file_path)}</div>
            ${thumb ? `<img class="thumb" src="${thumb}" alt="${esc(c.label)}" />` : ''}
            <div class="btn-row" style="margin-top:6px;">
              <button data-open-file="${esc(c.file_path)}">在侧边栏打开原图</button>
            </div>
          </div>`;
          })
          .join('');
  patchListPreservingScroll(document.getElementById('capturesList'), 'captures', capturesSig, capturesHtml);

  // 7. Transcripts (only patched when transcript list/text changes)
  const transcripts = incoming.transcripts || [];
  const visibleTx = [...transcripts].reverse().slice(0, 12);
  const txSig = JSON.stringify(visibleTx.map((t) => [t.id, t.text]));
  const transcriptsHtml =
    visibleTx.length === 0
      ? `<div class="muted">暂无实时对话记录。</div>`
      : visibleTx
          .map(
            (t) => `
          <div class="item">
            <div class="item-meta">${esc(t.speaker.toUpperCase())} · ${esc(t.timestamp)}</div>
            <div>${esc(t.text)}</div>
          </div>`,
          )
          .join('');
  patchListPreservingScroll(document.getElementById('transcriptsList'), 'transcripts', txSig, transcriptsHtml);

  // 8. Telemetry notes
  const telemetry = incoming.telemetry_notes || [];
  const telemetryTitle = document.getElementById('telemetryTitle');
  if (telemetryTitle) telemetryTitle.textContent = `外部遥测 / 仪表扩展槽 (${telemetry.length})`;
  const visibleTel = [...telemetry].reverse().slice(0, 5);
  const telSig = JSON.stringify(visibleTel.map((n) => n.id));
  const telemetryHtml =
    visibleTel.length === 0
      ? `<div class="muted">预留槽位：串口日志 / 示波器 CSV / 调参笔记可通过 live_log_note 或 /api/telemetry/event 写入此时间线。</div>`
      : visibleTel
          .map(
            (n) => `
          <div class="item">
            <div class="item-meta">${esc(n.category)} · ${esc(n.timestamp)}</div>
            <div>${esc(n.note)}</div>
            ${
              n.file_path
                ? `<div class="url-code">${esc(n.file_path)}</div>
                   <div class="btn-row" style="margin-top:5px;">
                     <button data-open-file="${esc(n.file_path)}">在侧边栏打开日志</button>
                   </div>`
                : ''
            }
          </div>`,
          )
          .join('');
  patchListPreservingScroll(document.getElementById('telemetryList'), 'telemetry', telSig, telemetryHtml);
}

async function pollState(force = false): Promise<void> {
  if (pollInFlight) return;
  if (!force && document.visibilityState === 'hidden') return;
  pollInFlight = true;
  try {
    const res = await app.callServerTool({
      name: 'app_get_dashboard_state',
      arguments: {
        since_version: force ? 0 : lastVersion,
        include_static: !cachedQrSvg,
        known_capture_ids: Array.from(thumbnailCache.keys()),
      },
    });
    const data = res.structuredContent as DashboardState | undefined;
    if (data) {
      render(data);
      const pending = data.unchanged ? latestState?.pending_dispatches || [] : data.pending_dispatches || [];
      if (autoForward && canSendMessage) {
        for (const item of pending) {
          if (!sentDispatchIds.has(item.id)) {
            await forwardDispatchToChat(item);
            break;
          }
        }
      }
    }
  } catch {
    // Ignore transient errors during reload
  } finally {
    pollInFlight = false;
  }
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') {
    void pollState(false);
  }
});

// Register handlers BEFORE connect()
app.ontoolresult = (result) => {
  const data = result.structuredContent as DashboardState | undefined;
  if (data) render(data);
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

(async () => {
  await app.connect();
  const caps = app.getHostCapabilities();
  canSendMessage = Boolean(caps?.message);
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (!latestState) {
    await pollState(true);
  }
  setInterval(() => void pollState(false), 1200);
})();
