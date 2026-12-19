/* BroadTable v2.1 — offline single-plate workbench
 * Plain browser JavaScript; no modules bundle, no network assets, no third-party runtime.
 *
 * Architecture
 *   01. Utilities / icons / formatting
 *   02. API client (same-origin, localhost-only backend)
 *   03. Store (single source of truth for the workbench)
 *   04. CanvasRenderer (high-DPI image viewport, vector overlay, camera, picking)
 *   05. MatrixView (8 × 12 plate, raw / ΔE00 / ΔRGB / QC modes, tooltip)
 *   06. TableView (multi-dimensional filters, type-aware sorting, dense table)
 *   07. DetailCard (current colour vs blank reference, three color-difference scales, coordinates)
 *   08. Feedback (toast, error banner, analysis progress)
 *   09. Workbench controller, navigation and keyboard shortcuts
 *   10. Bootstrap
 */
(() => {
  'use strict';

  /* ── 01. Utilities / icons / formatting ───────────────────────────────── */

  const ROWS = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H'];
  const COLS = Array.from({ length: 12 }, (_, index) => index + 1);
  const WELLS = ROWS.flatMap((row) => COLS.map((col) => `${row}${col}`));
  const MIN_ZOOM = 0.2;
  const MAX_ZOOM = 8;
  const REDUCED_MOTION = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : { matches: false };
  const collator = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' });
  const byId = (id) => document.getElementById(id);
  const wait = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clamp(value, low, high) {
    return Math.min(high, Math.max(low, value));
  }

  function isNum(value) {
    return value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value));
  }

  function fixed(value, digits = 1) {
    return isNum(value) ? Number(value).toFixed(digits) : '—';
  }

  /* Engine metadata keeps presentation units: pH1.58, 10mg/L.  Keep those
   * strings intact for display, and extract their numeric part only for sorting. */
  function numericSuffix(value) {
    if (isNum(value)) return Number(value);
    if (typeof value !== 'string') return null;
    const match = value.trim().match(/^(?:pH\s*)?(-?(?:\d+\.?\d*|\.\d+))\s*(?:mg\/L)?$/i);
    return match ? Number(match[1]) : null;
  }

  function formatPh(value) {
    const numeric = numericSuffix(value);
    if (numeric !== null) return numeric.toFixed(2);
    return value === null || value === undefined || String(value).trim() === '' ? '—' : String(value);
  }

  function textReading(value) {
    return value === null || value === undefined || String(value).trim() === '' ? '—' : String(value).trim();
  }

  function rounded(value) {
    return isNum(value) ? String(Math.round(Number(value))) : '—';
  }

  function shortCoord(value) {
    if (!isNum(value)) return '—';
    return String(Math.round(Number(value) * 10) / 10);
  }

  function flagsOf(record) {
    if (!record) return [];
    return String(record.flag || '')
      .split(';')
      .map((item) => item.trim())
      .filter(Boolean);
  }

  function hasAlert(record) {
    return flagsOf(record).some((flag) => flag.startsWith('GLARE') || flag.startsWith('LOW_CHROMA'));
  }

  function isInferred(record) {
    return Boolean(record && record.inferred);
  }

  function isEmptyWell(record) {
    return flagsOf(record).some((flag) => flag.startsWith('EMPTY'));
  }

  function isProblemWell(record) {
    return isInferred(record) || hasAlert(record);
  }

  function confidenceValue(record) {
    if (record && record.verified) return 1;
    if (record && isNum(record.confidence)) return Number(record.confidence);
    return isInferred(record) ? 0.6 : 0.95;
  }

  function rgbTuple(record) {
    if (!record) return null;
    const rgb = [record.R, record.G, record.B].map(Number);
    if (!rgb.every(Number.isFinite)) return null;
    return rgb.map((value) => clamp(Math.round(value), 0, 255));
  }

  function rgbCss(record) {
    const rgb = rgbTuple(record);
    return rgb ? `rgb(${rgb[0]}, ${rgb[1]}, ${rgb[2]})` : '#E9EDF1';
  }

  function rgbHex(rgb) {
    if (!rgb) return '—';
    return `#${rgb.map((value) => clamp(Math.round(value), 0, 255).toString(16).padStart(2, '0')).join('').toUpperCase()}`;
  }

  function rgbTriplet(record) {
    const rgb = rgbTuple(record);
    return rgb ? rgb.join(',') : '—';
  }

  function hslTriplet(record) {
    if (!record) return '—';
    if (![record.H, record.S, record.L].every((value) => isNum(value))) return '—';
    return `${Math.round(Number(record.H))}/${Math.round(Number(record.S))}/${Math.round(Number(record.L))}`;
  }

  /* WCAG relative luminance is used only to choose legible overlay ink. */
  function relativeLuminance(rgb) {
    const linear = rgb.map((channel) => {
      const value = channel / 255;
      return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2];
  }

  function contrastText(rgb) {
    if (!rgb) return '#18222F';
    const luminance = relativeLuminance(rgb);
    const whiteContrast = 1.05 / (luminance + 0.05);
    const darkLuminance = relativeLuminance([24, 34, 47]);
    const darkContrast = (Math.max(luminance, darkLuminance) + 0.05) / (Math.min(luminance, darkLuminance) + 0.05);
    return whiteContrast >= darkContrast ? '#FFFFFF' : '#18222F';
  }

  function hexToRgb(hex) {
    const raw = hex.replace('#', '');
    return [0, 2, 4].map((offset) => parseInt(raw.slice(offset, offset + 2), 16));
  }

  function interpolateStops(stops, t) {
    const x = clamp(t, 0, 1);
    let left = stops[0];
    let right = stops[stops.length - 1];
    for (let index = 0; index < stops.length - 1; index += 1) {
      if (x >= stops[index][0] && x <= stops[index + 1][0]) {
        left = stops[index];
        right = stops[index + 1];
        break;
      }
    }
    const span = right[0] - left[0] || 1;
    const local = clamp((x - left[0]) / span, 0, 1);
    return left[1].map((channel, index) => Math.round(channel + (right[1][index] - channel) * local));
  }

  const HEAT_STOPS = {
    de00: [
      [0, hexToRgb('#F1F5F9')],
      [0.3, hexToRgb('#FEF3C7')],
      [0.66, hexToRgb('#F59E0B')],
      [1, hexToRgb('#DC2626')],
    ],
    drgb: [
      [0, hexToRgb('#E0F2FE')],
      [0.36, hexToRgb('#7DD3FC')],
      [0.7, hexToRgb('#0EA5E9')],
      [1, hexToRgb('#0F5CA8')],
    ],
  };

  /* Trusted, local, monochrome 16 px icons. No remote resources are referenced. */
  const ICON_PATHS = {
    success: '<circle cx="8" cy="8" r="5.9"/><path d="m5.2 8.2 1.9 1.9 3.8-4.1"/>',
    error: '<circle cx="8" cy="8" r="5.9"/><path d="m5.8 5.8 4.4 4.4M10.2 5.8l-4.4 4.4"/>',
    info: '<circle cx="8" cy="8" r="5.9"/><path d="M8 7.4v3.3M8 5.1h.01"/>',
    warning: '<path d="M6.8 2.6 1.6 11.5a1.1 1.1 0 0 0 1 1.7h10.8a1.1 1.1 0 0 0 1-1.7L9.2 2.6a1.4 1.4 0 0 0-2.4 0Z"/><path d="M8 6.2v3M8 11.5h.01"/>',
    close: '<path d="m4 4 8 8M12 4l-8 8"/>',
    folder: '<path d="M2.2 4.2h4l1.2 1.6h6.4v6.8H2.2zM2.2 4.2v-1h3.4l1 1"/>',
  };

  function icon(name, size = 16) {
    return `<svg width="${size}" height="${size}" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON_PATHS[name] || ICON_PATHS.info}</svg>`;
  }

  function describeWarning(rawWarning) {
    const raw = String(rawWarning || '').trim();
    const match = /^([A-Z_]+)\((.*)\)$/.exec(raw);
    if (!match) return { code: 'NOTICE', text: raw || '引擎提示' };
    const [, code, payload] = match;
    if (code === 'IMAGE_SMALL') {
      const bytesMatch = /^(\d+)\s*bytes/i.exec(payload);
      const size = bytesMatch ? `（${(Number(bytesMatch[1]) / 1048576).toFixed(1)} MB）` : '';
      return { code, text: `原图文件体积偏小${size}，疑似经聊天重编码压缩，存在 G/B 冷偏风险。` };
    }
    if (code === 'GLARE_WELLS') {
      return { code, text: `检测到反光孔：${payload.replaceAll(',', '、')}。请结合原图复核采样圆与孔内液面。` };
    }
    if (code === 'QC_SPREAD_HIGH') {
      return { code, text: `质控孔互差偏高（${payload}）。平行质控一致性下降，建议复核加样与显色。` };
    }
    return { code, text: `${code}：${payload}` };
  }

  /* ── 02. API client ──────────────────────────────────────────────────── */

  class ApiError extends Error {
    constructor(message, details = '', status = 0) {
      super(message);
      this.name = 'ApiError';
      this.details = details;
      this.status = status;
    }
  }

  async function apiRequest(path, { method = 'GET', body } = {}) {
    const options = { method, cache: 'no-store', headers: { Accept: 'application/json' } };
    if (body !== undefined) {
      options.headers['Content-Type'] = 'application/json; charset=utf-8';
      options.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(path, options);
    } catch (error) {
      throw new ApiError(
        '与本地服务的连接中断，请确认后端仍在运行后重试。',
        `${error && error.name ? error.name : 'TypeError'}: ${error && error.message ? error.message : String(error)}`,
        0,
      );
    }
    let text = '';
    try {
      text = await response.text();
    } catch (error) {
      throw new ApiError('读取本地服务响应失败。', `${error && error.message ? error.message : String(error)}`, response.status);
    }
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (error) {
        throw new ApiError(
          `本地服务返回了非 JSON 响应（HTTP ${response.status}）。`,
          `${error && error.message ? error.message : String(error)}\n${text.slice(0, 1200)}`,
          response.status,
        );
      }
    }
    if (!response.ok || (data && data.ok === false)) {
      let message = '';
      if (data && typeof data.error === 'string') message = data.error;
      else if (data && data.error && typeof data.error.message === 'string') message = data.error.message;
      if (!message) message = `请求失败（HTTP ${response.status}）`;
      const details = data ? JSON.stringify(data, null, 2) : `HTTP ${response.status} ${response.statusText}`;
      throw new ApiError(message, details, response.status);
    }
    return data;
  }

  const API = {
    request: apiRequest,
    health: () => apiRequest('/api/health'),
    meta: () => apiRequest('/api/meta'),
    analyze: (payload) => apiRequest('/api/single/analyze', { method: 'POST', body: payload }),
    recompute: (sessionId, changes = {}) => apiRequest('/api/single/recompute', {
      method: 'POST',
      body: { session_id: sessionId, ...changes },
    }),
    editWell: (sessionId, well, updates) => apiRequest('/api/single/edit-well', {
      method: 'POST',
      body: { session_id: sessionId, well, updates },
    }),
    exportSingle: (sessionId, outDir) => apiRequest('/api/single/export', {
      method: 'POST',
      body: { session_id: sessionId, out_dir: outDir },
    }),
    pickFile: (mode, title) => apiRequest('/api/dialog/pick-file', { method: 'POST', body: { mode, title } }),
    pickDir: (title) => apiRequest('/api/dialog/pick-dir', { method: 'POST', body: { title } }),
    openPath: (path) => apiRequest('/api/dialog/open-path', { method: 'POST', body: { path } }),
    imageUrl: (sessionId, kind) => `/api/single/image?session_id=${encodeURIComponent(sessionId)}&kind=${encodeURIComponent(kind)}`,
    loadTemplate: (path) => apiRequest('/api/template/load', { method: 'POST', body: { path } }),
    clearTemplate: () => apiRequest('/api/template/clear', { method: 'POST', body: {} }),
    exportBuiltinTemplate: (path) => apiRequest('/api/template/export-builtin', { method: 'POST', body: { path } }),
    selfTest: () => apiRequest('/api/self-test', { method: 'POST', body: {} }),
    batchScanDir: (dir) => apiRequest('/api/batch/scan-dir', { method: 'POST', body: { dir } }),
    batchStart: (items, outDir, templateXlsx, saveVis = true) => apiRequest('/api/batch/start', {
      method: 'POST',
      body: { items, out_dir: outDir, template_xlsx: templateXlsx || null, save_vis: Boolean(saveVis) },
    }),
    batchStatus: (jobId) => apiRequest(`/api/batch/status?job_id=${encodeURIComponent(jobId)}`),
    batchCancel: (jobId) => apiRequest('/api/batch/cancel', { method: 'POST', body: { job_id: jobId } }),
    batchRetry: (jobId, index) => apiRequest('/api/batch/retry', { method: 'POST', body: { job_id: jobId, index } }),
    historyList: ({ query = '', plateId = '', onlyWarnings = false, limit = 100 } = {}) => {
      const qs = new URLSearchParams();
      if (query) qs.set('query', query);
      if (plateId) qs.set('plate_id', plateId);
      if (onlyWarnings) qs.set('only_warnings', 'true');
      qs.set('limit', String(limit));
      return apiRequest(`/api/history?${qs.toString()}`);
    },
    historyDetail: (id) => apiRequest(`/api/history/detail?id=${encodeURIComponent(id)}`),
    historyDelete: (id) => apiRequest(`/api/history?id=${encodeURIComponent(id)}`, { method: 'DELETE' }),
    historyLoadToSession: (id) => apiRequest('/api/history/load-to-session', { method: 'POST', body: { id } }),
    historyImageUrl: (path) => `/api/history/image?path=${encodeURIComponent(path)}`,
  };

  /* ── 03. Store ───────────────────────────────────────────────────────── */

  const state = {
    meta: null,
    plateId: 'auto',
    session: null,
    selectedWell: null,
    editorWell: null,
    issueWells: [],
    matrixMode: 'raw',
    canvasKind: 'orig',
    editMode: 'browse',
    view: 'single',
    layers: { detected: true, inferred: true, numbers: true },
    filters: { metal: '', ph: '', type: '', problem: false, query: '' },
    sort: { key: 'well', dir: 'asc' },
    revisions: { geometry: new Set(), meta: new Set(), exported: false },
    busy: { meta: false, analysis: false, exporting: false, picking: false, revising: false, editing: false },
  };

  function recordsOf(session = state.session) {
    const records = session && session.records;
    return records && typeof records === 'object' && !Array.isArray(records) ? records : {};
  }

  /* ── 04. CanvasRenderer ─────────────────────────────────────────────── */

  async function decodeImageBlob(blob) {
    if (typeof window.createImageBitmap === 'function') {
      try {
        return await window.createImageBitmap(blob);
      } catch (_bitmapError) {
        /* Fall through to an HTML image element for older Chromium builds. */
      }
    }
    return await new Promise((resolve, reject) => {
      const objectUrl = URL.createObjectURL(blob);
      const image = new Image();
      image.decoding = 'async';
      image.onload = () => {
        URL.revokeObjectURL(objectUrl);
        resolve(image);
      };
      image.onerror = () => {
        URL.revokeObjectURL(objectUrl);
        reject(new Error('浏览器解码图像数据失败，请重新导入原始图像。'));
      };
      image.src = objectUrl;
    });
  }

  function imageWidth(image) {
    return image ? Number(image.naturalWidth || image.width) || 0 : 0;
  }

  function imageHeight(image) {
    return image ? Number(image.naturalHeight || image.height) || 0 : 0;
  }

  function releaseBitmap(image) {
    if (image && typeof image.close === 'function') {
      try { image.close(); } catch (_ignored) { /* already closed */ }
    }
  }

  class CanvasRenderer {
    constructor(canvas) {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d', { alpha: true });
      this.layers = state.layers;
      this.session = null;
      this.orig = null;
      this.label = null;
      this.currentImage = null;
      this.currentKind = 'orig';
      this.zoom = 0.5;
      this.tx = 0;
      this.ty = 0;
      this.cssWidth = 0;
      this.cssHeight = 0;
      this.dpr = 1;
      this.fitActive = true;
      this.animation = null;
      this.rafId = null;
      this.frame = this.frame.bind(this);
      this.loadToken = 0;
      this.drag = null;
      this.centerDrafts = {};
      this.spaceHeld = false;
      this.onSelect = null;
      this.onCenterCommit = null;
      this.onViewChange = null;

      this.onPointerDown = this.onPointerDown.bind(this);
      this.onPointerMove = this.onPointerMove.bind(this);
      this.onPointerUp = this.onPointerUp.bind(this);
      this.onPointerCancel = this.onPointerCancel.bind(this);
      this.onWheel = this.onWheel.bind(this);
      this.onPointerLeave = this.onPointerLeave.bind(this);
      this.onLostCapture = this.onLostCapture.bind(this);
      this.onSpaceDown = this.onSpaceDown.bind(this);
      this.onSpaceUp = this.onSpaceUp.bind(this);
      this.onWindowBlur = this.onWindowBlur.bind(this);

      canvas.addEventListener('pointerdown', this.onPointerDown);
      canvas.addEventListener('pointermove', this.onPointerMove);
      canvas.addEventListener('pointerup', this.onPointerUp);
      canvas.addEventListener('pointercancel', this.onPointerCancel);
      canvas.addEventListener('lostpointercapture', this.onLostCapture);
      canvas.addEventListener('wheel', this.onWheel, { passive: false });
      canvas.addEventListener('pointerleave', this.onPointerLeave);
      canvas.addEventListener('contextmenu', (event) => event.preventDefault());
      window.addEventListener('keydown', this.onSpaceDown);
      window.addEventListener('keyup', this.onSpaceUp);
      window.addEventListener('blur', this.onWindowBlur);

      this.resizeObserver = new ResizeObserver(() => this.resize());
      this.resizeObserver.observe(canvas);
      this.resize();
    }

    async fetchBitmap(kind, sessionId) {
      let response;
      try {
        response = await fetch(API.imageUrl(sessionId, kind), { cache: 'no-store' });
      } catch (error) {
        throw new ApiError('图像数据载入失败：本地服务连接中断。', `${error && error.message ? error.message : String(error)}`, 0);
      }
      if (!response.ok) {
        const text = await response.text();
        let message = `图像数据载入失败（HTTP ${response.status}）`;
        try {
          const payload = JSON.parse(text);
          if (payload && typeof payload.error === 'string') message = payload.error;
        } catch (_notJson) { /* raw HTTP failure */ }
        throw new ApiError(message, text || `HTTP ${response.status}`, response.status);
      }
      const blob = await response.blob();
      const type = String(blob.type || response.headers.get('content-type') || '').toLowerCase();
      const expected = kind === 'orig' ? ['image/jpeg', 'image/jpg', 'image/png'] : ['image/png'];
      if (!expected.some((mime) => type.startsWith(mime))) {
        throw new ApiError('图像响应格式不符合预期。', `期望 ${expected.join(' / ')}，实际 ${type || '未知'}`, response.status);
      }
      return await decodeImageBlob(blob);
    }

    releaseImages() {
      releaseBitmap(this.orig);
      releaseBitmap(this.label);
      this.orig = null;
      this.label = null;
      this.currentImage = null;
    }

    setBusy(busy) {
      const indicator = byId('canvas-busy');
      if (indicator) indicator.hidden = !busy;
    }

    async setSession(session) {
      const token = ++this.loadToken;
      this.cancelAnimation();
      this.discardCenterInteraction();
      this.centerDrafts = {};
      this.setBusy(false);
      const next = await this.fetchBitmap('orig', session.session_id);
      if (token !== this.loadToken) {
        releaseBitmap(next);
        return false;
      }
      this.releaseImages();
      this.session = session;
      this.orig = next;
      this.label = null;
      this.currentImage = next;
      this.currentKind = 'orig';
      this.drag = null;
      this.fitActive = true;
      this.canvas.classList.remove('is-panning', 'is-over-well', 'is-dragging-center');
      this.canvas.classList.add('is-pannable');
      this.updateCanvasUi();
      if (this.cssWidth > 0 && this.cssHeight > 0) this.fitView(false);
      else this.requestDraw();
      return true;
    }

    /* Invalidate the cached label bitmap after T3 edits (labels, geometry, metadata). */
    invalidateLabel() {
      if (!this.label) return;
      releaseBitmap(this.label);
      this.label = null;
    }

    /* Refresh renderer references when a T3 recompute replaces session data in place. */
    syncSession(session) {
      this.session = session;
      this.invalidateLabel();
      this.updateCanvasUi();
      this.requestDraw();
    }

    setEditMode(mode) {
      this.editMode = mode === 'correct' ? 'correct' : 'browse';
      if (this.editMode !== 'correct') this.discardCenterInteraction();
      this.updateCanvasUi();
    }

    async setKind(kind) {
      if (kind !== 'orig' && kind !== 'label') throw new Error(`未知图像类型: ${kind}`);
      if (!this.session || !this.currentImage) return this.currentKind;
      if (kind === this.currentKind) return kind;
      const token = ++this.loadToken;
      this.cancelAnimation();
      this.discardCenterInteraction();
      this.centerDrafts = {};
      this.setBusy(true);
      try {
        let target = kind === 'label' ? this.label : this.orig;
        if (!target) {
          target = await this.fetchBitmap(kind, this.session.session_id);
          if (token !== this.loadToken) {
            releaseBitmap(target);
            return this.currentKind;
          }
          if (kind === 'label') this.label = target;
        }
        this.currentKind = kind;
        this.currentImage = target;
        this.drag = null;
        this.fitActive = true;
        this.canvas.classList.remove('is-panning', 'is-over-well', 'is-dragging-center');
        this.fitView(false);
        this.updateCanvasUi();
        return kind;
      } finally {
        if (token === this.loadToken) this.setBusy(false);
      }
    }

    updateCanvasUi() {
      const empty = byId('empty-state');
      const fileChip = byId('canvas-file-chip');
      const kindChip = byId('canvas-kind-chip');
      const active = Boolean(this.session && this.currentImage);
      const correcting = Boolean(active && this.currentKind === 'orig' && this.editMode === 'correct');
      const stage = byId('canvas-stage');
      const banner = byId('correction-banner');
      if (stage) stage.classList.toggle('is-correcting', correcting);
      if (banner) banner.hidden = !correcting;
      this.canvas.classList.toggle('is-correcting', correcting);
      if (!correcting) {
        this.centerDrafts = {};
        this.hideDragReadout();
        this.canvas.classList.remove('is-dragging-center');
      }
      if (empty) empty.hidden = active;
      if (fileChip) fileChip.hidden = !active;
      if (kindChip) kindChip.hidden = !active;
      if (!active) {
        this.canvas.classList.remove('is-pannable', 'is-over-well', 'is-panning');
        this.canvas.setAttribute('aria-label', '等待载入孔板原图，可点击导入或将 JPG / PNG 拖放到此处');
        return;
      }
      const filename = byId('canvas-file-name');
      const dims = byId('canvas-dims');
      const kindText = byId('canvas-kind-text');
      if (filename) filename.textContent = this.session.image_name || '图像';
      if (this.currentKind === 'orig') {
        if (dims) dims.textContent = `${this.session.image_width} × ${this.session.image_height}`;
        if (kindText) kindText.textContent = correcting ? '原图 · 采样圆纠偏' : '原图 · 矢量定位层';
        if (kindChip) kindChip.classList.remove('is-label');
        this.canvas.setAttribute('aria-label', correcting
          ? '孔板原图纠偏模式：拖动采样圆心或方向键微调；空白处拖动平移，Space 加拖动始终平移'
          : '孔板原图，可滚轮缩放、拖拽平移；点击采样圆可选中对应孔位');
      } else {
        if (dims) dims.textContent = `${imageWidth(this.currentImage)} × ${imageHeight(this.currentImage)}`;
        if (kindText) kindText.textContent = '标签图 · 只读预览';
        if (kindChip) kindChip.classList.add('is-label');
        this.canvas.setAttribute('aria-label', '96 孔板标签图预览，可滚轮缩放、拖拽平移');
      }
    }

    resize() {
      const width = this.canvas.clientWidth;
      const height = this.canvas.clientHeight;
      if (width <= 0 || height <= 0) return;
      const previousWidth = this.cssWidth;
      const previousHeight = this.cssHeight;
      const centerX = previousWidth > 0 ? (previousWidth / 2 - this.tx) / this.zoom : 0;
      const centerY = previousHeight > 0 ? (previousHeight / 2 - this.ty) / this.zoom : 0;
      const dpr = clamp(window.devicePixelRatio || 1, 1, 2.5);
      const backingWidth = Math.max(1, Math.round(width * dpr));
      const backingHeight = Math.max(1, Math.round(height * dpr));
      this.cssWidth = width;
      this.cssHeight = height;
      this.dpr = dpr;
      if (this.canvas.width !== backingWidth || this.canvas.height !== backingHeight) {
        this.canvas.width = backingWidth;
        this.canvas.height = backingHeight;
      }
      if (!this.session || !this.currentImage) {
        this.requestDraw();
        return;
      }
      if (this.fitActive || previousWidth <= 0 || previousHeight <= 0) {
        this.fitView(false);
      } else {
        const constrained = this.clampView(this.zoom, width / 2 - centerX * this.zoom, height / 2 - centerY * this.zoom);
        this.applyView(constrained);
        this.requestDraw();
      }
    }

    notifyView() {
      if (typeof this.onViewChange === 'function') this.onViewChange(this.zoom);
    }

    applyView(view) {
      this.zoom = view.zoom;
      this.tx = view.tx;
      this.ty = view.ty;
      this.notifyView();
    }

    clampView(zoom, tx, ty) {
      if (!this.currentImage || this.cssWidth <= 0 || this.cssHeight <= 0) return { zoom, tx, ty };
      const scaledWidth = imageWidth(this.currentImage) * zoom;
      const scaledHeight = imageHeight(this.currentImage) * zoom;
      const marginX = Math.min(48, this.cssWidth / 4, scaledWidth / 2);
      const marginY = Math.min(48, this.cssHeight / 4, scaledHeight / 2);
      return {
        zoom,
        tx: clamp(tx, marginX - scaledWidth, this.cssWidth - marginX),
        ty: clamp(ty, marginY - scaledHeight, this.cssHeight - marginY),
      };
    }

    cancelAnimation() {
      this.animation = null;
    }

    animateTo(target, duration, keepFit) {
      this.cancelAnimation();
      const to = this.clampView(clamp(target.zoom, MIN_ZOOM, MAX_ZOOM), target.tx, target.ty);
      this.fitActive = Boolean(keepFit);
      if (REDUCED_MOTION.matches || duration <= 0) {
        this.applyView(to);
        this.requestDraw();
        return;
      }
      this.animation = {
        from: { zoom: this.zoom, tx: this.tx, ty: this.ty },
        to,
        start: performance.now(),
        duration,
        keepFit: Boolean(keepFit),
      };
      this.requestDraw();
    }

    fitView(animate = false) {
      if (!this.session || !this.currentImage || this.cssWidth <= 0 || this.cssHeight <= 0) return;
      const width = imageWidth(this.currentImage);
      const height = imageHeight(this.currentImage);
      const zoom = clamp(Math.min(this.cssWidth / width, this.cssHeight / height), MIN_ZOOM, MAX_ZOOM);
      const target = { zoom, tx: (this.cssWidth - width * zoom) / 2, ty: (this.cssHeight - height * zoom) / 2 };
      this.fitActive = true;
      if (animate) this.animateTo(target, 210, true);
      else {
        this.cancelAnimation();
        this.applyView(this.clampView(target.zoom, target.tx, target.ty));
        this.requestDraw();
      }
    }

    zoomTo(requestedZoom, animate = true, duration = 190) {
      if (!this.session || !this.currentImage) return;
      const nextZoom = clamp(requestedZoom, MIN_ZOOM, MAX_ZOOM);
      const anchorX = this.cssWidth / 2;
      const anchorY = this.cssHeight / 2;
      const ratio = nextZoom / this.zoom;
      const target = {
        zoom: nextZoom,
        tx: anchorX - (anchorX - this.tx) * ratio,
        ty: anchorY - (anchorY - this.ty) * ratio,
      };
      this.fitActive = false;
      if (animate) this.animateTo(target, duration, false);
      else {
        this.cancelAnimation();
        this.applyView(this.clampView(target.zoom, target.tx, target.ty));
        this.requestDraw();
      }
    }

    zoomBy(factor) {
      this.zoomTo(this.zoom * factor, true, 170);
    }

    centerOnWell(well, { zoom = this.zoom, animate = true, duration = 300 } = {}) {
      if (!this.session || !this.currentImage) return;
      const center = (this.session.centers || {})[well];
      if (!center) return;
      const cx = Number(center[0] ?? center.x);
      const cy = Number(center[1] ?? center.y);
      if (!Number.isFinite(cx) || !Number.isFinite(cy)) return;
      const scaleX = imageWidth(this.currentImage) / Number(this.session.image_width || 1);
      const scaleY = imageHeight(this.currentImage) / Number(this.session.image_height || 1);
      const nextZoom = clamp(zoom, MIN_ZOOM, MAX_ZOOM);
      const target = {
        zoom: nextZoom,
        tx: this.cssWidth / 2 - cx * scaleX * nextZoom,
        ty: this.cssHeight / 2 - cy * scaleY * nextZoom,
      };
      this.fitActive = false;
      if (animate) this.animateTo(target, duration, false);
      else {
        this.cancelAnimation();
        this.applyView(this.clampView(target.zoom, target.tx, target.ty));
        this.requestDraw();
      }
    }

    requestDraw() {
      if (this.rafId !== null) return;
      this.rafId = window.requestAnimationFrame(this.frame);
    }

    frame(now) {
      this.rafId = null;
      const animation = this.animation;
      if (animation) {
        const progress = clamp((now - animation.start) / animation.duration, 0, 1);
        const eased = progress < 0.5 ? 4 * progress ** 3 : 1 - ((-2 * progress + 2) ** 3) / 2;
        const { from, to } = animation;
        this.zoom = from.zoom + (to.zoom - from.zoom) * eased;
        this.tx = from.tx + (to.tx - from.tx) * eased;
        this.ty = from.ty + (to.ty - from.ty) * eased;
        this.notifyView();
        if (progress >= 1) {
          this.animation = null;
          this.fitActive = animation.keepFit;
        }
      }
      this.draw();
      if (this.animation) this.requestDraw();
    }

    draw() {
      const ctx = this.ctx;
      if (!ctx || this.cssWidth <= 0 || this.cssHeight <= 0) return;
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      ctx.clearRect(0, 0, this.cssWidth, this.cssHeight);
      if (!this.currentImage) return;
      const width = imageWidth(this.currentImage);
      const height = imageHeight(this.currentImage);
      ctx.save();
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = 'high';
      ctx.drawImage(this.currentImage, this.tx, this.ty, width * this.zoom, height * this.zoom);
      ctx.restore();
      if (this.currentKind !== 'orig' || !this.session) return;
      this.drawOverlay(ctx);
    }

    drawOverlay(ctx) {
      const session = this.session;
      const records = recordsOf(session);
      const centers = session.centers || {};
      const bitmapW = imageWidth(this.currentImage);
      const bitmapH = imageHeight(this.currentImage);
      const scaleX = bitmapW / Number(session.image_width || bitmapW || 1);
      const scaleY = bitmapH / Number(session.image_height || bitmapH || 1);
      const radiusScale = (scaleX + scaleY) / 2;
      const baseRadius = Number(session.sample_radius_px) || 0;
      const layers = this.layers;
      const selected = state.selectedWell;
      const labelItems = [];

      for (const well of WELLS) {
        const record = records[well];
        const center = centers[well];
        if (!record || !center) continue;
        const shownCenter = this.centerDrafts[well] || center;
        const cx = Number(shownCenter[0] ?? shownCenter.x);
        const cy = Number(shownCenter[1] ?? shownCenter.y);
        if (!Number.isFinite(cx) || !Number.isFinite(cy)) continue;
        const inferred = isInferred(record);
        if ((inferred && !layers.inferred) || (!inferred && !layers.detected)) continue;
        const sx = this.tx + cx * scaleX * this.zoom;
        const sy = this.ty + cy * scaleY * this.zoom;
        const radius = Math.max(1.3, baseRadius * radiusScale * this.zoom);
        if (sx + radius + 8 < 0 || sy + radius + 8 < 0 || sx - radius - 8 > this.cssWidth || sy - radius - 8 > this.cssHeight) continue;
        const alert = hasAlert(record);
        const verified = Boolean(record.verified);
        labelItems.push({ well, sx, sy, radius, alert, inferred, verified });

        ctx.save();
        if (verified) {
          ctx.strokeStyle = '#38BDF8';
          ctx.lineWidth = 2.15;
          ctx.shadowColor = 'rgba(56, 189, 248, .48)';
          ctx.shadowBlur = 4;
          ctx.beginPath();
          ctx.arc(sx, sy, radius, 0, Math.PI * 2);
          ctx.stroke();
        } else if (alert) {
          const outer = radius + 2.5;
          const inner = Math.max(1.4, radius - 2.5);
          ctx.strokeStyle = '#DC2626';
          ctx.lineWidth = 1.8;
          ctx.shadowColor = 'rgba(220, 38, 38, .42)';
          ctx.shadowBlur = 3;
          ctx.beginPath();
          ctx.arc(sx, sy, outer, 0, Math.PI * 2);
          ctx.moveTo(sx + inner, sy);
          ctx.arc(sx, sy, inner, 0, Math.PI * 2);
          ctx.stroke();
        } else {
          ctx.strokeStyle = inferred ? '#F59E0B' : '#22C55E';
          ctx.lineWidth = 1.65;
          ctx.setLineDash(inferred ? [5, 3] : []);
          ctx.shadowColor = 'rgba(0, 0, 0, .45)';
          ctx.shadowBlur = 2;
          ctx.beginPath();
          ctx.arc(sx, sy, radius, 0, Math.PI * 2);
          ctx.stroke();
        }
        ctx.restore();

        if (verified && well !== selected) {
          ctx.save();
          ctx.strokeStyle = '#38BDF8';
          ctx.lineWidth = 1.75;
          ctx.beginPath();
          ctx.arc(sx, sy, radius + 4.5, 0, Math.PI * 2);
          ctx.stroke();
          ctx.restore();
        }
        if (well === selected) {
          ctx.save();
          ctx.strokeStyle = '#38BDF8';
          ctx.lineWidth = 2.7;
          ctx.shadowColor = '#38BDF8';
          ctx.shadowBlur = 8;
          ctx.beginPath();
          ctx.arc(sx, sy, radius + 4.8, 0, Math.PI * 2);
          ctx.stroke();
          ctx.restore();
        }
      }

      if (!layers.numbers) return;
      const fontSize = clamp(9 * (this.zoom / 0.35) ** 0.22, 9, 16);
      ctx.save();
      ctx.font = `600 ${fontSize.toFixed(1)}px "JetBrains Mono", "Cascadia Mono", "Consolas", monospace`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.lineJoin = 'round';
      ctx.lineWidth = Math.max(2.2, fontSize * 0.27);
      for (const item of labelItems) {
        ctx.strokeStyle = 'rgba(11, 16, 23, .9)';
        ctx.strokeText(item.well, item.sx, item.sy + 0.5);
        if (item.well === selected) ctx.fillStyle = '#E0F2FE';
        else if (item.alert) ctx.fillStyle = '#FEE2E2';
        else if (item.inferred) ctx.fillStyle = '#FEF3C7';
        else ctx.fillStyle = '#F8FAFC';
        ctx.fillText(item.well, item.sx, item.sy + 0.5);
      }
      ctx.restore();
    }

    localPoint(event) {
      const rect = this.canvas.getBoundingClientRect();
      return { x: event.clientX - rect.left, y: event.clientY - rect.top };
    }

    hitTest(screenX, screenY) {
      if (!this.session || !this.currentImage || this.currentKind !== 'orig') return null;
      const records = recordsOf(this.session);
      const centers = this.session.centers || {};
      const bitmapW = imageWidth(this.currentImage);
      const bitmapH = imageHeight(this.currentImage);
      const scaleX = bitmapW / Number(this.session.image_width || bitmapW || 1);
      const scaleY = bitmapH / Number(this.session.image_height || bitmapH || 1);
      const radius = Math.max(1.3, (Number(this.session.sample_radius_px) || 0) * ((scaleX + scaleY) / 2) * this.zoom);
      let best = null;
      let bestDistance = Infinity;
      for (const well of WELLS) {
        const record = records[well];
        const center = centers[well];
        if (!record || !center) continue;
        const inferred = isInferred(record);
        if ((inferred && !this.layers.inferred) || (!inferred && !this.layers.detected)) continue;
        const cx = Number(center[0] ?? center.x);
        const cy = Number(center[1] ?? center.y);
        if (!Number.isFinite(cx) || !Number.isFinite(cy)) continue;
        const sx = this.tx + cx * scaleX * this.zoom;
        const sy = this.ty + cy * scaleY * this.zoom;
        const distance = Math.hypot(screenX - sx, screenY - sy);
        if (distance <= radius + 2.5 && distance < bestDistance) {
          best = well;
          bestDistance = distance;
        }
      }
      return best;
    }

    updateHover(screenX, screenY) {
      const hit = this.hitTest(screenX, screenY);
      this.canvas.classList.toggle('is-over-well', Boolean(hit));
      return hit;
    }

    sourceScale() {
      const bitmapW = imageWidth(this.currentImage);
      const bitmapH = imageHeight(this.currentImage);
      const session = this.session || {};
      return {
        x: bitmapW / Number(session.image_width || bitmapW || 1),
        y: bitmapH / Number(session.image_height || bitmapH || 1),
      };
    }

    hideDragReadout() {
      const readout = byId('drag-readout');
      if (readout) readout.hidden = true;
    }

    updateDragReadout(well, cx, cy, dx, dy) {
      const readout = byId('drag-readout');
      if (!readout || !this.session || !this.currentImage) return;
      const wellEl = byId('drag-readout-well');
      const xyEl = byId('drag-readout-xy');
      const deltaEl = byId('drag-readout-delta');
      if (wellEl) wellEl.textContent = well;
      if (xyEl) xyEl.textContent = `(${Math.round(cx)}, ${Math.round(cy)})`;
      const signed = (value) => `${value > 0 ? '+' : ''}${Math.round(value)}`;
      if (deltaEl) deltaEl.textContent = `Δx ${signed(dx)} · Δy ${signed(dy)}`;
      readout.hidden = false;
      const scale = this.sourceScale();
      const sx = this.tx + cx * scale.x * this.zoom;
      const sy = this.ty + cy * scale.y * this.zoom;
      const boxW = readout.offsetWidth || 190;
      const boxH = readout.offsetHeight || 27;
      const maxLeft = Math.max(6, this.cssWidth - boxW - 6);
      const maxTop = Math.max(6, this.cssHeight - boxH - 6);
      const left = clamp(sx + 12, 6, maxLeft);
      let top = sy - boxH - 12;
      if (top < 6) top = clamp(sy + 18, 6, maxTop);
      readout.style.left = `${Math.round(left)}px`;
      readout.style.top = `${Math.round(top)}px`;
    }

    discardCenterInteraction() {
      const drag = this.drag;
      if (drag && drag.kind === 'center') {
        this.drag = null;
        try {
          if (this.canvas.hasPointerCapture(drag.pointerId)) this.canvas.releasePointerCapture(drag.pointerId);
        } catch (_captureUnavailable) { /* ignored */ }
      }
      this.centerDrafts = {};
      this.canvas.classList.remove('is-dragging-center');
      this.hideDragReadout();
    }

    onPointerDown(event) {
      if (!this.currentImage || (event.button !== 0 && event.button !== 1)) return;
      event.preventDefault();
      this.canvas.focus({ preventScroll: true });
      this.cancelAnimation();
      const point = this.localPoint(event);
      const mousePan = event.button === 1 || this.spaceHeld;
      if (event.button === 0 && !mousePan && this.editMode === 'correct'
          && this.currentKind === 'orig' && !state.busy.revising && !state.busy.editing) {
        const hit = this.hitTest(point.x, point.y);
        if (hit) {
          const center = this.session.centers[hit] || [0, 0];
          const baseX = Number(center[0] ?? center.x);
          const baseY = Number(center[1] ?? center.y);
          this.drag = {
            kind: 'center', pointerId: event.pointerId, well: hit,
            startClientX: event.clientX, startClientY: event.clientY,
            baseX, baseY, moved: false,
          };
          this.centerDrafts[hit] = [baseX, baseY];
          if (typeof this.onSelect === 'function') this.onSelect(hit, 'canvas');
          this.canvas.classList.add('is-dragging-center');
          this.canvas.classList.remove('is-over-well');
          try {
            this.canvas.setPointerCapture(event.pointerId);
          } catch (_captureUnavailable) { /* synthetic pointer events need no capture */ }
          this.updateDragReadout(hit, baseX, baseY, 0, 0);
          this.requestDraw();
          return;
        }
      }
      this.drag = {
        kind: 'pan',
        pointerId: event.pointerId,
        startClientX: event.clientX,
        startClientY: event.clientY,
        startTx: this.tx,
        startTy: this.ty,
        moved: false,
        panOnly: mousePan,
      };
      try {
        this.canvas.setPointerCapture(event.pointerId);
      } catch (_captureUnavailable) { /* synthetic pointer events need no capture */ }
    }

    onPointerMove(event) {
      const point = this.localPoint(event);
      if (!this.drag || this.drag.pointerId !== event.pointerId) {
        if (this.currentImage) this.updateHover(point.x, point.y);
        return;
      }
      const dx = event.clientX - this.drag.startClientX;
      const dy = event.clientY - this.drag.startClientY;
      if (this.drag.kind === 'center') {
        const drag = this.drag;
        const scale = this.sourceScale();
        const nx = clamp(Math.round(drag.baseX + dx / (scale.x * this.zoom)), 0, Number(this.session.image_width) || Infinity);
        const ny = clamp(Math.round(drag.baseY + dy / (scale.y * this.zoom)), 0, Number(this.session.image_height) || Infinity);
        this.centerDrafts[drag.well] = [nx, ny];
        drag.moved = nx !== drag.baseX || ny !== drag.baseY;
        this.updateDragReadout(drag.well, nx, ny, nx - drag.baseX, ny - drag.baseY);
        this.requestDraw();
        return;
      }
      if (!this.drag.moved && Math.hypot(dx, dy) > 3) {
        this.drag.moved = true;
        this.canvas.classList.add('is-panning');
        this.canvas.classList.remove('is-over-well');
      }
      if (!this.drag.moved) return;
      this.fitActive = false;
      const view = this.clampView(this.zoom, this.drag.startTx + dx, this.drag.startTy + dy);
      this.applyView(view);
      this.requestDraw();
    }

    onPointerUp(event) {
      if (!this.drag || this.drag.pointerId !== event.pointerId) return;
      const point = this.localPoint(event);
      const drag = this.drag;
      this.drag = null;
      this.canvas.classList.remove('is-panning');
      if (drag.kind === 'center') {
        this.canvas.classList.remove('is-dragging-center');
        try {
          if (this.canvas.hasPointerCapture(event.pointerId)) this.canvas.releasePointerCapture(event.pointerId);
        } catch (_captureUnavailable) { /* ignored */ }
        const draft = this.centerDrafts[drag.well];
        if (!drag.moved || !Array.isArray(draft)) {
          delete this.centerDrafts[drag.well];
          this.hideDragReadout();
          this.requestDraw();
          if (this.currentImage) this.updateHover(point.x, point.y);
          return;
        }
        const pendingDraft = draft;
        let pending;
        try {
          pending = typeof this.onCenterCommit === 'function'
            ? Promise.resolve(this.onCenterCommit(drag.well, draft[0], draft[1]))
            : Promise.resolve(null);
        } catch (error) {
          pending = Promise.reject(error);
        }
        pending.catch(() => {}).finally(() => {
          if (this.centerDrafts[drag.well] === pendingDraft) {
            delete this.centerDrafts[drag.well];
            this.hideDragReadout();
            this.requestDraw();
          }
        });
        return;
      }
      try {
        if (this.canvas.hasPointerCapture(event.pointerId)) this.canvas.releasePointerCapture(event.pointerId);
      } catch (_captureUnavailable) { /* ignored */ }
      if (!drag.moved && !drag.panOnly) {
        const hit = this.hitTest(point.x, point.y);
        if (hit && typeof this.onSelect === 'function') this.onSelect(hit, 'canvas');
      }
      if (this.currentImage) this.updateHover(point.x, point.y);
    }

    onPointerCancel(event) {
      if (this.drag && this.drag.pointerId === event.pointerId) {
        const wasCenter = this.drag.kind === 'center';
        if (wasCenter) this.discardCenterInteraction();
        else this.drag = null;
        if (wasCenter) this.requestDraw();
      }
      this.canvas.classList.remove('is-panning', 'is-over-well');
    }

    onLostCapture(event) {
      if (this.drag && this.drag.pointerId === event.pointerId) {
        const wasCenter = this.drag.kind === 'center';
        if (wasCenter) this.discardCenterInteraction();
        else this.drag = null;
        if (wasCenter) this.requestDraw();
      }
      this.canvas.classList.remove('is-panning');
    }

    onPointerLeave() {
      if (!this.drag) this.canvas.classList.remove('is-over-well');
    }

    onSpaceDown(event) {
      if (event.code !== 'Space' && event.key !== ' ') return;
      if (!this.session || !this.currentImage || this.currentKind !== 'orig' || this.editMode !== 'correct' || state.view !== 'single') return;
      const target = event.target;
      if (target instanceof Element && target.closest('input, textarea, select, button, a, [contenteditable="true"], [role="dialog"]')) return;
      event.preventDefault();
      if (this.spaceHeld) return;
      if (this.drag && this.drag.kind === 'center') {
        this.discardCenterInteraction();
        this.requestDraw();
      }
      this.spaceHeld = true;
      this.canvas.classList.add('is-space-pan');
    }

    onSpaceUp(event) {
      if (event.code !== 'Space' && event.key !== ' ') return;
      this.spaceHeld = false;
      this.canvas.classList.remove('is-space-pan');
    }

    onWindowBlur() {
      this.spaceHeld = false;
      this.canvas.classList.remove('is-space-pan');
      if (this.drag && this.drag.kind === 'center') {
        this.discardCenterInteraction();
        this.requestDraw();
      }
    }

    onWheel(event) {
      if (!this.session || !this.currentImage) return;
      event.preventDefault();
      let delta = event.deltaY;
      if (event.deltaMode === 1) delta *= 16;
      else if (event.deltaMode === 2) delta *= this.cssHeight;
      const factor = clamp(Math.exp(-delta * 0.00125), 0.55, 1.9);
      const nextZoom = clamp(this.zoom * factor, MIN_ZOOM, MAX_ZOOM);
      if (Math.abs(nextZoom - this.zoom) < 1e-5) return;
      const point = this.localPoint(event);
      const ratio = nextZoom / this.zoom;
      const target = {
        zoom: nextZoom,
        tx: point.x - (point.x - this.tx) * ratio,
        ty: point.y - (point.y - this.ty) * ratio,
      };
      this.cancelAnimation();
      this.fitActive = false;
      this.applyView(this.clampView(target.zoom, target.tx, target.ty));
      this.requestDraw();
    }
  }

  /* ── 05. MatrixView ─────────────────────────────────────────────────── */

  const FLAG_META = [
    [/^GLARE/, 'GLARE 反光', 'danger', '反光'],
    [/^LOW_CHROMA/, 'LOW_CHROMA 低彩度', 'danger', '低彩'],
    [/^INFERRED/, 'INFERRED 晶格推算', 'inferred', '推算'],
    [/^EMPTY/, 'EMPTY 未加样', 'quiet', '空孔'],
    [/^SATURATED/, 'SATURATED 过饱和', 'danger', '过饱'],
    [/^LOW_CONTRAST/, 'LOW_CONTRAST 低对比', 'warning', '低比'],
    [/^OUT_OF_RANGE/, 'OUT_OF_RANGE 超范围', 'warning', '超界'],
  ];

  function describeFlag(flag) {
    for (const [pattern, label, tone, short] of FLAG_META) {
      if (pattern.test(flag)) return { label, tone, short };
    }
    return { label: flag, tone: 'quiet', short: flag.length > 4 ? `${flag.slice(0, 4)}…` : flag };
  }

  class MatrixView {
    constructor({ matrixEl, tooltipEl, captionEl, legendEl, resolutionEl, onSelect }) {
      this.matrixEl = matrixEl;
      this.tooltipEl = tooltipEl;
      this.captionEl = captionEl;
      this.legendEl = legendEl;
      this.resolutionEl = resolutionEl;
      this.onSelect = onSelect;
      this.recordMap = {};
      this.metaInfo = {};
      this.buildGrid();
      this.matrixEl.addEventListener('pointerover', (event) => this.onPointerOver(event));
      this.matrixEl.addEventListener('pointermove', (event) => this.positionTooltip(event));
      this.matrixEl.addEventListener('pointerout', (event) => this.onPointerOut(event));
      this.matrixEl.addEventListener('pointerleave', () => this.hideTooltip());
      this.matrixEl.addEventListener('click', (event) => {
        const cell = event.target.closest('.matrix-cell');
        if (!cell || !this.recordMap[cell.dataset.well]) return;
        this.hideTooltip();
        if (typeof this.onSelect === 'function') this.onSelect(cell.dataset.well, 'matrix');
      });
      this.matrixEl.addEventListener('keydown', (event) => this.onKeyDown(event));
    }

    buildGrid() {
      const fragment = document.createDocumentFragment();
      const corner = make('span', 'matrix-axis-corner', '孔');
      corner.setAttribute('aria-hidden', 'true');
      fragment.appendChild(corner);
      for (const col of COLS) {
        const label = make('span', 'matrix-col-label mono', String(col).padStart(2, '0'));
        label.setAttribute('role', 'columnheader');
        label.setAttribute('aria-label', `第 ${col} 列`);
        label.style.gridColumn = String(col + 1);
        label.style.gridRow = '1';
        fragment.appendChild(label);
      }
      for (const [rowIndex, row] of ROWS.entries()) {
        const rowLabel = make('span', 'matrix-row-label mono', row);
        rowLabel.setAttribute('role', 'rowheader');
        rowLabel.setAttribute('aria-label', `第 ${row} 行`);
        rowLabel.style.gridColumn = '1';
        rowLabel.style.gridRow = String(rowIndex + 2);
        fragment.appendChild(rowLabel);
        for (const col of COLS) {
          const well = `${row}${col}`;
          const cell = make('button', 'matrix-cell');
          cell.type = 'button';
          cell.dataset.well = well;
          cell.tabIndex = well === 'A1' ? 0 : -1;
          cell.setAttribute('role', 'gridcell');
          cell.setAttribute('aria-selected', 'false');
          cell.disabled = true;
          cell.style.gridColumn = String(col + 1);
          cell.style.gridRow = String(rowIndex + 2);
          const glyph = make('span', 'matrix-glyph mono', '·');
          cell.appendChild(glyph);
          fragment.appendChild(cell);
        }
      }
      this.matrixEl.replaceChildren(fragment);
    }

    contrastValues(records = this.recordMap) {
      if (state.matrixMode === 'raw' || state.matrixMode === 'quality') return [];
      const key = state.matrixMode === 'de00' ? 'd_e00' : 'd_rgb';
      return WELLS.map((well) => records[well]).filter(Boolean).map((record) => record[key]).filter(isNum).map(Number);
    }

    heatStyle(value, mode, scaleMax) {
      if (!isNum(value)) return { background: '#F1F5F9', foreground: '#7A8B9E', border: '#D5DCE4' };
      const t = clamp(Number(value) / scaleMax, 0, 1);
      const rgb = interpolateStops(HEAT_STOPS[mode], t);
      return { background: `rgb(${rgb.join(', ')})`, foreground: contrastText(rgb), border: 'rgba(24, 34, 47, .16)' };
    }

    cellStyle(record, scaleMax) {
      if (!record) return { background: '#F1F5F9', foreground: '#7A8B9E', border: '#D5DCE4' };
      if (state.matrixMode === 'raw') {
        const rgb = rgbTuple(record);
        return {
          background: rgb ? rgbCss(record) : '#F1F5F9',
          foreground: rgb ? contrastText(rgb) : '#7A8B9E',
          border: 'rgba(24, 34, 47, .22)',
        };
      }
      if (state.matrixMode === 'quality') {
        if (record.verified) return { background: '#E0F2FE', foreground: '#075985', border: '#0EA5E9' };
        if (hasAlert(record)) return { background: '#FEE2E2', foreground: '#991B1B', border: '#FCA5A5' };
        if (isEmptyWell(record)) return { background: '#F1F5F9', foreground: '#64748B', border: '#CBD5E1' };
        if (isInferred(record)) return { background: '#FEF3C7', foreground: '#92400E', border: '#F59E0B' };
        return { background: '#DCFCE7', foreground: '#166534', border: '#86EFAC' };
      }
      const key = state.matrixMode === 'de00' ? 'd_e00' : 'd_rgb';
      return this.heatStyle(record[key], state.matrixMode, scaleMax);
    }

    render(session = state.session) {
      const records = recordsOf(session);
      this.recordMap = records;
      this.metaInfo = {};
      const valid = Boolean(session);
      const contrast = this.contrastValues(records);
      const maxActual = contrast.length > 0 ? Math.max(...contrast) : 0;
      const scaleMax = Math.max(maxActual, 1e-6);
      this.resolutionEl.textContent = valid ? `${String(session.plate_id || '—')} · 8 × 12` : '8 × 12';
      this.renderCaption(records, contrast, maxActual);
      this.renderLegend(maxActual, contrast.length);
      for (const cell of this.matrixEl.querySelectorAll('.matrix-cell')) {
        const well = cell.dataset.well;
        const record = records[well];
        const selected = valid && state.selectedWell === well;
        cell.replaceChildren();
        cell.classList.remove('is-selected', 'is-direct', 'is-inferred', 'is-alert', 'is-verified', 'is-empty');
        cell.disabled = true;
        cell.style.removeProperty('--cell-border');
        cell.style.removeProperty('--cell-glow');
        cell.style.removeProperty('--cell-glow-strong');
        cell.setAttribute('aria-selected', 'false');
        cell.tabIndex = well === 'A1' ? 0 : -1;
        if (!record) {
          cell.style.background = '#F1F5F9';
          cell.style.color = '#94A3B8';
          cell.style.borderColor = '#D5DCE4';
          cell.title = valid ? `${well} · 无读数` : `${well} · 等待分析`;
          cell.setAttribute('aria-label', `${well} 无读数`);
          cell.appendChild(make('span', 'matrix-glyph mono', '·'));
          continue;
        }
        cell.disabled = false;
        this.metaInfo[well] = record;
        const style = this.cellStyle(record, scaleMax);
        cell.style.background = style.background;
        cell.style.color = style.foreground;
        cell.style.borderColor = style.border;
        cell.style.setProperty('--cell-border', style.border);
        const inferred = isInferred(record);
        const alert = hasAlert(record);
        const verified = Boolean(record.verified);
        const empty = isEmptyWell(record);
        cell.classList.toggle('is-direct', !inferred && !verified);
        cell.classList.toggle('is-inferred', inferred);
        cell.classList.toggle('is-alert', alert);
        cell.classList.toggle('is-verified', verified);
        cell.classList.toggle('is-empty', empty);
        cell.classList.toggle('is-selected', selected);
        cell.setAttribute('aria-selected', String(selected));
        cell.tabIndex = selected || (!state.selectedWell && well === 'A1') ? 0 : -1;
        const compact = state.matrixMode === 'quality'
          ? (verified ? '✓' : alert ? '!' : empty ? '·' : inferred ? '推' : '检')
          : (empty ? '·' : '');
        if (compact) cell.appendChild(make('span', 'matrix-glyph mono', compact));
        if (alert && !verified) {
          const badge = make('span', 'matrix-corner corner-alert', '!');
          badge.setAttribute('aria-hidden', 'true');
          cell.appendChild(badge);
        } else if (inferred && !verified) {
          const badge = make('span', 'matrix-corner corner-inferred');
          badge.setAttribute('aria-hidden', 'true');
          cell.appendChild(badge);
        }
        if (verified) {
          const mark = make('span', 'matrix-verified-mark');
          mark.setAttribute('aria-hidden', 'true');
          cell.appendChild(mark);
        }
        const title = `${well} · ${record.metal || '未注明金属'} · ${String(record.ph || 'pH —').startsWith('pH') ? record.ph : `pH ${record.ph ?? '—'}`} · ${record.typ || '未分型'} · ΔE00 ${fixed(record.d_e00, 2)} · ΔRGB ${fixed(record.d_rgb, 2)} · ${verified ? '已人工核验' : alert ? '告警' : inferred ? '晶格推算' : '直接检出'}`;
        cell.title = title;
        cell.setAttribute('aria-label', `${title}${selected ? '，当前选中' : ''}`);
      }
      this.hideTooltip();
    }

    renderCaption(records, contrast, maxActual) {
      const available = WELLS.filter((well) => Boolean(records[well])).length;
      if (!available) {
        this.captionEl.textContent = '等待原图分析';
        return;
      }
      const modeNames = { raw: '实测原色', de00: 'ΔE00 热力', drgb: 'ΔRGB 热力', quality: '质控状态' };
      if (state.matrixMode === 'raw') {
        this.captionEl.textContent = `${modeNames.raw} · 归一化孔色 · ${available} 孔`;
      } else if (state.matrixMode === 'quality') {
        const alerts = WELLS.filter((well) => hasAlert(records[well])).length;
        const inferred = WELLS.filter((well) => isInferred(records[well])).length;
        this.captionEl.textContent = `${modeNames.quality} · 告警 ${alerts} · 推算 ${inferred}`;
      } else if (contrast.length === 0) {
        this.captionEl.textContent = `${modeNames[state.matrixMode]} · 暂无有效色差读数`;
      } else {
        this.captionEl.textContent = `${modeNames[state.matrixMode]} · ${contrast.length} 个有效读数 · 相对空白基准`;
      }
    }

    renderLegend(maxActual, count) {
      const frag = document.createDocumentFragment();
      if (state.matrixMode === 'raw') {
        const main = make('span', 'legend-item');
        main.appendChild(make('i', 'legend-rainbow'));
        main.appendChild(document.createTextNode('归一化实测色'));
        frag.appendChild(main);
        const inferred = make('span', 'legend-item');
        inferred.appendChild(make('i', 'legend-triangle'));
        inferred.appendChild(document.createTextNode('推算'));
        frag.appendChild(inferred);
        const alert = make('span', 'legend-item is-alert');
        alert.appendChild(make('b', 'legend-alert-dot', '!'));
        alert.appendChild(document.createTextNode('告警'));
        frag.appendChild(alert);
      } else if (state.matrixMode === 'quality') {
        for (const [label, color] of [['检出', '#16A34A'], ['推算', '#D97706'], ['告警', '#DC2626'], ['核验', '#0284C7']]) {
          const item = make('span', 'legend-item');
          const dot = make('i', 'legend-status-dot');
          dot.style.background = color;
          item.appendChild(dot);
          item.appendChild(document.createTextNode(label));
          frag.appendChild(item);
        }
      } else {
        const mode = state.matrixMode;
        const low = make('span', 'legend-item');
        low.appendChild(document.createTextNode('低'));
        low.appendChild(make('i', `legend-gradient is-${mode}`));
        low.appendChild(document.createTextNode('高'));
        frag.appendChild(low);
        const ticks = make('span', 'legend-ticks mono');
        ticks.appendChild(make('span', '', '0.0'));
        ticks.appendChild(make('span', '', count > 0 ? fixed(maxActual / 2, 2) : '—'));
        ticks.appendChild(make('span', '', count > 0 ? fixed(maxActual, 2) : '—'));
        frag.appendChild(ticks);
      }
      this.legendEl.replaceChildren(frag);
    }

    selectWell(well) {
      let selectedCell = null;
      for (const cell of this.matrixEl.querySelectorAll('.matrix-cell')) {
        const active = Boolean(well) && cell.dataset.well === well && !cell.disabled;
        cell.classList.toggle('is-selected', active);
        cell.setAttribute('aria-selected', String(active));
        if (active) {
          cell.tabIndex = 0;
          selectedCell = cell;
        } else if (well) cell.tabIndex = -1;
      }
      if (!well || !selectedCell) {
        for (const cell of this.matrixEl.querySelectorAll('.matrix-cell')) {
          if (!cell.disabled) {
            cell.tabIndex = 0;
            break;
          }
        }
      }
      return selectedCell;
    }

    onPointerOver(event) {
      const cell = event.target.closest('.matrix-cell');
      if (!cell || cell.disabled || !this.metaInfo[cell.dataset.well]) {
        this.hideTooltip();
        return;
      }
      this.showTooltip(cell.dataset.well, event);
    }

    onPointerOut(event) {
      const from = event.target.closest('.matrix-cell');
      const to = event.relatedTarget && event.relatedTarget.closest ? event.relatedTarget.closest('.matrix-cell') : null;
      if (from && from !== to) this.hideTooltip();
    }

    showTooltip(well, event) {
      const record = this.metaInfo[well];
      if (!record) return;
      const title = make('div', 'tt-head');
      title.appendChild(make('strong', 'tt-well mono', well));
      title.appendChild(make('span', 'tt-tag', record.typ || '未分型'));
      if (hasAlert(record)) title.appendChild(make('span', 'tt-tag is-alert', '需复核'));
      else if (isInferred(record)) title.appendChild(make('span', 'tt-tag is-inferred', '晶格推算'));
      else title.appendChild(make('span', 'tt-tag is-direct', '直接检出'));
      const grid = make('dl', 'tt-grid');
      const rows = [
        ['金属 / pH', `${record.metal || '—'} · ${formatPh(record.ph)}`],
        ['实测 RGB', rgbTriplet(record)],
        ['ΔE00', fixed(record.d_e00, 2)],
        ['ΔRGB', fixed(record.d_rgb, 2)],
        ['质控', flagsOf(record).length ? flagsOf(record).join('; ') : (record.verified ? '人工核验' : '正常')],
      ];
      for (const [name, value] of rows) {
        grid.appendChild(make('dt', '', name));
        grid.appendChild(make('dd', 'mono', value));
      }
      const swatch = make('i', 'tt-swatch');
      swatch.style.background = rgbCss(record);
      title.insertBefore(swatch, title.children[1] || null);
      this.tooltipEl.replaceChildren(title, grid);
      this.tooltipEl.hidden = false;
      this.positionTooltip(event);
    }

    positionTooltip(event) {
      if (this.tooltipEl.hidden) return;
      const pad = 10;
      const gap = 14;
      const width = this.tooltipEl.offsetWidth;
      const height = this.tooltipEl.offsetHeight;
      let left = event.clientX + gap;
      let top = event.clientY + gap;
      if (left + width + pad > window.innerWidth) left = event.clientX - gap - width;
      if (top + height + pad > window.innerHeight) top = event.clientY - gap - height;
      this.tooltipEl.style.left = `${Math.round(clamp(left, pad, Math.max(pad, window.innerWidth - width - pad)))}px`;
      this.tooltipEl.style.top = `${Math.round(clamp(top, pad, Math.max(pad, window.innerHeight - height - pad)))}px`;
    }

    hideTooltip() {
      if (this.tooltipEl) this.tooltipEl.hidden = true;
    }

    onKeyDown(event) {
      const cell = event.target.closest('.matrix-cell');
      if (!cell || cell.disabled) return;
      const keyMap = { ArrowLeft: [0, -1], ArrowRight: [0, 1], ArrowUp: [-1, 0], ArrowDown: [1, 0] };
      let row = ROWS.indexOf(cell.dataset.well.replace(/\d+$/, ''));
      let col = Number(cell.dataset.well.replace(/^[A-Z]+/, '')) - 1;
      if (keyMap[event.key]) {
        row += keyMap[event.key][0];
        col += keyMap[event.key][1];
      } else if (event.key === 'Home') col = 0;
      else if (event.key === 'End') col = COLS.length - 1;
      else return;
      event.preventDefault();
      row = clamp(row, 0, ROWS.length - 1);
      col = clamp(col, 0, COLS.length - 1);
      const well = `${ROWS[row]}${col + 1}`;
      if (!this.metaInfo[well]) return;
      this.hideTooltip();
      if (typeof this.onSelect === 'function') this.onSelect(well, 'matrix');
      window.requestAnimationFrame(() => {
        const next = this.matrixEl.querySelector(`[data-well="${well}"]`);
        if (next && !next.disabled) next.focus({ preventScroll: true });
      });
    }
  }

  /* ── 06. TableView ──────────────────────────────────────────────────── */

  class TableView {
    constructor({ tableEl, tbodyEl, wrapEl, emptyEl, emptyTextEl, countEl, onSelect }) {
      this.tableEl = tableEl;
      this.tbodyEl = tbodyEl;
      this.wrapEl = wrapEl;
      this.emptyEl = emptyEl;
      this.emptyTextEl = emptyTextEl;
      this.countEl = countEl;
      this.onSelect = onSelect;
      this.rows = [];
      this.total = 0;
      this.recordMap = {};
      this.tbodyEl.addEventListener('click', (event) => {
        const row = event.target.closest('tr[data-well]');
        if (!row) return;
        if (typeof this.onSelect === 'function') this.onSelect(row.dataset.well, 'table');
      });
      this.tbodyEl.addEventListener('keydown', (event) => this.onKeyDown(event));
      this.tableEl.querySelector('thead').addEventListener('click', (event) => {
        const button = event.target.closest('.sort-btn');
        if (!button) return;
        this.onSort(button.dataset.sort);
      });
    }

    bindFilters(elements, onChange) {
      elements.metal.addEventListener('change', () => onChange('metal', elements.metal.value));
      elements.ph.addEventListener('change', () => onChange('ph', elements.ph.value));
      elements.type.addEventListener('change', () => onChange('type', elements.type.value));
      elements.problem.addEventListener('change', () => onChange('problem', elements.problem.checked));
      elements.query.addEventListener('input', () => onChange('query', elements.query.value));
    }

    populateFilters() {
      const records = Object.values(recordsOf());
      const unique = (key) => {
        const map = new Map();
        for (const record of records) {
          const value = record ? record[key] : null;
          if (value === null || value === undefined || value === '') continue;
          map.set(String(value), String(value));
        }
        const keys = Array.from(map.keys());
        keys.sort((a, b) => (isNum(a) && isNum(b) ? Number(a) - Number(b) : collator.compare(a, b)));
        return keys.map((value) => ({ value, label: map.get(value) }));
      };
      this.setOptions(byId('filter-metal'), unique('metal'), '全部');
      this.setOptions(byId('filter-ph'), unique('ph'), '全部');
      this.setOptions(byId('filter-type'), unique('typ'), '全部');
      state.filters.metal = '';
      state.filters.ph = '';
      state.filters.type = '';
    }

    setOptions(select, options, placeholder) {
      const previous = select.value;
      const fragment = document.createDocumentFragment();
      const first = document.createElement('option');
      first.value = '';
      first.textContent = placeholder;
      fragment.appendChild(first);
      for (const option of options) {
        const node = document.createElement('option');
        node.value = option.value;
        node.textContent = option.label;
        fragment.appendChild(node);
      }
      select.replaceChildren(fragment);
      select.value = options.some((option) => option.value === previous) ? previous : '';
    }

    onSort(key) {
      const sort = state.sort;
      if (sort.key === key) sort.dir = sort.dir === 'asc' ? 'desc' : 'asc';
      else {
        sort.key = key;
        sort.dir = ['well', 'metal', 'typ', 'label'].includes(key) ? 'asc' : 'desc';
      }
      this.render();
      const active = this.tableEl.querySelector(`.sort-btn[data-sort="${key}"]`);
      if (active) active.focus({ preventScroll: true });
    }

    matches(record, well) {
      const filters = state.filters;
      if (filters.metal && String(record.metal) !== filters.metal) return false;
      if (filters.ph && String(record.ph) !== filters.ph) return false;
      if (filters.type && String(record.typ) !== filters.type) return false;
      if (filters.problem && !isProblemWell(record)) return false;
      const query = filters.query.trim().toLowerCase();
      if (!query) return true;
      const haystack = [well, record.metal, record.typ, record.label, record.conc, record.ph]
        .filter((value) => value !== null && value !== undefined)
        .join(' ').toLowerCase();
      return query.split(/\s+/).every((token) => haystack.includes(token));
    }

    sortValue(entry) {
      const { rec: record, well } = entry;
      switch (state.sort.key) {
        case 'well': return WELLS.indexOf(well);
        case 'swatch': {
          const rgb = rgbTuple(record);
          return rgb ? relativeLuminance(rgb) : -1;
        }
        case 'metal': return record.metal ? String(record.metal) : null;
        case 'ph': return numericSuffix(record.ph);
        case 'conc': return numericSuffix(record.conc);
        case 'typ': return record.typ ? String(record.typ) : null;
        case 'rgb': {
          const rgb = rgbTuple(record);
          return rgb ? (rgb[0] << 16) + (rgb[1] << 8) + rgb[2] : null;
        }
        case 'hsl': return isNum(record.H) ? Number(record.H) : null;
        case 'd_rgb': return isNum(record.d_rgb) ? Number(record.d_rgb) : null;
        case 'd_e76': return isNum(record.d_e76) ? Number(record.d_e76) : null;
        case 'd_e00': return isNum(record.d_e00) ? Number(record.d_e00) : null;
        case 'confidence': return confidenceValue(record);
        case 'qc': return hasAlert(record) ? 3 : isInferred(record) ? 2 : record.verified ? 1 : 0;
        case 'label': return record.label ? String(record.label) : null;
        default: return null;
      }
    }

    sorted(rows) {
      const direction = state.sort.dir === 'asc' ? 1 : -1;
      return rows.map((row, index) => ({ ...row, value: this.sortValue(row), index })).sort((a, b) => {
        const av = a.value;
        const bv = b.value;
        if ((av === null || av === undefined) && (bv === null || bv === undefined)) return a.index - b.index;
        if (av === null || av === undefined) return 1;
        if (bv === null || bv === undefined) return -1;
        let compared = 0;
        if (typeof av === 'number' && typeof bv === 'number') compared = av - bv;
        else compared = collator.compare(String(av), String(bv));
        return compared === 0 ? a.index - b.index : compared * direction;
      });
    }

    render(session = state.session) {
      const records = recordsOf(session);
      this.recordMap = records;
      const available = WELLS.filter((well) => Boolean(records[well]));
      this.total = available.length;
      const filtered = available.filter((well) => this.matches(records[well], well)).map((well, index) => ({ well, rec: records[well], index }));
      this.rows = this.sorted(filtered).map(({ well, rec }) => ({ well, rec }));
      this.countEl.textContent = `${this.rows.length} / ${this.total}`;
      this.renderSortIndicators();
      if (!session) {
        this.tbodyEl.replaceChildren();
        this.emptyTextEl.textContent = '等待孔板分析结果';
        this.emptyEl.hidden = false;
        return;
      }
      const fragment = document.createDocumentFragment();
      for (const entry of this.rows) fragment.appendChild(this.buildRow(entry));
      this.tbodyEl.replaceChildren(fragment);
      this.emptyEl.hidden = this.rows.length > 0;
      if (this.rows.length === 0) this.emptyTextEl.textContent = '没有符合当前筛选条件的孔位';
    }

    renderSortIndicators() {
      const headers = this.tableEl.querySelectorAll('thead th');
      for (const th of headers) {
        const key = th.dataset.key;
        const active = state.sort.key === key;
        th.classList.toggle('is-sorted', Boolean(active));
        if (active) th.setAttribute('aria-sort', state.sort.dir === 'asc' ? 'ascending' : 'descending');
        else th.removeAttribute('aria-sort');
        const button = th.querySelector('.sort-btn');
        if (button) button.classList.toggle('is-active', Boolean(active));
      }
    }

    buildRow({ well, rec }) {
      const tr = make('tr');
      tr.dataset.well = well;
      const selected = state.selectedWell === well;
      tr.classList.toggle('is-selected', selected);
      tr.setAttribute('aria-selected', String(selected));
      const isTabStop = selected || (!state.selectedWell && this.rows[0] && this.rows[0].well === well);
      tr.tabIndex = isTabStop ? 0 : -1;

      const wellCell = make('td', 'cell-well');
      const dotClass = hasAlert(rec) ? 'is-alert' : isInferred(rec) ? 'is-inferred' : 'is-direct';
      wellCell.appendChild(make('span', `well-dot ${dotClass}`, ''));
      wellCell.appendChild(make('strong', 'mono', well));
      tr.appendChild(wellCell);

      const swatchCell = make('td', 'cell-swatch');
      const swatch = make('span', 'table-swatch', '');
      const empty = isEmptyWell(rec);
      swatch.style.background = rgbCss(rec);
      swatch.classList.toggle('is-empty', empty);
      swatch.title = `RGB ${rgbTriplet(rec)}`;
      swatchCell.appendChild(swatch);
      tr.appendChild(swatchCell);

      tr.appendChild(this.monoCell(rec.metal, 'cell-metal'));
      const phText = formatPh(rec.ph);
      const phCell = this.monoCell(phText, 'cell-ph');
      phCell.title = `pH ${phText}`;
      tr.appendChild(phCell);
      const concText = textReading(rec.conc);
      const concCell = this.monoCell(concText, 'cell-conc');
      if (rec.add) concCell.title = `${concText} · ${rec.add}`;
      tr.appendChild(concCell);
      const typCell = make('td', 'cell-type');
      if (rec.typ) {
        const typeText = String(rec.typ);
        const tone = /空白|blank/i.test(typeText) ? 'is-blank' : /质控|qc/i.test(typeText) ? 'is-qc' : /样品|sample/i.test(typeText) ? 'is-sample' : 'is-other';
        typCell.appendChild(make('span', `type-tag ${tone}`, typeText));
        typCell.title = typeText;
      } else typCell.appendChild(make('span', 'cell-dash', '—'));
      tr.appendChild(typCell);

      tr.appendChild(this.monoCell(rgbTriplet(rec), 'cell-rgb'));
      tr.appendChild(this.monoCell(hslTriplet(rec), 'cell-hsl'));
      tr.appendChild(this.monoCell(fixed(rec.d_rgb, 2), 'cell-drgb'));
      tr.appendChild(this.monoCell(fixed(rec.d_e76, 2), 'cell-de76'));
      tr.appendChild(this.monoCell(fixed(rec.d_e00, 2), 'cell-de00'));

      const confCell = make('td', 'cell-conf');
      const confidence = confidenceValue(rec);
      const confClass = rec.verified ? 'is-verified' : isInferred(rec) ? 'is-inferred' : 'is-direct';
      const badge = make('span', `conf-badge mono ${confClass}`, confidence.toFixed(2));
      if (isInferred(rec) && !rec.verified) {
        const confDot = make('span', 'conf-hollow-dot');
        confDot.setAttribute('aria-hidden', 'true');
        badge.prepend(confDot);
      }
      confCell.appendChild(badge);
      tr.appendChild(confCell);

      const qcCell = make('td', 'cell-qc');
      const flags = flagsOf(rec);
      const badgeWrap = make('span', 'qc-badges');
      for (const flag of flags.slice(0, 2)) {
        const info = describeFlag(flag);
        const qcBadge = make('span', `qc-badge is-${info.tone}`, info.short);
        qcBadge.title = flag;
        badgeWrap.appendChild(qcBadge);
      }
      if (isInferred(rec)) {
        const inferredBadge = make('span', 'qc-badge is-inferred', '推算');
        inferredBadge.title = '该孔未直接检出，由晶格在中心附近重新定位后采样';
        badgeWrap.appendChild(inferredBadge);
      }
      if (flags.length === 0 && !isInferred(rec)) badgeWrap.appendChild(make('span', 'qc-badge is-direct', '正常'));
      if (rec.verified) {
        const verifiedBadge = make('span', 'qc-badge is-verified', '✓');
        verifiedBadge.title = '已人工核验';
        badgeWrap.appendChild(verifiedBadge);
      }
      qcCell.appendChild(badgeWrap);
      tr.appendChild(qcCell);

      const labelCell = make('td', 'cell-label');
      const labelText = rec.label ? String(rec.label) : '';
      if (labelText) labelCell.appendChild(make('span', 'label-text', labelText));
      else labelCell.appendChild(make('span', 'cell-dash', '—'));
      if (labelText) labelCell.title = labelText;
      tr.appendChild(labelCell);
      return tr;
    }

    monoCell(text, className) {
      const td = make('td', className);
      const span = make('span', 'mono', text === null || text === undefined || text === '' ? '—' : text);
      td.appendChild(span);
      return td;
    }

    setSelected(well, { reveal = false, focus = false } = {}) {
      let selectedRow = null;
      for (const row of this.tbodyEl.querySelectorAll('tr[data-well]')) {
        const active = row.dataset.well === well;
        row.classList.toggle('is-selected', active);
        row.setAttribute('aria-selected', String(active));
        row.tabIndex = active ? 0 : -1;
        if (active) selectedRow = row;
      }
      if (!selectedRow) return;
      if (reveal) selectedRow.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      if (focus) selectedRow.focus({ preventScroll: true });
    }

    onKeyDown(event) {
      const row = event.target.closest('tr[data-well]');
      if (!row) return;
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        if (typeof this.onSelect === 'function') this.onSelect(row.dataset.well, 'table');
        return;
      }
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        const rows = Array.from(this.tbodyEl.querySelectorAll('tr[data-well]'));
        const index = rows.indexOf(row);
        const next = rows[index + (event.key === 'ArrowDown' ? 1 : -1)];
        if (!next) return;
        if (typeof this.onSelect === 'function') this.onSelect(next.dataset.well, 'table');
        window.requestAnimationFrame(() => next.focus({ preventScroll: false }));
      }
    }
  }

  /* ── 07. DetailCard ─────────────────────────────────────────────────── */

  const LAB_TYPES = ['样品', '本底', '空白', '质控', '参考-水', '留空', '未加样(空孔)'];

  class DetailCard {
    constructor() {
      this.elements = {
        empty: byId('detail-empty'),
        content: byId('detail-content'),
        well: byId('detail-well'),
        type: byId('detail-type'),
        currentSwatch: byId('detail-current-swatch'),
        currentHex: byId('detail-current-hex'),
        currentRgb: byId('detail-current-rgb'),
        blankLabel: byId('detail-blank-label'),
        baselineSwatch: byId('detail-baseline-swatch'),
        baselineHex: byId('detail-baseline-hex'),
        baselineRgb: byId('detail-baseline-rgb'),
        drgb: byId('detail-d-rgb'),
        de76: byId('detail-d-e76'),
        de00: byId('detail-d-e00'),
        coords: byId('detail-coords'),
        editor: byId('well-editor'),
        form: byId('well-edit-form'),
        target: byId('editor-target-well'),
        label: byId('edit-label'),
        typ: byId('edit-typ'),
        metal: byId('edit-metal'),
        ph: byId('edit-ph'),
        conc: byId('edit-conc'),
        blankRef: byId('edit-blank-ref'),
        apply: byId('btn-apply-edit'),
        cancel: byId('btn-cancel-edit'),
      };
    }

    render(session = state.session, well = state.selectedWell) {
      const records = recordsOf(session);
      const record = well ? records[well] : null;
      const el = this.elements;
      if (!session || !well || !record) {
        el.content.hidden = true;
        el.empty.hidden = false;
        return;
      }
      el.empty.hidden = true;
      el.content.hidden = false;
      const rgb = rgbTuple(record);
      el.well.textContent = well;
      el.type.textContent = record.typ ? String(record.typ) : '未分型';
      el.currentSwatch.style.background = rgb ? rgbCss(record) : '#E9EDF1';
      el.currentSwatch.title = `实测色 RGB(${rgbTriplet(record)})`;
      el.currentHex.textContent = rgbHex(rgb);
      el.currentRgb.textContent = `RGB ${rgb ? rgb.join(',') : '—'}`;

      const ref = record.blank_ref;
      const baselineRecord = ref !== null && ref !== undefined ? records[String(ref)] : null;
      const baselineRgb = rgbTuple(baselineRecord);
      el.blankLabel.textContent = baselineRecord ? `空白基准 · ${ref}` : '空白基准';
      el.baselineSwatch.classList.toggle('is-missing', !baselineRgb);
      el.baselineSwatch.classList.toggle('is-blank', Boolean(baselineRgb));
      el.baselineSwatch.style.background = baselineRgb ? rgbCss(baselineRecord) : 'transparent';
      el.baselineSwatch.title = baselineRgb ? `空白基准 ${ref} · RGB(${baselineRgb.join(', ')})` : '没有可用的空白基准';
      el.baselineHex.textContent = baselineRgb ? rgbHex(baselineRgb) : '—';
      el.baselineRgb.textContent = baselineRgb ? `RGB ${baselineRgb.join(',')}` : '无可用基准';
      el.drgb.textContent = fixed(record.d_rgb, 2);
      el.de76.textContent = fixed(record.d_e76, 2);
      el.de00.textContent = fixed(record.d_e00, 2);
      const center = (session.centers || {})[well];
      if (Array.isArray(center) && center.length >= 2) {
        el.coords.textContent = `x ${shortCoord(center[0])} · y ${shortCoord(center[1])}`;
      } else if (center && isNum(center.x) && isNum(center.y)) {
        el.coords.textContent = `x ${shortCoord(center.x)} · y ${shortCoord(center.y)}`;
      } else {
        el.coords.textContent = 'x — · y —';
      }
      const verified = Boolean(record.verified);
      el.well.title = verified ? `${well} · 已人工核验` : well;
      el.content.dataset.well = well;
    }

    populateEditor(well, record) {
      const el = this.elements;
      if (!el.form || !record) return;
      el.target.textContent = well;
      el.label.value = record.label === null || record.label === undefined ? '' : String(record.label);
      const type = record.typ === null || record.typ === undefined ? '' : String(record.typ);
      for (const option of Array.from(el.typ.querySelectorAll('option[data-dynamic]'))) option.remove();
      if (type && !Array.from(el.typ.options).some((option) => option.value === type)) {
        const option = new Option(`${type}（现有值）`, type);
        option.dataset.dynamic = 'true';
        el.typ.add(option);
      }
      el.typ.value = type;
      el.metal.value = record.metal === null || record.metal === undefined ? '' : String(record.metal);
      el.ph.value = record.ph === null || record.ph === undefined ? '' : String(record.ph);
      el.conc.value = record.conc === null || record.conc === undefined ? '' : String(record.conc);
      el.blankRef.value = record.blank_ref === null || record.blank_ref === undefined ? '' : String(record.blank_ref);
      el.form.dataset.well = well;
    }

    readEditor() {
      const el = this.elements;
      return {
        label: el.label.value,
        typ: el.typ.value,
        metal: el.metal.value.trim(),
        ph: el.ph.value.trim(),
        conc: el.conc.value.trim(),
        blank_ref: el.blankRef.value.trim(),
      };
    }

    setEditorBusy(busy) {
      const el = this.elements;
      for (const control of [el.label, el.typ, el.metal, el.ph, el.conc, el.blankRef]) {
        if (control) control.disabled = Boolean(busy);
      }
      if (el.apply) el.apply.disabled = Boolean(busy);
      if (el.cancel) el.cancel.disabled = Boolean(busy);
    }
  }

  /* ── 08. Feedback ───────────────────────────────────────────────────── */

  const MAX_UPLOAD_BYTES = 25 * 1024 * 1024;
  const IMAGE_NAME_PATTERN = /\.(jpe?g|png)$/i;

  const Progress = {
    timer: null,
    step: 0,
    token: 0,
    steps: [],
    isActive: false,

    start() {
      this.token += 1;
      this.isActive = true;
      this.step = 0;
      this.steps = Array.from(document.querySelectorAll('[data-progress-step]'));
      const overlay = byId('analysis-loading');
      if (overlay) overlay.hidden = false;
      this.render();
      window.clearInterval(this.timer);
      this.timer = window.setInterval(() => {
        if (this.step < this.steps.length - 1) {
          this.step += 1;
          this.render();
        } else {
          window.clearInterval(this.timer);
          this.timer = null;
        }
      }, 420);
    },

    render() {
      const progress = [9, 37, 63, 88][this.step] ?? 9;
      for (const [index, step] of this.steps.entries()) {
        step.classList.toggle('is-done', index < this.step);
        step.classList.toggle('is-active', index === this.step);
      }
      const bar = byId('progress-bar');
      const pct = byId('progress-pct');
      if (bar) bar.style.width = `${progress}%`;
      if (pct) pct.textContent = `${progress}%`;
    },

    async finish(success) {
      window.clearInterval(this.timer);
      this.timer = null;
      const token = ++this.token;
      const overlay = byId('analysis-loading');
      if (success) {
        for (const step of this.steps) {
          step.classList.remove('is-active');
          step.classList.add('is-done');
        }
        const bar = byId('progress-bar');
        const pct = byId('progress-pct');
        if (bar) bar.style.width = '100%';
        if (pct) pct.textContent = '100%';
        await wait(REDUCED_MOTION.matches ? 0 : 210);
        if (token !== this.token) return;
      }
      this.isActive = false;
      if (overlay) overlay.hidden = true;
    },
  };

  const Feedback = {
    showError(error, fallbackTitle = '操作失败') {
      const banner = byId('error-banner');
      const title = byId('error-title');
      const message = byId('error-message');
      const toggle = byId('error-detail-toggle');
      const detail = byId('error-detail');
      if (!banner || !title || !message || !toggle || !detail) return;
      let headline = fallbackTitle;
      let summary = '';
      let technical = '';
      if (error instanceof ApiError) {
        summary = error.message;
        technical = error.details || error.stack || '';
        if (error.status > 0) technical = `HTTP ${error.status}\n${technical}`;
      } else if (error instanceof Error) {
        summary = error.message || fallbackTitle;
        technical = error.stack || summary;
      } else {
        summary = String(error || fallbackTitle);
        technical = summary;
      }
      title.textContent = headline;
      message.textContent = summary;
      message.title = summary;
      detail.textContent = technical || summary;
      detail.hidden = true;
      toggle.setAttribute('aria-expanded', 'false');
      toggle.hidden = !technical;
      banner.hidden = false;
    },

    dismissError() {
      const banner = byId('error-banner');
      const detail = byId('error-detail');
      const toggle = byId('error-detail-toggle');
      if (banner) banner.hidden = true;
      if (detail) detail.hidden = true;
      if (toggle) toggle.setAttribute('aria-expanded', 'false');
    },

    init() {
      const dismiss = byId('error-dismiss');
      const toggle = byId('error-detail-toggle');
      const detail = byId('error-detail');
      if (dismiss) dismiss.addEventListener('click', () => this.dismissError());
      if (toggle && detail) {
        toggle.addEventListener('click', () => {
          const opening = detail.hidden;
          detail.hidden = !opening;
          toggle.setAttribute('aria-expanded', String(opening));
          toggle.textContent = opening ? '收起详情' : '技术详情';
        });
      }
    },

    toast(message, { type = 'info', duration = 4600, action = null } = {}) {
      const container = byId('toast-container');
      if (!container) return null;
      const node = make('div', `toast is-${type}`);
      node.setAttribute('role', type === 'error' ? 'alert' : 'status');
      const glyph = make('span', 'toast-glyph');
      const iconName = type === 'success' ? 'success' : type === 'error' || type === 'warning' ? 'warning' : 'info';
      glyph.innerHTML = icon(iconName);
      const text = make('span', 'toast-text', message);
      node.appendChild(glyph);
      node.appendChild(text);
      let timer = null;
      const close = () => {
        window.clearTimeout(timer);
        node.classList.add('is-leaving');
        window.setTimeout(() => node.remove(), REDUCED_MOTION.matches ? 0 : 180);
      };
      if (action && typeof action.onClick === 'function') {
        const button = make('button', 'toast-action', action.label || '打开');
        button.type = 'button';
        button.addEventListener('click', () => {
          close();
          Promise.resolve().then(() => action.onClick()).catch((error) => this.showError(error, '操作失败'));
        });
        node.appendChild(button);
      }
      const closeButton = make('button', 'toast-close');
      closeButton.type = 'button';
      closeButton.title = '关闭通知';
      closeButton.setAttribute('aria-label', '关闭通知');
      closeButton.innerHTML = icon('close');
      closeButton.addEventListener('click', close);
      node.appendChild(closeButton);
      container.appendChild(node);
      if (duration > 0) timer = window.setTimeout(close, duration);
      return node;
    },
  };

  /* ── 09. Workbench controller / navigation / shortcuts ─────────────── */

  const ui = {};
  let renderer = null;
  let matrix = null;
  let table = null;
  let detail = null;
  let dragDepth = 0;
  let arrowTimer = null;
  const pendingArrowAdjustments = new Map();

  function readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const text = typeof reader.result === 'string' ? reader.result : '';
        const comma = text.indexOf(',');
        if (comma < 0) {
          reject(new Error('浏览器未能完成图像编码，请重试。'));
          return;
        }
        resolve(text.slice(comma + 1));
      };
      reader.onerror = () => reject(new Error('读取本地图像文件失败，请确认文件未被占用。'));
      reader.readAsDataURL(file);
    });
  }

  function selectedPlatePayload() {
    return state.plateId && state.plateId !== 'auto' ? state.plateId : null;
  }

  function resetFilters() {
    state.filters.metal = '';
    state.filters.ph = '';
    state.filters.type = '';
    state.filters.problem = false;
    state.filters.query = '';
    if (ui.filterMetal) ui.filterMetal.value = '';
    if (ui.filterPh) ui.filterPh.value = '';
    if (ui.filterType) ui.filterType.value = '';
    if (ui.filterProblem) ui.filterProblem.checked = false;
    if (ui.filterQuery) ui.filterQuery.value = '';
  }

  function syncControls() {
    if (!ui.plateSelect) return;
    const busy = mutationBlocked();
    const hasSession = Boolean(state.session);
    ui.plateSelect.disabled = !state.meta || busy;
    if (ui.btnImport) ui.btnImport.disabled = !state.meta || busy;
    if (ui.btnEmptyImport) ui.btnEmptyImport.disabled = !state.meta || busy;
    if (ui.btnReanalyze) ui.btnReanalyze.disabled = !hasSession || busy;
    if (ui.btnExport) ui.btnExport.disabled = !hasSession || busy;
    for (const id of ['filterMetal', 'filterPh', 'filterType', 'filterProblem', 'filterQuery']) {
      if (ui[id]) ui[id].disabled = !hasSession || state.busy.analysis;
    }
    if (ui.sourceButtons) {
      for (const button of ui.sourceButtons) button.disabled = !hasSession || state.busy.analysis;
    }
    if (ui.btnPrevIssue) ui.btnPrevIssue.disabled = !hasSession || busy || state.issueWells.length === 0;
    if (ui.btnNextIssue) ui.btnNextIssue.disabled = !hasSession || busy || state.issueWells.length === 0;
    if (ui.btnBrowseMode) updateRevisionUi();
  }

  function setConnection(kind, text) {
    if (!ui.statusDot || !ui.statusConnection) return;
    ui.statusDot.classList.remove('is-online', 'is-offline', 'is-pending');
    ui.statusDot.classList.add(`is-${kind}`);
    ui.statusConnection.textContent = text;
  }

  function updateTemplateUi(meta = state.meta) {
    if (!meta || !ui.templateLabel) return;
    const path = meta.current_template_path;
    if (path) {
      const name = String(path).split(/[\\/]/).pop() || String(path);
      ui.templateLabel.textContent = name;
      ui.templateLabel.title = String(path);
      if (ui.templateStatus) ui.templateStatus.title = `当前使用外部模板：${path}`;
      if (ui.templateDot) ui.templateDot.className = 'template-dot is-custom';
      ui.templateStatus.classList.add('has-custom');
    } else {
      const count = Array.isArray(meta.builtin_plate_ids) ? meta.builtin_plate_ids.length : Object.keys(meta.plate_meta || {}).length;
      ui.templateLabel.textContent = `内置 ${count} 板模板`;
      ui.templateLabel.title = '使用引擎内置标签模板';
      if (ui.templateStatus) ui.templateStatus.title = `当前使用内置 ${count} 板模板`;
      if (ui.templateDot) ui.templateDot.className = 'template-dot is-builtin';
      ui.templateStatus.classList.remove('has-custom');
    }
  }

  function populatePlateSelect(meta) {
    if (!ui.plateSelect) return;
    const fragment = document.createDocumentFragment();
    const auto = document.createElement('option');
    auto.value = 'auto';
    auto.textContent = 'AUTO · 自动推断';
    fragment.appendChild(auto);
    const metadata = meta.plate_meta || {};
    for (const [pid, info] of Object.entries(metadata)) {
      const option = document.createElement('option');
      option.value = pid;
      option.textContent = `${pid} · ${(info && info.reagent) || '未命名板型'}`;
      if (info && info.target) option.title = `目标：${info.target}｜显色：${info.color || '—'}｜窗口：${info.window || '—'}`;
      fragment.appendChild(option);
    }
    if (!Object.prototype.hasOwnProperty.call(metadata, 'P0')) {
      const p0 = document.createElement('option');
      p0.value = 'P0';
      p0.textContent = 'P0 · 自定义板';
      fragment.appendChild(p0);
    }
    ui.plateSelect.replaceChildren(fragment);
    ui.plateSelect.value = state.plateId;
  }

  function setSourceButtons(kind) {
    if (!ui.sourceButtons) return;
    for (const button of ui.sourceButtons) {
      const active = button.dataset.kind === kind;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-pressed', String(active));
    }
  }

  function verifiedWellsOf(session = state.session) {
    if (!session) return [];
    const records = recordsOf(session);
    const fromRecords = WELLS.filter((well) => records[well] && records[well].verified);
    const fromServer = Array.isArray(session.verified_wells) ? session.verified_wells.filter((well) => WELLS.includes(well)) : [];
    return Array.from(new Set([...fromRecords, ...fromServer]));
  }

  function updateSessionChrome(session = state.session) {
    if (!ui.routeBadge) return;
    ui.routeBadge.classList.remove('is-direct', 'is-inferred', 'is-mixed', 'is-empty');
    if (!session) {
      ui.routeBadge.textContent = '待分析';
      ui.routeBadge.title = '导入原图后显示定位路径';
      ui.statDetected.textContent = '—';
      ui.statInferred.textContent = '—';
      ui.statAlerts.textContent = '—';
      ui.statVerified.textContent = '—';
      if (ui.statIssueRemaining) ui.statIssueRemaining.textContent = '—';
      ui.statusSession.textContent = '未载入样本';
      ui.statusEngine.textContent = 'BroadTable 待连接';
      ui.statusZoom.textContent = '缩放 —';
      ui.zoomReadout.textContent = '—';
      if (ui.warningBand) ui.warningBand.hidden = true;
      if (ui.warningText) ui.warningText.replaceChildren();
      return;
    }
    const records = recordsOf(session);
    const alertCount = WELLS.filter((well) => hasAlert(records[well])).length;
    const verifiedCount = verifiedWellsOf(session).length;
    const route = String(session.route || '').trim();
    const routeText = !route ? '未标记路径' : /hough/i.test(route) ? 'HOUGH · 圆检测定位' : /direct/i.test(route) && !/inferred|fallback|mixed/i.test(route) ? 'DIRECT · 直接晶格' : /mixed|hybrid/i.test(route) ? 'MIXED · 混合定位' : /inferred|fallback|grid/i.test(route) ? 'INFERRED · 晶格推算' : route;
    ui.routeBadge.textContent = routeText;
    ui.routeBadge.title = `后端定位路径：${route || '—'}`;
    ui.routeBadge.classList.add(/inferred|fallback|grid/i.test(route) && !/direct/i.test(route) ? 'is-inferred' : alertCount > 0 ? 'is-mixed' : 'is-direct');
    ui.statDetected.textContent = String(Number.isFinite(Number(session.detected_wells)) ? Number(session.detected_wells) : WELLS.filter((well) => records[well] && !isInferred(records[well])).length);
    ui.statInferred.textContent = String(Number.isFinite(Number(session.inferred_wells)) ? Number(session.inferred_wells) : WELLS.filter((well) => isInferred(records[well])).length);
    ui.statAlerts.textContent = String(alertCount);
    ui.statVerified.textContent = String(verifiedCount);
    if (ui.statIssueRemaining) ui.statIssueRemaining.textContent = String(WELLS.filter((well) => records[well] && isProblemWell(records[well]) && !records[well].verified).length);
    ui.statusSession.textContent = `${session.image_name || '当前样本'} · ${session.plate_id || '—'} ${session.reagent || ''}`.trim();
    ui.statusEngine.textContent = `BroadTable 引擎 v${(state.meta && state.meta.version) || '—'}`;
    const warnings = Array.isArray(session.warnings) ? session.warnings.filter((item) => item !== null && item !== undefined && String(item).trim()) : [];
    if (ui.warningBand && ui.warningText) {
      ui.warningBand.hidden = warnings.length === 0;
      const fragment = document.createDocumentFragment();
      for (const raw of warnings) {
        const info = describeWarning(raw);
        const item = make('span', `warning-item warning-${info.code.toLowerCase()}`, info.text);
        item.title = String(raw);
        if (warnings.length > 1) item.dataset.index = String(fragment.childNodes.length + 1);
        fragment.appendChild(item);
      }
      ui.warningText.replaceChildren(fragment);
    }
  }

  function updateIssueNavigation() {
    const records = recordsOf(state.session);
    state.issueWells = state.session ? WELLS.filter((well) => records[well] && isProblemWell(records[well]) && !records[well].verified) : [];
    syncControls();
  }

  function mutationBlocked() {
    return Boolean(state.busy.analysis || state.busy.exporting || state.busy.picking || state.busy.revising || state.busy.editing);
  }

  function centerXY(center) {
    if (Array.isArray(center)) return [Number(center[0]), Number(center[1])];
    if (center && typeof center === 'object') return [Number(center.x), Number(center.y)];
    return [NaN, NaN];
  }

  function updateRevisionUi() {
    const session = state.session;
    const editable = Boolean(session && session.session_id && !session.readonly);
    if (!editable) state.editMode = 'browse';
    const correcting = editable && state.editMode === 'correct';
    const busy = mutationBlocked();
    if (renderer && renderer.editMode !== (correcting ? 'correct' : 'browse')) {
      renderer.setEditMode(correcting ? 'correct' : 'browse');
    }
    if (ui.btnBrowseMode) {
      ui.btnBrowseMode.disabled = !editable || busy;
      ui.btnBrowseMode.classList.toggle('is-active', !correcting);
      ui.btnBrowseMode.setAttribute('aria-pressed', String(!correcting));
    }
    if (ui.btnCorrectModeToggle) {
      ui.btnCorrectModeToggle.disabled = !editable || busy;
      ui.btnCorrectModeToggle.classList.toggle('is-active', correcting);
      ui.btnCorrectModeToggle.setAttribute('aria-pressed', String(correcting));
    }
    const geometryCount = state.revisions.geometry.size;
    const metaCount = state.revisions.meta.size;
    const revisionCount = geometryCount + metaCount;
    const revised = Boolean(session && revisionCount > 0);
    const exported = Boolean(revised && state.revisions.exported);
    if (ui.exportRevisionBadge) {
      ui.exportRevisionBadge.hidden = !revised;
      ui.exportRevisionBadge.textContent = exported ? '已导出 · 含人工修订' : '含人工修订';
    }
    if (ui.btnExport) ui.btnExport.classList.toggle('is-revisions-exported', exported);
    if (ui.detailRevisionState) {
      let text = '未修订';
      if (session && revisionCount > 0) {
        const parts = [];
        if (geometryCount > 0) parts.push(`坐标 ${geometryCount} 孔`);
        if (metaCount > 0) parts.push(`标签 ${metaCount} 孔`);
        text = `${parts.join(' · ')}${exported ? ' · 已导出' : ' · 待导出'}`;
      }
      ui.detailRevisionState.textContent = text;
      ui.detailRevisionState.title = text;
      ui.detailRevisionState.classList.toggle('has-revisions', revised);
      ui.detailRevisionState.classList.toggle('is-exported', exported);
    }
    updateDetailActions();
  }

  function updateDetailActions() {
    const session = state.session;
    const records = recordsOf(session);
    const well = state.selectedWell;
    const record = well ? records[well] : null;
    const editable = Boolean(session && well && record && session.session_id && !session.readonly);
    const busy = mutationBlocked();
    const verified = Boolean(record && record.verified);
    const center = editable ? centerXY((session.centers || {})[well]) : [NaN, NaN];
    const original = editable ? centerXY((session.orig_centers || {})[well]) : [NaN, NaN];
    const offset = Number.isFinite(center[0]) && Number.isFinite(original[0]) && Number.isFinite(center[1]) && Number.isFinite(original[1])
      && (Math.abs(center[0] - original[0]) > 0.6 || Math.abs(center[1] - original[1]) > 0.6);
    const remaining = state.issueWells.length;
    if (ui.btnCorrectMode) {
      ui.btnCorrectMode.disabled = !editable || busy;
      ui.btnCorrectMode.classList.toggle('is-active', state.editMode === 'correct');
    }
    if (ui.btnToggleVerify) {
      ui.btnToggleVerify.disabled = !editable || busy;
      ui.btnToggleVerify.classList.toggle('is-active', verified);
      ui.btnToggleVerify.setAttribute('aria-pressed', String(verified));
      if (ui.btnToggleVerifyText) ui.btnToggleVerifyText.textContent = verified ? '取消人工核验' : '标记已人工核验';
    }
    if (ui.btnResetWell) {
      ui.btnResetWell.disabled = !editable || busy || !offset;
      ui.btnResetWell.classList.toggle('is-active', offset);
    }
    if (ui.btnVerifyNext) {
      ui.btnVerifyNext.disabled = !editable || busy || (verified && remaining === 0);
      if (ui.btnVerifyNextText) ui.btnVerifyNextText.textContent = verified ? '下一问题孔' : '核验并下一孔';
    }
    if (ui.btnEditWell) {
      const open = Boolean(editable && state.editorWell === well);
      ui.btnEditWell.disabled = !editable || busy;
      ui.btnEditWell.classList.toggle('is-active', open);
      ui.btnEditWell.setAttribute('aria-expanded', String(open));
    }
    if (detail && detail.elements) detail.setEditorBusy(busy || !editable);
  }

  function closeEditor({ restoreFocus = false } = {}) {
    const hadEditor = Boolean(state.editorWell);
    state.editorWell = null;
    if (detail && detail.elements) {
      if (detail.elements.editor) detail.elements.editor.hidden = true;
      detail.setEditorBusy(false);
    }
    if (ui.btnEditWell) {
      ui.btnEditWell.classList.remove('is-active');
      ui.btnEditWell.setAttribute('aria-expanded', 'false');
      if (restoreFocus && hadEditor) ui.btnEditWell.focus({ preventScroll: true });
    }
  }

  function openEditor(well = state.selectedWell, { focus = true } = {}) {
    const record = well ? recordsOf(state.session)[well] : null;
    if (!state.session || !record || state.session.readonly || mutationBlocked() || !detail || !detail.elements.form) return;
    state.editorWell = well;
    detail.populateEditor(well, record);
    detail.elements.editor.hidden = false;
    detail.setEditorBusy(false);
    if (ui.btnEditWell) {
      ui.btnEditWell.classList.add('is-active');
      ui.btnEditWell.setAttribute('aria-expanded', 'true');
    }
    updateDetailActions();
    if (focus) window.requestAnimationFrame(() => {
      if (state.editorWell === well && detail.elements.label) {
        detail.elements.label.focus({ preventScroll: true });
        detail.elements.label.select();
      }
    });
  }

  function clearPendingArrowAdjustments() {
    if (arrowTimer !== null) window.clearTimeout(arrowTimer);
    arrowTimer = null;
    pendingArrowAdjustments.clear();
  }

  function syncGeometryRevisions(wells) {
    if (!state.session) return;
    const centers = state.session.centers || {};
    const originals = state.session.orig_centers || {};
    for (const well of wells) {
      const current = centerXY(centers[well]);
      const original = centerXY(originals[well]);
      const moved = Number.isFinite(current[0]) && Number.isFinite(original[0])
        && (Math.abs(current[0] - original[0]) > 0.6 || Math.abs(current[1] - original[1]) > 0.6);
      if (moved) state.revisions.geometry.add(well);
      else state.revisions.geometry.delete(well);
    }
  }

  function applySessionPatch(patch) {
    const session = state.session;
    if (!session || !patch || typeof patch !== 'object') throw new Error('后端返回了无效的孔位修订结果。');
    for (const key of ['records', 'centers', 'verified_wells', 'warnings', 'summary']) {
      if (Object.prototype.hasOwnProperty.call(patch, key) && patch[key] !== undefined) session[key] = patch[key];
    }
    if (Array.isArray(session.verified_wells)) session.verified_wells = Array.from(new Set(session.verified_wells));
    session.label_png_bytes = null;
  }

  function refreshAfterRevision({ syncEditor = false } = {}) {
    const session = state.session;
    if (!session) return;
    const records = recordsOf(session);
    renderer.syncSession(session);
    matrix.render(session);
    matrix.selectWell(state.selectedWell);
    table.render(session);
    table.setSelected(state.selectedWell);
    if (syncEditor && state.editorWell && records[state.editorWell]) detail.populateEditor(state.editorWell, records[state.editorWell]);
    detail.render(session, state.selectedWell);
    updateSessionChrome(session);
    updateIssueNavigation();
  }

  async function performRecompute(changes, {
    geometryWells = [],
    clearedGeometry = [],
    successMessage = '',
    errorTitle = '采样圆重算失败',
    after = null,
  } = {}) {
    if (!state.session || mutationBlocked()) return false;
    const session = state.session;
    state.busy.revising = true;
    Feedback.dismissError();
    syncControls();
    try {
      const patch = await API.recompute(session.session_id, changes);
      if (state.session !== session) return false;
      applySessionPatch(patch);
      syncGeometryRevisions(geometryWells);
      for (const well of clearedGeometry) state.revisions.geometry.delete(well);
      state.revisions.exported = false;
      renderer.invalidateLabel();
      refreshAfterRevision();
      if (typeof after === 'function') after();
      if (successMessage) Feedback.toast(successMessage, { type: 'success', duration: 3600 });
      return true;
    } catch (error) {
      Feedback.showError(error, errorTitle);
      if (renderer) renderer.requestDraw();
      return false;
    } finally {
      state.busy.revising = false;
      syncControls();
    }
  }

  async function handleCenterCommit(well, x, y) {
    if (!state.session || !state.editMode || !Number.isFinite(Number(x)) || !Number.isFinite(Number(y))) return false;
    const center = [Math.round(Number(x)), Math.round(Number(y))];
    const ok = await performRecompute({ center_updates: { [well]: center } }, {
      geometryWells: [well],
      errorTitle: `${well} 采样圆心纠偏失败`,
    });
    return ok;
  }

  async function flushArrowAdjustments() {
    if (arrowTimer !== null) window.clearTimeout(arrowTimer);
    arrowTimer = null;
    if (!state.session || pendingArrowAdjustments.size === 0) return true;
    if (mutationBlocked()) {
      arrowTimer = window.setTimeout(() => { void flushArrowAdjustments(); }, 80);
      return false;
    }
    const session = state.session;
    const updates = {};
    const wells = [];
    for (const [well, offset] of pendingArrowAdjustments.entries()) {
      const center = centerXY((session.centers || {})[well]);
      if (!Number.isFinite(center[0]) || !Number.isFinite(center[1])) continue;
      const nx = clamp(Math.round(center[0]) + offset[0], 0, Math.max(0, Number(session.image_width) - 1 || Infinity));
      const ny = clamp(Math.round(center[1]) + offset[1], 0, Math.max(0, Number(session.image_height) - 1 || Infinity));
      if (nx === Math.round(center[0]) && ny === Math.round(center[1])) continue;
      updates[well] = [nx, ny];
      wells.push(well);
    }
    pendingArrowAdjustments.clear();
    if (wells.length === 0) return true;
    return performRecompute({ center_updates: updates }, {
      geometryWells: wells,
      errorTitle: '方向键微调失败',
    });
  }

  function scheduleArrowAdjustment(well, dx, dy) {
    if (!state.session || !well || !recordsOf(state.session)[well] || state.session.readonly) return false;
    if (state.busy.analysis || state.busy.exporting || state.busy.picking || state.busy.editing) return false;
    const previous = pendingArrowAdjustments.get(well) || [0, 0];
    pendingArrowAdjustments.set(well, [previous[0] + dx, previous[1] + dy]);
    if (arrowTimer !== null) window.clearTimeout(arrowTimer);
    arrowTimer = window.setTimeout(() => { arrowTimer = null; void flushArrowAdjustments(); }, 120);
    return true;
  }

  function renderDataViews() {
    matrix.render(state.session);
    matrix.selectWell(state.selectedWell);
    table.render(state.session);
    detail.render(state.session, state.selectedWell);
  }

  function clearWorkbench() {
    clearPendingArrowAdjustments();
    closeEditor();
    state.revisions.geometry.clear();
    state.revisions.meta.clear();
    state.revisions.exported = false;
    state.editMode = 'browse';
    if (renderer) renderer.releaseImages();
    if (renderer) renderer.setEditMode('browse');
    state.session = null;
    state.selectedWell = null;
    state.issueWells = [];
    resetFilters();
    setSourceButtons('orig');
    matrix.render(null);
    table.populateFilters();
    table.render(null);
    detail.render(null, null);
    updateSessionChrome(null);
    syncControls();
  }

  async function commitAnalysis(session) {
    if (!session || typeof session !== 'object' || !session.session_id) {
      throw new Error('引擎返回的数据缺少会话标识。');
    }
    if (!session.records || typeof session.records !== 'object') {
      throw new Error('引擎返回的数据缺少 96 孔读数。');
    }
    clearPendingArrowAdjustments();
    closeEditor();
    state.revisions.geometry.clear();
    state.revisions.meta.clear();
    state.revisions.exported = false;
    state.editMode = 'browse';
    await renderer.setSession(session);
    renderer.setEditMode('browse');
    state.session = session;
    state.selectedWell = null;
    state.canvasKind = 'orig';
    resetFilters();
    setSourceButtons('orig');
    matrix.render(session);
    table.populateFilters();
    table.render(session);
    detail.render(session, null);
    updateSessionChrome(session);
    updateIssueNavigation();
    renderer.syncSession(session);
    renderer.onViewChange(renderer.zoom);
  }

  async function executeAnalysis(payloadProvider) {
    if (mutationBlocked()) return;
    clearPendingArrowAdjustments();
    state.busy.analysis = true;
    Feedback.dismissError();
    syncControls();
    Progress.start();
    let succeeded = false;
    try {
      const payload = await payloadProvider();
      const session = await API.analyze(payload);
      await commitAnalysis(session);
      succeeded = true;
    } catch (error) {
      Feedback.showError(error, '单板分析失败');
    } finally {
      await Progress.finish(succeeded);
      state.busy.analysis = false;
      syncControls();
    }
  }

  async function handleImport() {
    if (!state.meta || mutationBlocked()) return;
    state.busy.picking = true;
    Feedback.dismissError();
    syncControls();
    let path = '';
    try {
      const picked = await API.pickFile('image', '选择孔板原图');
      if (picked.cancelled) return;
      path = picked.path || '';
      if (!path) throw new Error('文件对话框未返回有效路径。');
    } catch (error) {
      Feedback.showError(error, '无法选择原图');
      return;
    } finally {
      state.busy.picking = false;
      syncControls();
    }
    await executeAnalysis(() => ({ img_path: path, plate_id: selectedPlatePayload() }));
  }

  async function analyzeDroppedFile(file) {
    if (mutationBlocked()) return;
    const name = file && file.name ? file.name : '';
    const type = file && file.type ? String(file.type).toLowerCase() : '';
    if (!IMAGE_NAME_PATTERN.test(name) && !['image/jpeg', 'image/jpg', 'image/png'].includes(type)) {
      Feedback.showError(new Error('请选择 JPG / JPEG / PNG 格式的孔板原图。'), '图像格式不支持');
      return;
    }
    if (Number(file.size) > MAX_UPLOAD_BYTES) {
      Feedback.showError(new Error(`图像文件 ${(file.size / 1048576).toFixed(1)} MB，超过 25 MB 的本地导入上限。`), '图像文件过大');
      return;
    }
    await executeAnalysis(async () => ({
      filename: file.name,
      content_base64: await readFileAsBase64(file),
      plate_id: selectedPlatePayload(),
    }));
  }

  async function handleReanalyze() {
    if (!state.session || !state.meta || mutationBlocked()) return;
    const imagePath = state.session.image_path;
    if (!imagePath) {
      Feedback.showError(new Error('当前会话没有可重新读取的本地原图路径。'), '重新识别失败');
      return;
    }
    await executeAnalysis(() => ({ img_path: imagePath, plate_id: selectedPlatePayload() }));
  }

  async function handleExport() {
    if (!state.session || mutationBlocked()) return;
    if (arrowTimer !== null || pendingArrowAdjustments.size > 0) {
      const flushed = await flushArrowAdjustments();
      if (!flushed || !state.session) return;
    }
    state.busy.exporting = true;
    Feedback.dismissError();
    syncControls();
    try {
      const picked = await API.pickDir('选择 4 件套导出目录');
      if (picked.cancelled) return;
      const outDir = picked.path || '';
      if (!outDir) throw new Error('目录对话框未返回有效路径。');
      const result = await API.exportSingle(state.session.session_id, outDir);
      const exportDir = result.out_dir || outDir;
      const session = state.session;
      state.revisions.exported = true;
      updateRevisionUi();
      Feedback.toast(`已导出 4 件套 · ${session.plate_id || ''} ${session.reagent || ''}`.trim(), {
        type: 'success',
        duration: 9000,
        action: { label: '打开导出目录', onClick: () => openLocalPath(exportDir) },
      });
    } catch (error) {
      Feedback.showError(error, '导出失败');
    } finally {
      state.busy.exporting = false;
      syncControls();
    }
  }

  async function openLocalPath(path) {
    if (!path) return;
    try {
      await API.openPath(path);
    } catch (error) {
      Feedback.showError(error, '打开本地路径失败');
    }
  }

  async function switchCanvasKind(kind) {
    if (!state.session || !renderer || mutationBlocked() || kind === state.canvasKind) return;
    if (kind === 'label' && state.editMode === 'correct') {
      state.editMode = 'browse';
      renderer.setEditMode('browse');
      syncControls();
    }
    Feedback.dismissError();
    try {
      const actual = await renderer.setKind(kind);
      state.canvasKind = actual;
      setSourceButtons(actual);
      updateRevisionUi();
    } catch (error) {
      state.canvasKind = renderer.currentKind;
      setSourceButtons(state.canvasKind);
      Feedback.showError(error, kind === 'label' ? '标签图预览失败' : '原图载入失败');
    }
  }

  async function setCorrectMode(force) {
    if (!state.session || !renderer) return;
    const next = typeof force === 'boolean' ? force : state.editMode !== 'correct';
    if (next) {
      if (mutationBlocked()) return;
      if (state.canvasKind !== 'orig') {
        await switchCanvasKind('orig');
        if (!state.session || state.canvasKind !== 'orig' || mutationBlocked()) return;
      }
      state.editMode = 'correct';
      renderer.setEditMode('correct');
      let focusWell = state.selectedWell;
      if (!focusWell || !recordsOf(state.session)[focusWell]) {
        focusWell = state.issueWells[0] || WELLS.find((well) => recordsOf(state.session)[well]) || null;
        if (focusWell) selectWell(focusWell, 'issue');
      }
      if (focusWell) renderer.centerOnWell(focusWell, { zoom: Math.max(renderer.zoom || 1, 1.9), animate: true, duration: 280 });
      syncControls();
    } else {
      state.editMode = 'browse';
      renderer.setEditMode('browse');
      syncControls();
    }
  }

  function nextIssueAfter(well) {
    const start = WELLS.indexOf(well);
    const candidates = state.issueWells.filter((item) => item !== well);
    return candidates.find((item) => WELLS.indexOf(item) > start) || candidates[0] || null;
  }

  function jumpToIssue(well) {
    if (!well || !state.session) return;
    selectWell(well, 'issue');
    if (renderer) renderer.centerOnWell(well, { zoom: 2.4, animate: true, duration: 300 });
  }

  async function handleToggleVerify(well = state.selectedWell) {
    const record = well ? recordsOf(state.session)[well] : null;
    if (!record || mutationBlocked()) return false;
    const next = !record.verified;
    return performRecompute({ verified_updates: { [well]: next } }, {
      successMessage: next ? `${well} 已标记为人工核验 · 置信度 1.00` : `${well} 已取消人工核验`,
      errorTitle: next ? `${well} 人工核验失败` : `${well} 取消核验失败`,
    });
  }

  async function handleVerifyNext() {
    const well = state.selectedWell;
    const record = well ? recordsOf(state.session)[well] : null;
    if (!record || mutationBlocked()) return;
    if (record.verified) {
      const next = nextIssueAfter(well);
      if (next) jumpToIssue(next);
      return;
    }
    let nextWell = null;
    const ok = await performRecompute({ verified_updates: { [well]: true } }, {
      errorTitle: `${well} 人工核验失败`,
      after: () => {
        nextWell = nextIssueAfter(well);
        if (nextWell) jumpToIssue(nextWell);
      },
    });
    if (!ok) return;
    Feedback.toast(nextWell ? `${well} 已核验并保存，已定位下一问题孔 ${nextWell}` : `${well} 已核验 · 所有问题孔均已完成人工核验`, {
      type: 'success',
      duration: 4200,
    });
  }

  async function handleResetWell(well = state.selectedWell) {
    const record = well ? recordsOf(state.session)[well] : null;
    if (!record || mutationBlocked()) return false;
    return performRecompute({ reset_wells: [well] }, {
      clearedGeometry: [well],
      successMessage: `${well} 采样圆心已复位至原始定位坐标`,
      errorTitle: `${well} 圆心复位失败`,
    });
  }

  async function handleApplyEdit(event) {
    if (event && typeof event.preventDefault === 'function') event.preventDefault();
    const session = state.session;
    const well = state.editorWell;
    if (!session || !well || well !== state.selectedWell || mutationBlocked() || !detail || !detail.elements.form) return;
    if (detail.elements.form.dataset.well !== well) return;
    const updates = detail.readEditor();
    state.busy.editing = true;
    Feedback.dismissError();
    syncControls();
    try {
      const patch = await API.editWell(session.session_id, well, updates);
      if (state.session !== session) return;
      applySessionPatch(patch);
      state.revisions.meta.add(well);
      state.revisions.exported = false;
      renderer.invalidateLabel();
      refreshAfterRevision();
      if (state.editorWell === well) detail.populateEditor(well, recordsOf(session)[well]);
      Feedback.toast(`${well} 标签与元数据已更新 · 三标尺色差已重算`, { type: 'success', duration: 3400 });
    } catch (error) {
      Feedback.showError(error, `${well} 标签与元数据修改失败`);
    } finally {
      state.busy.editing = false;
      syncControls();
    }
  }

  function selectWell(well, source = 'api') {
    if (!state.session) return;
    const records = recordsOf(state.session);
    if (!well || !records[well]) return;
    if (state.busy.editing && state.editorWell && state.editorWell !== well) return;
    if (state.editorWell && state.editorWell !== well) closeEditor();
    state.selectedWell = well;
    matrix.selectWell(well);
    table.setSelected(well, { reveal: ['canvas', 'matrix', 'issue', 'api'].includes(source) });
    detail.render(state.session, well);
    updateDetailActions();
    if (renderer) renderer.requestDraw();
  }

  function focusIssue(direction) {
    if (!state.session || mutationBlocked() || state.issueWells.length === 0) return;
    const total = state.issueWells.length;
    const current = state.issueWells.indexOf(state.selectedWell);
    const index = current < 0 ? (direction > 0 ? 0 : total - 1) : (current + direction + total) % total;
    const well = state.issueWells[index];
    jumpToIssue(well);
  }

  function switchView(name) {
    if (!['single', 'batch', 'history', 'templates'].includes(name)) return;
    state.view = name;
    for (const view of document.querySelectorAll('.view[data-view]')) {
      const active = view.dataset.view === name;
      view.hidden = !active;
      view.classList.toggle('is-active', active);
    }
    for (const item of document.querySelectorAll('.rail-item[data-view]')) {
      const active = item.dataset.view === name;
      item.classList.toggle('is-active', active);
      if (active) item.setAttribute('aria-current', 'page');
      else item.removeAttribute('aria-current');
    }
    if (matrix) matrix.hideTooltip();
    if (name === 'single' && renderer) {
      window.requestAnimationFrame(() => {
        renderer.resize();
        if (state.session) renderer.onViewChange(renderer.zoom);
      });
    } else if (name === 'history' && typeof HistoryModule !== 'undefined') {
      void HistoryModule.refresh();
    } else if (name === 'templates' && typeof TemplatesModule !== 'undefined') {
      TemplatesModule.render();
    } else if (name === 'batch' && typeof BatchModule !== 'undefined') {
      BatchModule.render();
    }
  }

  function bindViewportControls() {
    renderer.onSelect = (well, source) => selectWell(well, source);
    renderer.onCenterCommit = (well, x, y) => handleCenterCommit(well, x, y);
    renderer.onViewChange = (zoom) => {
      const text = `${Math.round(zoom * 100)}%`;
      if (ui.zoomReadout) ui.zoomReadout.textContent = text;
      if (ui.statusZoom) ui.statusZoom.textContent = state.session ? `缩放 ${text}` : '缩放 —';
    };
    if (ui.btnFit) ui.btnFit.addEventListener('click', () => { if (state.session) renderer.fitView(true); });
    if (ui.btnZoom100) ui.btnZoom100.addEventListener('click', () => { if (state.session) renderer.zoomTo(1, true); });
    if (ui.btnZoomIn) ui.btnZoomIn.addEventListener('click', () => { if (state.session) renderer.zoomBy(1.25); });
    if (ui.btnZoomOut) ui.btnZoomOut.addEventListener('click', () => { if (state.session) renderer.zoomBy(0.8); });
    for (const button of ui.layerButtons) {
      button.addEventListener('click', () => {
        const layer = button.dataset.layer;
        if (!Object.prototype.hasOwnProperty.call(state.layers, layer)) return;
        state.layers[layer] = !state.layers[layer];
        button.classList.toggle('is-on', state.layers[layer]);
        button.setAttribute('aria-pressed', String(state.layers[layer]));
        renderer.requestDraw();
      });
    }
  }

  function bindControls() {
    ui.plateSelect.addEventListener('change', () => { state.plateId = ui.plateSelect.value || 'auto'; });
    ui.btnImport.addEventListener('click', () => { void handleImport(); });
    if (ui.btnEmptyImport) ui.btnEmptyImport.addEventListener('click', () => { void handleImport(); });
    ui.btnReanalyze.addEventListener('click', () => { void handleReanalyze(); });
    ui.btnExport.addEventListener('click', () => { void handleExport(); });
    if (ui.btnBrowseMode) ui.btnBrowseMode.addEventListener('click', () => { void setCorrectMode(false); });
    if (ui.btnCorrectModeToggle) ui.btnCorrectModeToggle.addEventListener('click', () => { void setCorrectMode(true); });
    if (ui.btnCorrectMode) ui.btnCorrectMode.addEventListener('click', () => { void setCorrectMode(true); });
    if (ui.btnToggleVerify) ui.btnToggleVerify.addEventListener('click', () => { void handleToggleVerify(); });
    if (ui.btnResetWell) ui.btnResetWell.addEventListener('click', () => { void handleResetWell(); });
    if (ui.btnVerifyNext) ui.btnVerifyNext.addEventListener('click', () => { void handleVerifyNext(); });
    if (ui.btnEditWell) ui.btnEditWell.addEventListener('click', () => {
      if (state.editorWell === state.selectedWell) closeEditor({ restoreFocus: true });
      else openEditor();
    });
    if (detail && detail.elements.form) detail.elements.form.addEventListener('submit', (event) => { void handleApplyEdit(event); });
    if (detail && detail.elements.cancel) detail.elements.cancel.addEventListener('click', () => closeEditor({ restoreFocus: true }));
    if (ui.templateStatus) ui.templateStatus.addEventListener('click', () => switchView('templates'));
    for (const button of ui.sourceButtons) button.addEventListener('click', () => { void switchCanvasKind(button.dataset.kind); });
    if (ui.btnPrevIssue) ui.btnPrevIssue.addEventListener('click', () => focusIssue(-1));
    if (ui.btnNextIssue) ui.btnNextIssue.addEventListener('click', () => focusIssue(1));
    for (const button of document.querySelectorAll('.rail-item[data-view]')) {
      button.addEventListener('click', () => switchView(button.dataset.view));
    }
    for (const tab of ui.modeTabs) {
      tab.addEventListener('click', () => {
        const mode = tab.dataset.mode;
        if (!['raw', 'de00', 'drgb', 'quality'].includes(mode) || mode === state.matrixMode) return;
        state.matrixMode = mode;
        for (const other of ui.modeTabs) {
          const active = other === tab;
          other.classList.toggle('is-active', active);
          other.setAttribute('aria-selected', String(active));
        }
        matrix.render(state.session);
        matrix.selectWell(state.selectedWell);
      });
    }
    table.bindFilters({
      metal: ui.filterMetal,
      ph: ui.filterPh,
      type: ui.filterType,
      problem: ui.filterProblem,
      query: ui.filterQuery,
    }, (key, value) => {
      state.filters[key] = value;
      table.render(state.session);
      table.setSelected(state.selectedWell);
    });
  }

  function bindPaneSplitter() {
    const splitter = ui.splitter;
    if (!splitter) return;
    let dragging = false;
    const setRatio = (ratio, persist = false) => {
      const clamped = clamp(ratio, 40, 64);
      ui.workbench.style.setProperty('--left-width', `${clamped.toFixed(2)}%`);
      splitter.setAttribute('aria-valuenow', String(Math.round(clamped)));
      if (persist) {
        try { window.localStorage.setItem('broadtable.pane-left', String(clamped)); } catch (_storageUnavailable) { /* private mode */ }
      }
    };
    try {
      const stored = Number(window.localStorage.getItem('broadtable.pane-left'));
      if (Number.isFinite(stored) && stored >= 40 && stored <= 64) setRatio(stored);
    } catch (_storageUnavailable) { /* private mode */ }
    splitter.addEventListener('pointerdown', (event) => {
      if (event.button !== 0) return;
      dragging = true;
      splitter.classList.add('is-dragging');
      document.body.classList.add('is-resizing');
      try { splitter.setPointerCapture(event.pointerId); } catch (_captureUnavailable) { /* synthetic pointer */ }
      event.preventDefault();
    });
    splitter.addEventListener('pointermove', (event) => {
      if (!dragging) return;
      const rect = ui.workbench.getBoundingClientRect();
      const available = Math.max(1, rect.width - 8);
      const ratio = ((event.clientX - rect.left) / available) * 100;
      setRatio(ratio);
    });
    const stop = (event) => {
      if (!dragging) return;
      dragging = false;
      splitter.classList.remove('is-dragging');
      document.body.classList.remove('is-resizing');
      try { if (splitter.hasPointerCapture(event.pointerId)) splitter.releasePointerCapture(event.pointerId); } catch (_captureUnavailable) { /* ignored */ }
      const current = Number(splitter.getAttribute('aria-valuenow'));
      if (Number.isFinite(current)) setRatio(current, true);
    };
    splitter.addEventListener('pointerup', stop);
    splitter.addEventListener('pointercancel', stop);
    splitter.addEventListener('keydown', (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const current = Number(splitter.getAttribute('aria-valuenow')) || 52;
      const next = event.key === 'Home' ? 40 : event.key === 'End' ? 64 : current + (event.key === 'ArrowLeft' ? -1.5 : 1.5);
      setRatio(next, true);
    });
    splitter.addEventListener('dblclick', () => setRatio(52, true));
  }

  function bindDragAndDrop() {
    const hasFiles = (event) => Boolean(event.dataTransfer && Array.from(event.dataTransfer.types || []).includes('Files'));
    const hide = () => {
      dragDepth = 0;
      if (ui.dropHighlight) ui.dropHighlight.classList.remove('is-visible');
    };
    window.addEventListener('dragenter', (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      if (mutationBlocked()) return;
      dragDepth += 1;
      if (ui.dropHighlight) ui.dropHighlight.classList.add('is-visible');
    });
    window.addEventListener('dragover', (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = mutationBlocked() ? 'none' : 'copy';
    });
    window.addEventListener('dragleave', (event) => {
      if (!hasFiles(event)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0 && ui.dropHighlight) ui.dropHighlight.classList.remove('is-visible');
    });
    window.addEventListener('drop', (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      hide();
      if (mutationBlocked()) return;
      const file = Array.from(event.dataTransfer.files || []).find((item) => IMAGE_NAME_PATTERN.test(item.name || '') || ['image/jpeg', 'image/jpg', 'image/png'].includes(String(item.type || '').toLowerCase()));
      if (!file) {
        Feedback.showError(new Error('拖入的内容中没有 JPG / JPEG / PNG 图像，请导入孔板相机原图。'), '未发现可导入图像');
        return;
      }
      void analyzeDroppedFile(file);
    });
    window.addEventListener('blur', () => { if (dragDepth > 0) hide(); });
  }

  function bindKeyboard() {
    window.addEventListener('keydown', (event) => {
      const modifier = event.ctrlKey || event.metaKey;
      if (modifier && !event.altKey) {
        const key = String(event.key || '').toLowerCase();
        if (key === 'o') {
          event.preventDefault();
          if (!event.repeat) void handleImport();
        } else if (key === 's') {
          event.preventDefault();
          if (!event.repeat) void handleExport();
        }
        return;
      }
      if (modifier || event.altKey) return;
      const target = event.target;
      if (event.key === 'Escape' && state.editorWell && !state.busy.editing) {
        event.preventDefault();
        closeEditor({ restoreFocus: true });
        return;
      }
      const typing = target instanceof HTMLElement && (target.matches('input, textarea, select') || target.isContentEditable);
      if (typing) return;
      const key = String(event.key || '');
      const lower = key.toLowerCase();
      if (lower === 'e') {
        if (!state.session || event.repeat || state.canvasKind !== 'orig') return;
        event.preventDefault();
        void setCorrectMode(state.editMode !== 'correct');
        return;
      }
      if (state.editMode === 'correct' && state.canvasKind === 'orig' && state.view === 'single'
          && ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'].includes(key)) {
        const well = state.selectedWell;
        if (!state.session || !well || !recordsOf(state.session)[well]
            || state.busy.analysis || state.busy.exporting || state.busy.picking || state.busy.editing) return;
        event.preventDefault();
        const step = event.shiftKey ? 5 : 1;
        const dx = key === 'ArrowLeft' ? -step : key === 'ArrowRight' ? step : 0;
        const dy = key === 'ArrowUp' ? -step : key === 'ArrowDown' ? step : 0;
        scheduleArrowAdjustment(well, dx, dy);
        return;
      }
      if (key === 'Enter' && !event.repeat && state.session) {
        const interactive = target instanceof Element && target.closest('button, a, input, select, textarea, [contenteditable="true"]');
        if (!interactive && state.selectedWell && !mutationBlocked() && state.canvasKind === 'orig') {
          event.preventDefault();
          void handleToggleVerify();
          return;
        }
      }
      if (event.key === '0') {
        if (state.session && !state.busy.analysis) {
          event.preventDefault();
          renderer.fitView(true);
        }
      } else if (event.key === '[' || event.key === ']') {
        if (!state.session || state.busy.analysis) return;
        if (state.issueWells.length === 0) return;
        event.preventDefault();
        if (!event.repeat) focusIssue(event.key === ']' ? 1 : -1);
      }
    });
  }

  async function initializeMeta() {
    state.busy.meta = true;
    setConnection('pending', '正在连接本地引擎…');
    syncControls();
    try {
      const meta = await API.meta();
      if (!meta || typeof meta !== 'object' || !meta.plate_meta) throw new Error('后端元数据格式不完整。');
      state.meta = meta;
      populatePlateSelect(meta);
      updateTemplateUi(meta);
      if (typeof HistoryModule !== 'undefined') HistoryModule.populatePlates(meta);
      if (typeof TemplatesModule !== 'undefined') TemplatesModule.render();
      if (typeof BatchModule !== 'undefined') BatchModule.render();
      setConnection('online', '本地引擎在线');
      ui.statusEngine.textContent = `BroadTable 引擎 v${meta.version || '—'}`;
    } catch (error) {
      state.meta = null;
      setConnection('offline', '本地引擎连接失败');
      if (ui.templateLabel) ui.templateLabel.textContent = '模板状态未知';
      Feedback.showError(error, '无法读取引擎元数据');
    } finally {
      state.busy.meta = false;
      syncControls();
    }
  }

  function init() {
    Object.assign(ui, {
      workbench: byId('workbench'),
      splitter: byId('pane-splitter'),
      plateSelect: byId('plate-select'),
      btnImport: byId('btn-import'),
      btnEmptyImport: byId('btn-empty-import'),
      btnReanalyze: byId('btn-reanalyze'),
      btnExport: byId('btn-export'),
      exportRevisionBadge: byId('export-revision-badge'),
      btnBrowseMode: byId('btn-browse-mode'),
      btnCorrectModeToggle: byId('btn-correct-mode-toggle'),
      btnCorrectMode: byId('btn-correct-mode'),
      btnToggleVerify: byId('btn-toggle-verify'),
      btnToggleVerifyText: byId('btn-toggle-verify-text'),
      btnResetWell: byId('btn-reset-well'),
      btnVerifyNext: byId('btn-verify-next'),
      btnVerifyNextText: byId('btn-verify-next-text'),
      btnEditWell: byId('btn-edit-well'),
      detailRevisionState: byId('detail-revision-state'),
      templateStatus: byId('template-status'),
      templateLabel: byId('template-label'),
      templateDot: byId('template-dot'),
      statusDot: byId('status-dot'),
      statusConnection: byId('status-connection'),
      statusEngine: byId('status-engine'),
      statusSession: byId('status-session'),
      statusZoom: byId('status-zoom'),
      zoomReadout: byId('zoom-readout'),
      routeBadge: byId('route-badge'),
      warningBand: byId('warning-band'),
      warningText: byId('warning-text'),
      statDetected: byId('stat-detected'),
      statInferred: byId('stat-inferred'),
      statAlerts: byId('stat-alerts'),
      statVerified: byId('stat-verified'),
      statIssueRemaining: byId('stat-issue-remaining'),
      btnPrevIssue: byId('btn-prev-issue'),
      btnNextIssue: byId('btn-next-issue'),
      btnFit: byId('btn-fit'),
      btnZoom100: byId('btn-zoom100'),
      btnZoomOut: byId('btn-zoom-out'),
      btnZoomIn: byId('btn-zoom-in'),
      dropHighlight: byId('drop-highlight'),
      sourceButtons: Array.from(document.querySelectorAll('#source-switch .seg-btn')),
      layerButtons: Array.from(document.querySelectorAll('.layer-toggle')),
      modeTabs: Array.from(document.querySelectorAll('#matrix-modes .mode-tab')),
      filterMetal: byId('filter-metal'),
      filterPh: byId('filter-ph'),
      filterType: byId('filter-type'),
      filterProblem: byId('filter-problem'),
      filterQuery: byId('filter-query'),
      tableScroll: byId('table-scroll'),
    });
    Feedback.init();
    renderer = new CanvasRenderer(byId('inspection-canvas'));
    matrix = new MatrixView({
      matrixEl: byId('plate-matrix'),
      tooltipEl: byId('well-tooltip'),
      captionEl: byId('matrix-caption'),
      legendEl: byId('matrix-legend'),
      resolutionEl: byId('matrix-resolution'),
      onSelect: (well, source) => selectWell(well, source),
    });
    table = new TableView({
      tableEl: byId('wells-table'),
      tbodyEl: byId('wells-tbody'),
      wrapEl: byId('table-scroll'),
      emptyEl: byId('table-empty'),
      emptyTextEl: byId('table-empty-text'),
      countEl: byId('table-count'),
      onSelect: (well, source) => selectWell(well, source),
    });
    detail = new DetailCard();
    bindViewportControls();
    bindControls();
    bindPaneSplitter();
    bindDragAndDrop();
    bindKeyboard();
    matrix.render(null);
    table.render(null);
    detail.render(null, null);
    updateSessionChrome(null);
    syncControls();
    window.BroadTableUI = Object.freeze({
      state,
      API,
      selectWell,
      switchView,
      updateSessionChrome,
      updateTemplateUi,
      commitAnalysis,
      executeAnalysis,
      refreshData: renderDataViews,
      get renderer() { return renderer; },
      get matrix() { return matrix; },
      get table() { return table; },
      get detail() { return detail; },
    });
    BatchModule.init();
    HistoryModule.init();
    TemplatesModule.init();
    window.setInterval(() => { window.fetch('/api/health', { cache: 'no-store' }).catch(() => {}); }, 15000);
    void initializeMeta();
  }

  /* ── 09B. T4 Modules: Batch Queue / SQLite History / Templates & Self-Test ─ */

  function plateIdsForSelect() {
    const meta = state.meta;
    const ids = (meta && Array.isArray(meta.builtin_plate_ids) && meta.builtin_plate_ids.length)
      ? meta.builtin_plate_ids
      : ['P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'P7', 'P8', 'M1', 'B2', 'B34'];
    return [...ids, 'P0'];
  }

  function formatSizeMb(bytes) {
    if (!Number.isFinite(Number(bytes)) || Number(bytes) <= 0) return '—';
    return `${(Number(bytes) / 1048576).toFixed(2)} MB`;
  }

  function formatRunTime(iso) {
    if (!iso) return '—';
    return String(iso).replace('T', ' ').replace(/\+.*$/, '').slice(0, 19);
  }

  async function openHistoryRunInWorkbench(runId) {
    try {
      const res = await API.historyLoadToSession(runId);
      if (res.editable && res.session) {
        switchView('single');
        await commitAnalysis(res.session);
        Feedback.toast('已从历史记录恢复可纠偏工作台会话', { tone: 'success' });
        return;
      }
      if (res.snapshot) {
        const snap = Object.assign({ session_id: `readonly-${runId}`, readonly: true }, res.snapshot);
        switchView('single');
        clearPendingArrowAdjustments();
        closeEditor();
        state.revisions.geometry.clear();
        state.revisions.meta.clear();
        state.revisions.exported = false;
        state.editMode = 'browse';
        state.session = snap;
        state.selectedWell = null;
        state.canvasKind = 'orig';
        if (renderer) renderer.releaseImages();
        resetFilters();
        matrix.render(snap);
        table.populateFilters();
        table.render(snap);
        detail.render(snap, null);
        updateSessionChrome(snap);
        updateIssueNavigation();
        syncControls();
        Feedback.toast(res.reason || '原图已不在本地，已载入只读历史快照', { tone: 'warning' });
      }
    } catch (error) {
      Feedback.showError(error, '载入历史记录失败');
    }
  }

  async function openImageInWorkbench(imgPath, plateId) {
    if (!imgPath) return;
    switchView('single');
    await executeAnalysis(async () => ({
      img_path: imgPath,
      plate_id: plateId && plateId !== 'AUTO' ? plateId : null,
      template_xlsx: (state.meta && state.meta.current_template_path) || null,
    }));
  }

  const BatchModule = {
    queue: [],
    outDir: '',
    jobId: null,
    jobStatus: null,
    pollTimer: null,
    busy: false,

    init() {
      const btnScan = byId('btn-batch-scan-dir');
      const btnAdd = byId('btn-batch-add-files');
      const btnClear = byId('btn-batch-clear');
      const btnOut = byId('btn-batch-pick-out');
      const btnStart = byId('btn-batch-start');
      const btnCancel = byId('btn-batch-cancel');
      const btnOpenDir = byId('btn-batch-open-dir');
      const btnOpenXlsx = byId('btn-batch-open-xlsx');
      const btnOpenCsv = byId('btn-batch-open-csv');

      if (btnScan) btnScan.addEventListener('click', () => void this.scanDir());
      if (btnAdd) btnAdd.addEventListener('click', () => void this.addFiles());
      if (btnClear) btnClear.addEventListener('click', () => this.clearQueue());
      if (btnOut) btnOut.addEventListener('click', () => void this.pickOutDir());
      if (btnStart) btnStart.addEventListener('click', () => void this.start());
      if (btnCancel) btnCancel.addEventListener('click', () => void this.cancel());
      if (btnOpenDir) btnOpenDir.addEventListener('click', () => this.openArtifact('dir'));
      if (btnOpenXlsx) btnOpenXlsx.addEventListener('click', () => this.openArtifact('master_xlsx'));
      if (btnOpenCsv) btnOpenCsv.addEventListener('click', () => this.openArtifact('csv_path'));
      this.render();
    },

    isRunning() {
      return Boolean(this.jobStatus && this.jobStatus.state === 'running');
    },

    async scanDir() {
      if (this.isRunning() || this.busy) return;
      this.busy = true;
      try {
        const picked = await API.pickDir('选择包含多张 96 孔板原图的文件夹');
        if (!picked || picked.cancelled || !picked.path) return;
        const scanned = await API.batchScanDir(picked.path);
        const items = Array.isArray(scanned.items) ? scanned.items : [];
        if (items.length === 0) {
          Feedback.toast('该文件夹未找到 JPG / PNG 图像', { tone: 'warning' });
          return;
        }
        this.jobId = null;
        this.jobStatus = null;
        this.queue = items.map((it) => ({
          img_path: it.img_path,
          filename: it.filename || it.img_path.split(/[\\/]/).pop(),
          plate_id: it.plate_id || 'P0',
          size_bytes: it.size_bytes || 0,
          status: 'pending',
          route: '',
          detected_wells: 0,
          inferred_wells: 0,
          warnings: [],
          error: null,
          outputs: {},
          run_id: null,
        }));
        Feedback.toast(`已扫描加入 ${items.length} 张孔板原图`, { tone: 'success' });
      } catch (error) {
        Feedback.showError(error, '扫描原图文件夹失败');
      } finally {
        this.busy = false;
        this.render();
      }
    },

    async addFiles() {
      if (this.isRunning() || this.busy) return;
      this.busy = true;
      try {
        const picked = await API.pickFile('images', '选择多张孔板原图');
        if (!picked || picked.cancelled) return;
        const paths = Array.isArray(picked.paths) ? picked.paths : (picked.path ? [picked.path] : []);
        if (paths.length === 0) return;
        const existing = new Set(this.queue.map((q) => q.img_path.toLowerCase()));
        let added = 0;
        for (const p of paths) {
          if (existing.has(String(p).toLowerCase())) continue;
          const fname = String(p).split(/[\\/]/).pop() || p;
          const upper = fname.toUpperCase();
          let pid = 'P0';
          for (const k of ['B34', 'M1', 'B2', 'P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'P7', 'P8']) {
            if (upper.includes(k)) { pid = k; break; }
          }
          if (pid === 'P0') {
            const m = fname.match(/板\s*([1-8])/);
            if (m) pid = `P${m[1]}`;
          }
          this.queue.push({
            img_path: p,
            filename: fname,
            plate_id: pid,
            size_bytes: 0,
            status: 'pending',
            route: '',
            detected_wells: 0,
            inferred_wells: 0,
            warnings: [],
            error: null,
            outputs: {},
            run_id: null,
          });
          existing.add(String(p).toLowerCase());
          added += 1;
        }
        if (added > 0) {
          this.jobId = null;
          this.jobStatus = null;
          Feedback.toast(`已新增 ${added} 张原图至批量队列`, { tone: 'success' });
        }
      } catch (error) {
        Feedback.showError(error, '添加批量图片失败');
      } finally {
        this.busy = false;
        this.render();
      }
    },

    clearQueue() {
      if (this.isRunning()) return;
      this.stopPolling();
      this.queue = [];
      this.jobId = null;
      this.jobStatus = null;
      this.render();
    },

    async pickOutDir() {
      if (this.isRunning() || this.busy) return;
      this.busy = true;
      try {
        const picked = await API.pickDir('选择批量处理输出目录');
        if (picked && !picked.cancelled && picked.path) {
          this.outDir = picked.path;
        }
      } catch (error) {
        Feedback.showError(error, '选择批量输出目录失败');
      } finally {
        this.busy = false;
        this.render();
      }
    },

    async start() {
      if (this.isRunning() || this.queue.length === 0) return;
      if (!this.outDir) {
        await this.pickOutDir();
        if (!this.outDir) return;
      }
      const saveVis = Boolean(byId('batch-save-vis') && byId('batch-save-vis').checked);
      const items = this.queue.map((q) => ({ img_path: q.img_path, plate_id: q.plate_id }));
      try {
        Feedback.dismissError();
        const status = await API.batchStart(
          items,
          this.outDir,
          (state.meta && state.meta.current_template_path) || null,
          saveVis,
        );
        this.jobId = status.job_id;
        this.applyJobStatus(status);
        this.startPolling();
      } catch (error) {
        Feedback.showError(error, '启动批处理失败');
      }
    },

    async cancel() {
      if (!this.jobId || !this.isRunning()) return;
      try {
        await API.batchCancel(this.jobId);
        Feedback.toast('已发送中止指令，等待当前板结束…', { tone: 'warning' });
      } catch (error) {
        Feedback.showError(error, '中止批处理失败');
      }
    },

    async retryItem(index) {
      if (!this.jobId || this.isRunning()) return;
      try {
        const status = await API.batchRetry(this.jobId, index);
        this.applyJobStatus(status);
        this.startPolling();
      } catch (error) {
        Feedback.showError(error, '重试单板失败');
      }
    },

    startPolling() {
      this.stopPolling();
      this.pollTimer = window.setInterval(() => void this.pollOnce(), 650);
    },

    stopPolling() {
      if (this.pollTimer !== null) {
        window.clearInterval(this.pollTimer);
        this.pollTimer = null;
      }
    },

    async pollOnce() {
      if (!this.jobId) { this.stopPolling(); return; }
      try {
        const status = await API.batchStatus(this.jobId);
        this.applyJobStatus(status);
        if (status.state !== 'running') {
          this.stopPolling();
          const c = status.counts || {};
          const tone = (c.error || 0) > 0 ? 'warning' : 'success';
          Feedback.toast(
            `批处理结束：共 ${status.total} 板（正常 ${c.ok || 0} · 含告警 ${c.warn || 0} · 失败 ${c.error || 0}）`,
            {
              tone,
              actionLabel: '打开输出目录',
              onAction: () => this.openArtifact('dir'),
            },
          );
        }
      } catch (error) {
        this.stopPolling();
        Feedback.showError(error, '轮询批处理进度失败');
      }
    },

    applyJobStatus(status) {
      this.jobStatus = status;
      if (Array.isArray(status.items)) {
        this.queue = status.items.map((it, idx) => {
          const prev = this.queue[idx] || {};
          return Object.assign({}, prev, it, {
            filename: it.filename || prev.filename || String(it.img_path || '').split(/[\\/]/).pop(),
          });
        });
      }
      this.render();
    },

    async openArtifact(kind) {
      const outputs = (this.jobStatus && this.jobStatus.outputs) || {};
      const target = kind === 'dir' ? (outputs.out_dir || this.outDir) : outputs[kind];
      if (!target) return;
      try {
        await API.openPath(target);
      } catch (error) {
        Feedback.showError(error, '打开批量产物失败');
      }
    },

    render() {
      const outEl = byId('batch-out-dir');
      if (outEl) {
        outEl.textContent = this.outDir || '未指定输出目录';
        outEl.title = this.outDir || '尚未选择批量输出目录';
      }
      const running = this.isRunning();
      const btnStart = byId('btn-batch-start');
      const btnCancel = byId('btn-batch-cancel');
      const btnClear = byId('btn-batch-clear');
      if (btnStart) btnStart.disabled = running || this.queue.length === 0;
      if (btnCancel) btnCancel.hidden = !running;
      if (btnClear) btnClear.disabled = running || this.queue.length === 0;

      const st = this.jobStatus;
      const total = st ? st.total : this.queue.length;
      const counts = (st && st.counts) || { pending: total, running: 0, ok: 0, warn: 0, error: 0 };
      const labelEl = byId('batch-state-label');
      const countsEl = byId('batch-progress-counts');
      const elapsedEl = byId('batch-elapsed');
      if (labelEl) {
        if (!st) labelEl.textContent = total ? `就绪：已排入 ${total} 块孔板` : '待添加原图';
        else if (st.state === 'running') labelEl.textContent = `正在批处理 (${st.completed}/${st.total})…`;
        else if (st.state === 'cancelled') labelEl.textContent = '已中止剩余任务';
        else if ((counts.error || 0) > 0) labelEl.textContent = '批处理完成（存在部分失败项）';
        else labelEl.textContent = '批处理全部完成';
      }
      if (countsEl) {
        countsEl.textContent = `共 ${total} 板 · 成功 ${counts.ok || 0} · 告警 ${counts.warn || 0} · 失败 ${counts.error || 0}`;
      }
      if (elapsedEl) {
        elapsedEl.textContent = st && Number.isFinite(Number(st.elapsed_sec)) ? `耗时 ${Number(st.elapsed_sec).toFixed(1)}s` : '耗时 —';
      }
      const pct = (n) => (total > 0 ? `${Math.min(100, (n / total) * 100).toFixed(1)}%` : '0%');
      const bOk = byId('batch-bar-ok');
      const bWarn = byId('batch-bar-warn');
      const bErr = byId('batch-bar-err');
      if (bOk) bOk.style.width = pct(counts.ok || 0);
      if (bWarn) bWarn.style.width = pct(counts.warn || 0);
      if (bErr) bErr.style.width = pct(counts.error || 0);

      const artBar = byId('batch-artifacts-bar');
      const outputs = (st && st.outputs) || {};
      if (artBar) {
        const hasArt = Boolean(st && st.state !== 'running' && (outputs.master_xlsx || outputs.csv_path));
        artBar.hidden = !hasArt;
        const btnX = byId('btn-batch-open-xlsx');
        const btnC = byId('btn-batch-open-csv');
        if (btnX) btnX.disabled = !outputs.master_xlsx;
        if (btnC) btnC.disabled = !outputs.csv_path;
      }

      const tbody = byId('batch-tbody');
      const emptyEl = byId('batch-empty');
      if (!tbody) return;
      tbody.innerHTML = '';
      if (emptyEl) emptyEl.hidden = this.queue.length > 0;
      const plateChoices = plateIdsForSelect();

      this.queue.forEach((item, index) => {
        const tr = document.createElement('tr');
        if (item.status === 'error') tr.className = 'is-error-row';

        const tdSt = document.createElement('td');
        const badge = make('span', 'badge-chip');
        const stMap = {
          pending: ['待处理', ''],
          running: ['处理中', 'is-running'],
          ok: ['正常', 'is-ok'],
          warn: ['含告警', 'is-warn'],
          error: ['失败', 'is-err'],
        };
        const [stText, stCls] = stMap[item.status] || [item.status || '待处理', ''];
        badge.textContent = stText;
        if (stCls) badge.classList.add(stCls);
        tdSt.appendChild(badge);
        tr.appendChild(tdSt);

        const tdName = make('td', '', item.filename || '—');
        tdName.title = item.img_path || '';
        tr.appendChild(tdName);

        const tdPid = document.createElement('td');
        const sel = document.createElement('select');
        sel.className = 'batch-plate-select mono';
        sel.disabled = running || Boolean(this.jobId);
        for (const pid of plateChoices) {
          const opt = document.createElement('option');
          opt.value = pid;
          const metaInfo = state.meta && state.meta.plate_meta && state.meta.plate_meta[pid];
          opt.textContent = metaInfo ? `${pid} · ${metaInfo.reagent || metaInfo[0] || ''}` : pid;
          if (pid === item.plate_id) opt.selected = true;
          sel.appendChild(opt);
        }
        sel.addEventListener('change', () => { this.queue[index].plate_id = sel.value; });
        tdPid.appendChild(sel);
        tr.appendChild(tdPid);

        const tdSize = make('td', 'mono', formatSizeMb(item.size_bytes));
        tr.appendChild(tdSize);

        tr.appendChild(make('td', 'mono', item.route || '—'));

        const detText = (item.status === 'ok' || item.status === 'warn')
          ? `${item.detected_wells ?? 0} / ${item.inferred_wells ?? 0}`
          : '—';
        tr.appendChild(make('td', 'mono', detText));

        const tdInfo = document.createElement('td');
        if (item.status === 'error') {
          tdInfo.textContent = item.error || '处理失败';
          tdInfo.style.color = 'var(--danger-deep)';
        } else if (Array.isArray(item.warnings) && item.warnings.length > 0) {
          tdInfo.textContent = item.warnings.map((w) => describeWarning(w).title).join('；');
          tdInfo.style.color = 'var(--inferred-deep)';
        } else if (item.status === 'ok') {
          tdInfo.textContent = '质控正常';
          tdInfo.style.color = 'var(--direct-deep)';
        } else {
          tdInfo.textContent = '—';
        }
        tr.appendChild(tdInfo);

        const tdAct = document.createElement('td');
        const actWrap = make('div', 'row-actions');
        if (item.status === 'ok' || item.status === 'warn') {
          const btnView = make('button', 'btn btn-small btn-secondary', item.status === 'warn' ? '复核' : '查看');
          btnView.type = 'button';
          btnView.addEventListener('click', () => {
            if (item.run_id) void openHistoryRunInWorkbench(item.run_id);
            else void openImageInWorkbench(item.img_path, item.plate_id);
          });
          actWrap.appendChild(btnView);
        } else if (item.status === 'error' && this.jobId) {
          const btnRetry = make('button', 'btn btn-small btn-secondary', '重试');
          btnRetry.type = 'button';
          btnRetry.disabled = running;
          btnRetry.addEventListener('click', () => void this.retryItem(index));
          actWrap.appendChild(btnRetry);
        } else if (!this.jobId) {
          const btnRm = make('button', 'btn btn-small btn-quiet', '移除');
          btnRm.type = 'button';
          btnRm.addEventListener('click', () => {
            this.queue.splice(index, 1);
            this.render();
          });
          actWrap.appendChild(btnRm);
        }
        tdAct.appendChild(actWrap);
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
    },
  };

  const HistoryModule = {
    runs: [],
    selectedId: null,
    selectedRun: null,
    searchTimer: null,

    init() {
      const search = byId('history-search');
      const plateSel = byId('history-plate-filter');
      const onlyWarn = byId('history-only-warn');
      const btnRefresh = byId('btn-history-refresh');
      const btnLoad = byId('btn-history-load');
      const btnOpen = byId('btn-history-open-dir');
      const btnDel = byId('btn-history-delete');

      if (search) {
        search.addEventListener('input', () => {
          if (this.searchTimer) window.clearTimeout(this.searchTimer);
          this.searchTimer = window.setTimeout(() => void this.refresh(), 220);
        });
      }
      if (plateSel) plateSel.addEventListener('change', () => void this.refresh());
      if (onlyWarn) onlyWarn.addEventListener('change', () => void this.refresh());
      if (btnRefresh) btnRefresh.addEventListener('click', () => void this.refresh());
      if (btnLoad) btnLoad.addEventListener('click', () => {
        if (this.selectedRun && this.selectedRun.mode === 'single') {
          void openHistoryRunInWorkbench(this.selectedRun.id);
        }
      });
      if (btnOpen) btnOpen.addEventListener('click', () => void this.openSelectedDir());
      if (btnDel) btnDel.addEventListener('click', () => void this.deleteSelected());
    },

    populatePlates(meta) {
      const sel = byId('history-plate-filter');
      if (!sel || !meta) return;
      const cur = sel.value;
      sel.innerHTML = '<option value="">全部板号</option>';
      for (const pid of plateIdsForSelect()) {
        const opt = document.createElement('option');
        opt.value = pid;
        const info = meta.plate_meta && meta.plate_meta[pid];
        opt.textContent = info ? `${pid} · ${info.reagent || info[0] || ''}` : pid;
        sel.appendChild(opt);
      }
      sel.value = cur;
    },

    async refresh() {
      const query = (byId('history-search') && byId('history-search').value.trim()) || '';
      const plateId = (byId('history-plate-filter') && byId('history-plate-filter').value) || '';
      const onlyWarnings = Boolean(byId('history-only-warn') && byId('history-only-warn').checked);
      try {
        const res = await API.historyList({ query, plateId, onlyWarnings, limit: 120 });
        this.runs = Array.isArray(res.runs) ? res.runs : [];
        this.renderList();
        if (this.selectedId && this.runs.some((r) => r.id === this.selectedId)) {
          await this.select(this.selectedId);
        } else if (this.runs.length > 0) {
          await this.select(this.runs[0].id);
        } else {
          this.selectedId = null;
          this.selectedRun = null;
          this.renderDetail(null);
        }
      } catch (error) {
        Feedback.showError(error, '读取本地历史记录失败');
      }
    },

    renderList() {
      const tbody = byId('history-tbody');
      const emptyEl = byId('history-empty');
      const cntEl = byId('history-count');
      if (cntEl) cntEl.textContent = `${this.runs.length} 条`;
      if (!tbody) return;
      tbody.innerHTML = '';
      if (emptyEl) emptyEl.hidden = this.runs.length > 0;
      for (const r of this.runs) {
        const tr = document.createElement('tr');
        tr.style.cursor = 'pointer';
        if (r.id === this.selectedId) tr.classList.add('is-selected');
        tr.addEventListener('click', () => void this.select(r.id));

        tr.appendChild(make('td', 'mono', formatRunTime(r.created_at)));

        const tdMode = document.createElement('td');
        const modeChip = make('span', `badge-chip ${r.mode === 'batch' ? 'is-info' : ''}`, r.mode === 'batch' ? '批量' : '单板');
        tdMode.appendChild(modeChip);
        tr.appendChild(tdMode);

        const plateTxt = r.mode === 'batch'
          ? (r.plate_id || '多板批次')
          : `${r.plate_id || '—'} ${r.reagent || ''}`.trim();
        tr.appendChild(make('td', '', plateTxt));

        const tdName = make('td', '', r.image_name || r.out_dir || '—');
        tdName.title = r.image_path || r.out_dir || '';
        tr.appendChild(tdName);

        const wellTxt = r.mode === 'batch'
          ? `${r.detected_wells || 0} / ${r.inferred_wells || 0}`
          : `${r.detected_wells || 0} / ${r.inferred_wells || 0}`;
        tr.appendChild(make('td', 'mono', wellTxt));

        const tdWarn = document.createElement('td');
        const warns = Array.isArray(r.warnings) ? r.warnings : [];
        const wChip = make('span', `badge-chip ${warns.length ? 'is-warn' : 'is-ok'}`, warns.length ? `${warns.length} 项告警` : '正常');
        tdWarn.appendChild(wChip);
        tr.appendChild(tdWarn);

        tbody.appendChild(tr);
      }
    },

    async select(runId) {
      this.selectedId = runId;
      for (const tr of document.querySelectorAll('#history-tbody tr')) tr.classList.remove('is-selected');
      const idx = this.runs.findIndex((r) => r.id === runId);
      const rows = document.querySelectorAll('#history-tbody tr');
      if (idx >= 0 && rows[idx]) rows[idx].classList.add('is-selected');
      try {
        const res = await API.historyDetail(runId);
        this.selectedRun = res.run || null;
        this.renderDetail(this.selectedRun);
      } catch (error) {
        Feedback.showError(error, '读取历史记录详情失败');
      }
    },

    renderDetail(run) {
      const emptyEl = byId('history-detail-empty');
      const bodyEl = byId('history-detail-body');
      if (!run) {
        if (emptyEl) emptyEl.hidden = false;
        if (bodyEl) bodyEl.hidden = true;
        return;
      }
      if (emptyEl) emptyEl.hidden = true;
      if (bodyEl) bodyEl.hidden = false;

      const modeBadge = byId('hd-mode-badge');
      const titleEl = byId('hd-title');
      const timeEl = byId('hd-time');
      if (modeBadge) {
        modeBadge.textContent = run.mode === 'batch' ? '批量处理记录' : '单板导出记录';
        modeBadge.className = `badge-chip ${run.mode === 'batch' ? 'is-info' : 'is-ok'}`;
      }
      if (titleEl) titleEl.textContent = run.image_name || `${run.plate_id} ${run.reagent}` || `记录 #${run.id}`;
      if (timeEl) timeEl.textContent = `#${run.id} · ${formatRunTime(run.created_at)}`;

      const payload = run.payload || {};
      const outputs = payload.outputs || {};
      const previewPath = outputs.vis_png || payload.image_path || run.image_path || '';
      const imgEl = byId('hd-preview-img');
      const phEl = byId('hd-preview-placeholder');
      if (imgEl && phEl) {
        if (previewPath && run.mode === 'single') {
          imgEl.src = API.historyImageUrl(previewPath);
          imgEl.hidden = false;
          phEl.hidden = true;
          imgEl.onerror = () => {
            imgEl.hidden = true;
            phEl.hidden = false;
            phEl.textContent = '关联定位图已移动或删除';
          };
        } else {
          imgEl.hidden = true;
          imgEl.removeAttribute('src');
          phEl.hidden = false;
          phEl.textContent = run.mode === 'batch' ? '批量任务摘要（可在下方点击单板进入复核）' : '无可用定位缩略图';
        }
      }

      const metricsEl = byId('hd-metrics');
      if (metricsEl) {
        const sum = run.summary || {};
        const pairs = run.mode === 'batch'
          ? [
              ['总板数', String(sum.total ?? sum.plate_count ?? '—')],
              ['完成/失败', `${sum.completed ?? '—'} / ${(sum.counts && sum.counts.error) ?? 0}`],
              ['总检出/推算孔', `${run.detected_wells} / ${run.inferred_wells}`],
              ['输出目录', run.out_dir || '—'],
            ]
          : [
              ['板号 / 试剂', `${run.plate_id || '—'} ${run.reagent || ''}`.trim()],
              ['定位路线', run.route || '—'],
              ['直接检出 / 推算', `${run.detected_wells} / ${run.inferred_wells}`],
              ['样品 ΔRGB 中位', sum.sample_drgb_median != null ? String(sum.sample_drgb_median) : '—'],
              ['最强有效样品孔', sum.strongest_sample || '—'],
              ['质控最大互差', sum.qc_max_spread_drgb != null ? String(sum.qc_max_spread_drgb) : '—'],
            ];
        metricsEl.innerHTML = '';
        for (const [k, v] of pairs) {
          const wrap = document.createElement('div');
          wrap.appendChild(make('dt', '', k));
          wrap.appendChild(make('dd', '', v));
          metricsEl.appendChild(wrap);
        }
      }

      const warnEl = byId('hd-warnings');
      const warns = Array.isArray(run.warnings) ? run.warnings : [];
      if (warnEl) {
        if (warns.length > 0) {
          warnEl.hidden = false;
          warnEl.textContent = `质控告警：${warns.map((w) => describeWarning(w).title).join('；')}`;
        } else {
          warnEl.hidden = true;
        }
      }

      const batchBox = byId('hd-batch-plates');
      const batchList = byId('hd-batch-list');
      if (batchBox && batchList) {
        const items = Array.isArray(payload.items) ? payload.items : [];
        if (run.mode === 'batch' && items.length > 0) {
          batchBox.hidden = false;
          batchList.innerHTML = '';
          for (const it of items) {
            const li = document.createElement('li');
            const label = make('span', '', `${it.plate_id || '—'} · ${it.filename || String(it.img_path || '').split(/[\\/]/).pop()}`);
            li.appendChild(label);
            if (it.status === 'ok' || it.status === 'warn') {
              const btn = make('button', 'btn btn-small btn-secondary', '载入复核');
              btn.type = 'button';
              btn.addEventListener('click', () => {
                if (it.run_id) void openHistoryRunInWorkbench(it.run_id);
                else void openImageInWorkbench(it.img_path, it.plate_id);
              });
              li.appendChild(btn);
            } else {
              li.appendChild(make('span', 'badge-chip is-err', it.status === 'error' ? '失败' : it.status));
            }
            batchList.appendChild(li);
          }
        } else {
          batchBox.hidden = true;
        }
      }

      const btnLoad = byId('btn-history-load');
      const btnOpen = byId('btn-history-open-dir');
      if (btnLoad) btnLoad.hidden = run.mode !== 'single';
      if (btnOpen) btnOpen.disabled = !run.out_dir;
    },

    async openSelectedDir() {
      if (!this.selectedRun || !this.selectedRun.out_dir) return;
      try {
        await API.openPath(this.selectedRun.out_dir);
      } catch (error) {
        Feedback.showError(error, '打开历史导出目录失败');
      }
    },

    async deleteSelected() {
      if (!this.selectedRun) return;
      const targetId = this.selectedRun.id;
      try {
        await API.historyDelete(targetId);
        Feedback.toast(`已删除历史记录 #${targetId}`, { tone: 'success' });
        this.selectedId = null;
        this.selectedRun = null;
        await this.refresh();
      } catch (error) {
        Feedback.showError(error, '删除历史记录失败');
      }
    },
  };

  const TemplatesModule = {
    testing: false,

    init() {
      const btnLoad = byId('btn-tpl-load');
      const btnExport = byId('btn-tpl-export');
      const btnClear = byId('btn-tpl-clear');
      const btnTest = byId('btn-run-selftest');

      if (btnLoad) btnLoad.addEventListener('click', () => void this.loadExternal());
      if (btnExport) btnExport.addEventListener('click', () => void this.exportBuiltin());
      if (btnClear) btnClear.addEventListener('click', () => void this.clearExternal());
      if (btnTest) btnTest.addEventListener('click', () => void this.runSelfTest());
    },

    render() {
      const meta = state.meta;
      const badge = byId('tpl-active-badge');
      const btnClear = byId('btn-tpl-clear');
      const customPath = (meta && meta.current_template_path) || '';
      if (badge) {
        badge.textContent = customPath
          ? `当前外部模板：${customPath.split(/[\\/]/).pop()}`
          : '当前：内置 11 板真实模板';
        badge.title = customPath || '使用 broad_table_v2 内置 11 块板真实模板';
      }
      if (btnClear) btnClear.disabled = !customPath;

      const tbody = byId('tpl-catalog-tbody');
      if (!tbody || !meta || !meta.plate_meta) return;
      tbody.innerHTML = '';
      const ids = Array.isArray(meta.builtin_plate_ids) ? meta.builtin_plate_ids : Object.keys(meta.plate_meta);
      for (const pid of ids) {
        const info = meta.plate_meta[pid];
        if (!info) continue;
        const tr = document.createElement('tr');
        tr.appendChild(make('td', 'mono', pid));
        tr.appendChild(make('td', '', info.reagent || info[0] || '—'));
        tr.appendChild(make('td', 'mono', info.abbr || info[1] || '—'));
        tr.appendChild(make('td', '', info.target || info[2] || '—'));
        tr.appendChild(make('td', '', info.color || info[3] || '—'));
        tr.appendChild(make('td', '', info.window || info[4] || '—'));
        tbody.appendChild(tr);
      }
    },

    async loadExternal() {
      try {
        const picked = await API.pickFile('xlsx', '选择自定义 96 孔板标签模板 (.xlsx)');
        if (!picked || picked.cancelled || !picked.path) return;
        await API.loadTemplate(picked.path);
        await initializeMeta();
        Feedback.toast(`已切换标签模板：${picked.path.split(/[\\/]/).pop()}`, { tone: 'success' });
      } catch (error) {
        Feedback.showError(error, '加载外部模板失败');
      }
    },

    async exportBuiltin() {
      try {
        const picked = await API.pickFile('save_xlsx', '导出内置 11 块板真实标签模板');
        if (!picked || picked.cancelled || !picked.path) return;
        const res = await API.exportBuiltinTemplate(picked.path);
        const saved = res.path || picked.path;
        Feedback.toast('已导出内置 11 板真实模板', {
          tone: 'success',
          actionLabel: '打开文件',
          onAction: () => void API.openPath(saved),
        });
      } catch (error) {
        Feedback.showError(error, '导出内置模板失败');
      }
    },

    async clearExternal() {
      try {
        await API.clearTemplate();
        await initializeMeta();
        Feedback.toast('已恢复使用内置 11 板真实模板', { tone: 'success' });
      } catch (error) {
        Feedback.showError(error, '恢复内置模板失败');
      }
    },

    async runSelfTest() {
      if (this.testing) return;
      this.testing = true;
      const btn = byId('btn-run-selftest');
      const badge = byId('selftest-badge');
      const logEl = byId('selftest-log');
      const timeEl = byId('selftest-time');
      if (btn) btn.disabled = true;
      if (badge) { badge.textContent = '运行中…'; badge.className = 'badge-chip is-running'; }
      if (logEl) logEl.textContent = '正在执行 broad_table_v2.run_self_test()（含 CIEDE2000 数学验证与合成 96 孔定位取色闭环）…';
      const t0 = performance.now();
      try {
        const res = await API.selfTest();
        const dt = ((performance.now() - t0) / 1000).toFixed(2);
        if (badge) { badge.textContent = '自检通过'; badge.className = 'badge-chip is-ok'; }
        if (timeEl) timeEl.textContent = `耗时 ${dt}s`;
        if (logEl) logEl.textContent = res.log || 'PASS';
        Feedback.toast('引擎算法自检全部通过', { tone: 'success' });
      } catch (error) {
        if (badge) { badge.textContent = '自检失败'; badge.className = 'badge-chip is-err'; }
        if (logEl) logEl.textContent = (error && error.details) || (error && error.message) || String(error);
        Feedback.showError(error, '引擎自检未通过');
      } finally {
        this.testing = false;
        if (btn) btn.disabled = false;
      }
    },
  };

  /* ── 10. Bootstrap ──────────────────────────────────────────────────── */

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
  else init();
})();
