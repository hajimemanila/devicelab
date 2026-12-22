const apiToken =
  document.querySelector('meta[name="devicelab-token"]')?.getAttribute('content') || '';

const GRID_LAYOUT_STORAGE_KEY = 'devicelab.gridLayout';
const DRAWER_COLLAPSED_STACKED_STORAGE_KEY = 'devicelab.drawerCollapsedStacked';
const LIVE_MONITOR_INTERVAL_STORAGE_KEY = 'devicelab.liveMonitorIntervalMs';
const DIFF_ENABLED_STORAGE_KEY = 'devicelab.overview.diffEnabledBySerial';
const TAP_TARGET_STORAGE_KEY = 'devicelab.overview.tapTargetBySerial';
const OVERVIEW_DIFF_GRID_SIZE = 32;
const OVERVIEW_DIFF_TOP_SKIP_ROWS = Math.ceil(OVERVIEW_DIFF_GRID_SIZE * 0.1);
const OVERVIEW_DIFF_PIXEL_THRESHOLD = 18;
const OVERVIEW_DIFF_HIGHLIGHT_PCT = 2.0;
const OVERVIEW_DIFF_RECENT_MS = 10_000;
const DEFAULT_LIVE_MONITOR_INTERVAL_MS = 1500;
const VALID_LIVE_MONITOR_INTERVALS = new Set([1000, 1500, 2000, 5000]);
const URL_HISTORY_STORAGE_KEY = 'devicelab.urlHistory';
const PINNED_URLS_STORAGE_KEY = 'devicelab.pinnedUrls';
const DEFAULT_TARGET_URL = 'http://localhost:3000';
const MAX_URL_HISTORY = 12;
const VALID_GRID_LAYOUTS = new Set(['row-scroll', 'grid-2x2', 'fit-all']);
const VALID_COCKPIT_MODES = new Set(['overview', 'qa', 'fleet']);
const VALID_COCKPIT_FOCUS_ACTIONS = new Set([
  'live_touch',
  'close_live_touch',
  'select',
  'mode',
  'layout',
]);

function loadInitialCockpitMode() {
  try {
    const mode = (new URLSearchParams(window.location.search).get('mode') || '')
      .trim()
      .toLowerCase();
    if (mode && VALID_COCKPIT_MODES.has(mode)) {
      return mode;
    }
  } catch {
    // Ignore URL parsing errors
  }
  return 'overview';
}

function defaultActiveTabForMode(mode) {
  if (mode === 'qa') return 'visual-qa';
  if (mode === 'fleet') return 'fleet-job';
  return 'live-touch';
}

function defaultOpenAccordionsForMode(mode) {
  if (mode === 'qa') {
    return {
      'visual-qa': true,
      'fleet-job': true,
      'console-net': false,
      'live-touch': false,
      hardware: false,
      automation: false,
      'action-history': false,
      dogfooding: false,
    };
  }
  if (mode === 'fleet') {
    return {
      'visual-qa': false,
      'fleet-job': true,
      'console-net': false,
      'live-touch': false,
      hardware: false,
      automation: false,
      'action-history': false,
      dogfooding: false,
    };
  }
  return {
    'visual-qa': false,
    'fleet-job': false,
    'console-net': false,
    'live-touch': true,
    hardware: false,
    automation: false,
    'action-history': false,
    dogfooding: false,
  };
}

const initialCockpitMode = loadInitialCockpitMode();
const PREVIEW_POOL_CONCURRENCY = 4;
const PREVIEW_REQUEST_TIMEOUT_MS = 5000;
const PREVIEW_BACKOFF_BASE_MS = 1000;
const PREVIEW_BACKOFF_MAX_MS = 15000;
const LIVE_TOUCH_EMBED_TIMEOUT_MS = 10000;
const COMPACT_CHROME_MEDIA_QUERY = '(max-width: 1024px), (max-height: 500px)';
const STACKED_INSPECTOR_MEDIA_QUERY = '(max-width: 1024px)';

function normalizeUrlEntry(raw) {
  if (typeof raw !== 'string') return '';
  const trimmed = raw.trim();
  return trimmed;
}

function readStorageItem(key) {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStorageItem(key, value) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Ignore storage access errors
  }
}

function writeStorageJson(key, value) {
  try {
    writeStorageItem(key, JSON.stringify(value));
  } catch {
    // Ignore storage serialization errors
  }
}

function loadStoredObjectMap(key, normalizeEntry) {
  const raw = readStorageItem(key);
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return {};
    }
    const clean = {};
    for (const [entryKey, value] of Object.entries(parsed)) {
      const normalized = normalizeEntry(value, entryKey);
      if (normalized !== null && normalized !== undefined) {
        clean[entryKey] = normalized;
      }
    }
    return clean;
  } catch {
    return {};
  }
}

function loadStoredUrlList(storageKey, maxItems = MAX_URL_HISTORY) {
  const raw = readStorageItem(storageKey);
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const seen = new Set();
    const out = [];
    for (const item of parsed) {
      const normalized = normalizeUrlEntry(item);
      if (!normalized || seen.has(normalized)) continue;
      seen.add(normalized);
      out.push(normalized);
      if (out.length >= maxItems) break;
    }
    return out;
  } catch {
    return [];
  }
}

function saveStoredUrlList(storageKey, items) {
  writeStorageJson(storageKey, items);
}

function formatUrlOptionLabel(url) {
  try {
    const parsed = new URL(url);
    const pathPart = `${parsed.pathname === '/' ? '' : parsed.pathname}${parsed.search}${parsed.hash}`;
    return `${parsed.host}${pathPart || '/'}`;
  } catch {
    return url;
  }
}

function loadStoredGridLayout() {
  const saved = readStorageItem(GRID_LAYOUT_STORAGE_KEY);
  if (saved && VALID_GRID_LAYOUTS.has(saved)) {
    return saved;
  }
  return 'fit-all';
}

function saveGridLayout(mode) {
  writeStorageItem(GRID_LAYOUT_STORAGE_KEY, mode);
}

function isStackedInspectorViewport() {
  if (typeof window.matchMedia === 'function') {
    return window.matchMedia(STACKED_INSPECTOR_MEDIA_QUERY).matches;
  }
  return window.innerWidth <= 1024;
}

function loadStoredStackedDrawerCollapsed() {
  const saved = readStorageItem(DRAWER_COLLAPSED_STACKED_STORAGE_KEY);
  if (saved === 'true') return true;
  if (saved === 'false') return false;
  return null;
}

function saveStackedDrawerCollapsed(collapsed) {
  writeStorageItem(DRAWER_COLLAPSED_STACKED_STORAGE_KEY, collapsed ? 'true' : 'false');
}

function loadStoredLiveMonitorInterval() {
  const saved = readStorageItem(LIVE_MONITOR_INTERVAL_STORAGE_KEY);
  if (saved !== null) {
    const parsed = Number(saved);
    if (VALID_LIVE_MONITOR_INTERVALS.has(parsed)) {
      return parsed;
    }
  }
  return DEFAULT_LIVE_MONITOR_INTERVAL_MS;
}

function saveLiveMonitorInterval(ms) {
  writeStorageItem(LIVE_MONITOR_INTERVAL_STORAGE_KEY, String(ms));
}

function loadStoredDiffEnabledMap() {
  return loadStoredObjectMap(DIFF_ENABLED_STORAGE_KEY, (value) =>
    typeof value === 'boolean' ? value : null
  );
}

function saveDiffEnabledMap(map) {
  writeStorageJson(DIFF_ENABLED_STORAGE_KEY, map || {});
}

function isOverviewDiffEnabled(serial) {
  if (!serial) return true;
  const val = state.previewDiffEnabled?.[serial];
  return val !== false;
}

function normalizeTapTarget(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const xNorm = Number(raw.xNorm);
  const yNorm = Number(raw.yNorm);
  if (!Number.isFinite(xNorm) || !Number.isFinite(yNorm)) return null;
  if (xNorm < 0 || xNorm > 1 || yNorm < 0 || yNorm > 1) return null;
  return {
    xNorm: Math.round(xNorm * 1000) / 1000,
    yNorm: Math.round(yNorm * 1000) / 1000,
  };
}

function loadStoredTapTargets() {
  return loadStoredObjectMap(TAP_TARGET_STORAGE_KEY, normalizeTapTarget);
}

function saveTapTargets(map) {
  writeStorageJson(TAP_TARGET_STORAGE_KEY, map || {});
}

function computeFitAllGrid(deviceCount) {
  const n = Math.max(0, Number(deviceCount) || 0);
  if (n <= 2) return { cols: 2, rows: 1 };
  if (n <= 4) return { cols: 2, rows: 2 };
  if (n <= 6) return { cols: 3, rows: 2 };
  if (n <= 9) return { cols: 3, rows: 3 };
  const cols = Math.ceil(Math.sqrt(n));
  const rows = Math.ceil(n / cols);
  return { cols, rows };
}

const state = {
  mode: initialCockpitMode, // 'overview' | 'qa' | 'fleet'
  view: 'grid', // 'grid' | 'compare'
  gridLayout: loadStoredGridLayout(), // 'row-scroll' | 'grid-2x2' | 'fit-all'
  urlHistory: loadStoredUrlList(URL_HISTORY_STORAGE_KEY, MAX_URL_HISTORY),
  pinnedUrls: loadStoredUrlList(PINNED_URLS_STORAGE_KEY, 50),
  activeTab: defaultActiveTabForMode(initialCockpitMode),
  openAccordions: defaultOpenAccordionsForMode(initialCockpitMode),
  drawerCollapsed: false,
  mobileChromeExpanded: false,
  selectedSerial: null,
  compareSerials: [],
  compareSyncScroll: true,
  scrollPercents: {},
  devices: [],
  fleetStatus: 'idle', // 'idle' | 'loading' | 'ready' | 'error'
  fleetError: null,
  inspections: {},
  inspectInFlight: {},
  inspectHydratedUrl: {},
  inspectSeq: {},
  reverifyInFlight: {},
  highlightedIssueId: null,
  consoleFilter: 'all', // 'all' | 'errors'
  jobs: [],
  fleetDispatchInFlight: false,
  fleetUrlEditing: false,
  fleetUrlEditSnapshot: '',
  streamTransport: 'webcodecs', // 'webcodecs' | 'webrtc'
  auditScope: 'issues',
  auditSheetMode: 'single',
  auditPreviewTab: 'sheet',
  auditSerials: null,
  auditHistory: [],
  auditBaselineId: '',
  auditDiff: null,
  auditDiffLoading: false,
  auditDiffError: null,
  auditDiffSeq: 0,
  auditDiffAbortController: null,
  auditHistorySeq: 0,
  auditHistoryAbortController: null,
  auditGenerationInFlight: false,
  auditGenerationSeq: 0,
  auditGenerationAbortController: null,
  auditGenerationTriggerEl: null,
  lastBundle: null,
  previewObjectUrls: {},
  previewMimeTypes: {},
  previewDiffEnabled: loadStoredDiffEnabledMap(),
  previewDiffFrames: {},
  previewDiffMetrics: {},
  overviewTapTargets: loadStoredTapTargets(),
  overviewTapAimSerial: null,
  automations: {
    scripts: [],
    devices: {},
    metric_by_serial: {},
    latest_event_seq: 0,
    skip_by_serial: {},
    watchers: [],
    active_watcher_count: 0,
  },
  automationToggleInFlight: {},
  lastAutomationsFetchAt: 0,
  automationsFetchInFlight: null,
  automationsRequestSeq: 0,
  lastAutomationsSignature: '',
  wsConnected: false,
  watchersModalReturnFocus: null,
  watchersFilterSerial: '',
  watchersEvents: [],
  watchersEventsMeta: null,
  watchersEventsLoading: false,
  watchersEventsError: '',
  watchersEventsRequestSeq: 0,
  watchersEventsAbortController: null,
  watchersDisarmInFlight: {},
  watchersActiveTab: 'watchers',
  actionHistoryItems: [],
  actionHistoryMeta: null,
  actionHistoryLoading: false,
  actionHistoryError: '',
  actionHistoryRequestSeq: 0,
  actionHistoryAbortController: null,
  actionHistoryExpandedSeqs: new Set(),
  actionHistoryFilterStatus: 'all',
  actionHistoryFilterCaller: '',
  actionHistoryFilterQuery: '',
  inspectorActionHistoryItems: [],
  inspectorActionHistoryMeta: null,
  inspectorActionHistoryLoading: false,
  inspectorActionHistoryError: '',
  inspectorActionHistoryRequestSeq: 0,
  inspectorActionHistoryAbortController: null,
  inspectorActionHistoryLoadedSerial: null,
  dogfoodStatus: null,
  dogfoodLoading: false,
  dogfoodError: '',
  dogfoodRequestSeq: 0,
  dogfoodAbortController: null,
  dogfoodLoadedOnce: false,
  previewEtags: {},
  previewInFlight: {},
  previewSeq: {},
  previewFailures: {},
  previewBackoffUntil: {},
  renderCache: {
    summaryHtml: '',
    mobileChromeBadgeKey: '',
    gridLayoutKey: '',
    gridCardSigs: {},
    gridCardBboxSigs: {},
    compareDiffHtml: '',
    compareSlotSigs: {},
    compareSlotBboxSigs: {},
    inspectorSig: '',
  },
  liveMonitorEnabled: true,
  liveMonitorIntervalMs: loadStoredLiveMonitorInterval(),
  liveMonitorTimer: null,
  liveMonitorSweepInFlight: false,
  scrcpyEmbedBaseUrl: '',
  liveTouchSerial: null,
  liveTouchNativeBar: false,
  liveTouchOrientation: null, // 'portrait' | 'landscape' | null
  liveTouchStreamDimensions: null, // { width: number, height: number } | null
  liveTouchOpenPopover: null, // 'text' | 'shortcuts' | 'hotkeys' | null
  liveTouchBusyActions: new Map(), // action -> busyToken
  liveTouchBusySeq: 0,
  liveTouchEmbedRequestId: 0,
  liveTouchEmbedTimeoutId: null,
  liveTouchEmbedHost: '',
  liveTouchReturnFocus: null,
  auditModalReturnFocus: null,
  notifyModalReturnFocus: null,
  notifySerial: null,
  notifyOtpOnly: false,
  notifyQuery: '',
  notifyData: null,
  notifyError: null,
  notifyLoading: false,
  notifyRequestSeq: 0,
  notifyAbortController: null,
};

function captureFocusTarget(el = document.activeElement) {
  if (!(el instanceof HTMLElement) || el === document.body) {
    return null;
  }
  let fallbackSelector = null;
  if (el.id) {
    fallbackSelector = `#${CSS.escape(el.id)}`;
  } else if (el.matches('.btn-open-fullscreen[data-fullscreen-serial]')) {
    const serial = el.getAttribute('data-fullscreen-serial');
    if (serial) {
      fallbackSelector = `.btn-open-fullscreen[data-fullscreen-serial="${CSS.escape(serial)}"]`;
    }
  } else if (el.matches('.device-card[data-serial]')) {
    const serial = el.getAttribute('data-serial');
    if (serial) {
      fallbackSelector = `.device-card[data-serial="${CSS.escape(serial)}"]`;
    }
  }
  return { el, fallbackSelector };
}

function restoreFocusTarget(target) {
  if (!target) return;
  const candidate =
    target.el && target.el.isConnected
      ? target.el
      : target.fallbackSelector
        ? document.querySelector(target.fallbackSelector)
        : null;
  if (candidate instanceof HTMLElement && !candidate.hasAttribute('disabled')) {
    candidate.focus({ preventScroll: true });
  }
}

const els = {
  topBar: document.querySelector('.top-bar'),
  btnToggleMobileChrome: document.getElementById('btnToggleMobileChrome'),
  mobileChromeBadge: document.getElementById('mobileChromeBadge'),
  workspaceShell: document.getElementById('workspaceShell'),
  gridToolbar: document.getElementById('gridToolbar'),
  viewModeSwitcher: document.getElementById('viewModeSwitcher'),
  gridLayoutMeta: document.getElementById('gridLayoutMeta'),
  gridView: document.getElementById('gridView'),
  compareView: document.getElementById('compareView'),
  compareDiffStrip: document.getElementById('compareDiffStrip'),
  compareSlots: document.getElementById('compareSlots'),
  btnCompareSyncScroll: document.getElementById('btnCompareSyncScroll'),
  btnCompareSwap: document.getElementById('btnCompareSwap'),
  btnCompareVisualQa: document.getElementById('btnCompareVisualQa'),
  qaBar: document.getElementById('qaBar'),
  qaClearCache: document.getElementById('qaClearCache'),
  fleetBar: document.getElementById('fleetBar'),
  fleetForm: document.getElementById('fleetForm'),
  fleetPreset: document.getElementById('fleetPreset'),
  fleetTargetUrlControl: document.getElementById('fleetTargetUrlControl'),
  btnFleetTargetUrl: document.getElementById('btnFleetTargetUrl'),
  fleetTargetUrlValue: document.getElementById('fleetTargetUrlValue'),
  fleetTargetUrlInput: document.getElementById('fleetTargetUrlInput'),
  fleetInstruction: document.getElementById('fleetInstruction'),
  btnDispatchFleet: document.getElementById('btnDispatchFleet'),
  urlForm: document.getElementById('urlForm'),
  routePreset: document.getElementById('routePreset'),
  targetUrlInput: document.getElementById('targetUrlInput'),
  btnPinUrl: document.getElementById('btnPinUrl'),
  summaryStrip: document.getElementById('summaryStrip'),
  inspectorDrawer: document.getElementById('inspectorDrawer'),
  inspectorDeviceTitle: document.getElementById('inspectorDeviceTitle'),
  inspectorDeviceMeta: document.getElementById('inspectorDeviceMeta'),
  inspectorBody: document.getElementById('inspectorBody'),
  btnToggleDrawer: document.getElementById('btnToggleDrawer'),
  btnLiveMonitor: document.getElementById('btnLiveMonitor'),
  liveIntervalSelect: document.getElementById('liveIntervalSelect'),
  liveTouchModal: document.getElementById('liveTouchModal'),
  liveTouchTitle: document.getElementById('liveTouchTitle'),
  liveTouchStatusPill: document.getElementById('liveTouchStatusPill'),
  liveTouchStage: document.getElementById('liveTouchStage'),
  liveTouchIframe: document.getElementById('liveTouchIframe'),
  liveTouchToolbar: document.getElementById('liveTouchToolbar'),
  btnLiveTouchNativeBar: document.getElementById('btnLiveTouchNativeBar'),
  liveTouchTextForm: document.getElementById('liveTouchTextForm'),
  liveTouchTextInput: document.getElementById('liveTouchTextInput'),
  liveTouchTextClear: document.getElementById('liveTouchTextClear'),
  liveTouchToastStack: document.getElementById('liveTouchToastStack'),
  imageViewer: document.getElementById('imageViewer'),
  imageViewerImg: document.getElementById('imageViewerImg'),
  btnCloseImageViewer: document.getElementById('btnCloseImageViewer'),
  liveTouchExternalLink: document.getElementById('liveTouchExternalLink'),
  liveTouchHttpsNotice: document.getElementById('liveTouchHttpsNotice'),
  liveTouchHttpsUrl: document.getElementById('liveTouchHttpsUrl'),
  auditModal: document.getElementById('auditModal'),
  auditModalContent: document.querySelector('#auditModal .audit-modal__content'),
  auditModalStatusBanner: document.getElementById('auditModalStatusBanner'),
  auditSummaryBar: document.getElementById('auditSummaryBar'),
  btnToggleAuditOptions: document.getElementById('btnToggleAuditOptions'),
  btnToggleAuditDevices: document.getElementById('btnToggleAuditDevices'),
  auditDevicesToggleLabel: document.getElementById('auditDevicesToggleLabel'),
  auditDeviceStrip: document.getElementById('auditDeviceStrip'),
  auditModalBody: document.getElementById('auditModalBody'),
  auditBaselineSelect: document.getElementById('auditBaselineSelect'),
  auditHistorySelect: document.getElementById('auditHistorySelect'),
  auditFilterChip: document.getElementById('auditFilterChip'),
  auditFilterChipLabel: document.getElementById('auditFilterChipLabel'),
  btnDownloadZip: document.getElementById('btnDownloadZip'),
  btnCopyMd: document.getElementById('btnCopyMd'),
  auditMoreExports: document.getElementById('auditMoreExports'),
  btnAuditMoreExports: document.getElementById('btnAuditMoreExports'),
  auditMoreExportsMenu: document.getElementById('auditMoreExportsMenu'),
  btnDownloadPng: document.getElementById('btnDownloadPng'),
  btnAuditReloadLatest: document.getElementById('btnAuditReloadLatest'),
  auditToastStack: document.getElementById('auditToastStack'),
  notifyModal: document.getElementById('notifyModal'),
  notifyDeviceBadge: document.getElementById('notifyDeviceBadge'),
  notifyFilterForm: document.getElementById('notifyFilterForm'),
  notifyQueryInput: document.getElementById('notifyQueryInput'),
  btnNotifyOtpOnly: document.getElementById('btnNotifyOtpOnly'),
  btnNotifyRefresh: document.getElementById('btnNotifyRefresh'),
  notifyMetaSummary: document.getElementById('notifyMetaSummary'),
  notifyModalBody: document.getElementById('notifyModalBody'),
  btnCloseNotifyModal: document.getElementById('btnCloseNotifyModal'),
  notifyToastStack: document.getElementById('notifyToastStack'),
  watchersModal: document.getElementById('watchersModal'),
  watchersSummaryBadge: document.getElementById('watchersSummaryBadge'),
  btnCloseWatchersModal: document.getElementById('btnCloseWatchersModal'),
  watchersSerialFilter: document.getElementById('watchersSerialFilter'),
  btnWatchersRefresh: document.getElementById('btnWatchersRefresh'),
  btnWatchersDisarmDevice: document.getElementById('btnWatchersDisarmDevice'),
  watchersActiveList: document.getElementById('watchersActiveList'),
  watchersEventsMeta: document.getElementById('watchersEventsMeta'),
  watchersEventsList: document.getElementById('watchersEventsList'),
  tabWatcherEvents: document.getElementById('tabWatcherEvents'),
  tabActionHistory: document.getElementById('tabActionHistory'),
  watchersTabPanelEvents: document.getElementById('watchersTabPanelEvents'),
  watchersTabPanelHistory: document.getElementById('watchersTabPanelHistory'),
  actionHistoryMeta: document.getElementById('actionHistoryMeta'),
  actionHistoryFilterBar: document.getElementById('actionHistoryFilterBar'),
  actionHistoryCallerFilter: document.getElementById('actionHistoryCallerFilter'),
  actionHistorySearchInput: document.getElementById('actionHistorySearchInput'),
  btnActionHistoryReset: document.getElementById('btnActionHistoryReset'),
  actionHistoryList: document.getElementById('actionHistoryList'),
  watchersToastStack: document.getElementById('watchersToastStack'),
  toastStack: document.getElementById('toastStack'),
  syncScrollSlider: document.getElementById('syncScrollSlider'),
  syncScrollValue: document.getElementById('syncScrollValue'),
};

const openModalStack = [];

function registerOpenModal(dialogEl) {
  if (!dialogEl) return;
  const idx = openModalStack.indexOf(dialogEl);
  if (idx !== -1) {
    openModalStack.splice(idx, 1);
  }
  openModalStack.push(dialogEl);
}

function unregisterOpenModal(dialogEl) {
  if (!dialogEl) return;
  const idx = openModalStack.indexOf(dialogEl);
  if (idx !== -1) {
    openModalStack.splice(idx, 1);
  }
}

function clearModalToastStack(stackEl) {
  if (!stackEl) return;
  stackEl.replaceChildren();
}

function getToastStackForModal(dialogEl) {
  if (dialogEl === els.auditModal) return els.auditToastStack;
  if (dialogEl === els.watchersModal) return els.watchersToastStack;
  if (dialogEl === els.notifyModal) return els.notifyToastStack;
  if (dialogEl === els.liveTouchModal) return els.liveTouchToastStack;
  return null;
}

function resolveActiveToastHost() {
  for (let i = openModalStack.length - 1; i >= 0; i -= 1) {
    const dialogEl = openModalStack[i];
    if (!dialogEl?.open) {
      openModalStack.splice(i, 1);
      continue;
    }
    const stack = getToastStackForModal(dialogEl);
    if (stack) return stack;
  }
  if (els.watchersModal?.open && els.watchersToastStack) return els.watchersToastStack;
  if (els.notifyModal?.open && els.notifyToastStack) return els.notifyToastStack;
  if (els.auditModal?.open && els.auditToastStack) return els.auditToastStack;
  if (els.liveTouchModal?.open && els.liveTouchToastStack) return els.liveTouchToastStack;
  return els.toastStack;
}

function showToast(message, tone = 'info') {
  const node = document.createElement('div');
  node.className = `toast is-${tone}`;
  node.textContent = message;
  const host = resolveActiveToastHost();
  if (!host) return;
  host.appendChild(node);
  setTimeout(() => node.remove(), 3400);
}

async function apiGet(path, { signal } = {}) {
  const res = await fetch(path, signal ? { signal } : undefined);
  if (!res.ok) {
    const err = await res.json().catch(() => null);
    const detail =
      err && typeof err.detail === 'string' && err.detail.trim() ? err.detail.trim() : '';
    throw new Error(detail || `${res.status} ${res.statusText}`);
  }
  return res.json();
}

const DEFAULT_API_POST_TIMEOUT_MS = 30000;
const QA_API_POST_TIMEOUT_MS = 45000;

function setButtonBusy(btn, busy) {
  if (!btn) return;
  btn.disabled = Boolean(busy);
  btn.classList.toggle('is-loading', Boolean(busy));
  if (busy) {
    btn.setAttribute('aria-busy', 'true');
  } else {
    btn.removeAttribute('aria-busy');
  }
}

async function apiPost(path, body = {}, { signal, timeoutMs = DEFAULT_API_POST_TIMEOUT_MS } = {}) {
  const controller = new AbortController();
  let timedOut = false;
  let timerId = null;
  const onExternalAbort = () => {
    controller.abort(signal?.reason);
  };
  if (signal) {
    if (signal.aborted) {
      controller.abort(signal.reason);
    } else {
      signal.addEventListener('abort', onExternalAbort, { once: true });
    }
  }
  const overrideTimeout = Number(window.__DEVICELAB_API_POST_TIMEOUT_MS);
  const effectiveTimeoutMs =
    Number.isFinite(overrideTimeout) && overrideTimeout > 0 ? overrideTimeout : timeoutMs;
  if (Number.isFinite(effectiveTimeoutMs) && effectiveTimeoutMs > 0) {
    timerId = setTimeout(() => {
      timedOut = true;
      controller.abort(new Error('Request timed out'));
    }, effectiveTimeoutMs);
  }
  const init = {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${apiToken}`,
    },
    body: JSON.stringify(body),
    signal: controller.signal,
  };
  try {
    const res = await fetch(path, init);
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(err.detail || `${res.status}`);
    }
    return await res.json();
  } catch (err) {
    if (timedOut) {
      throw new Error(`Request timed out (${Math.round(effectiveTimeoutMs / 1000)}s)`);
    }
    throw err;
  } finally {
    if (timerId !== null) {
      clearTimeout(timerId);
    }
    if (signal) {
      signal.removeEventListener('abort', onExternalAbort);
    }
  }
}

async function apiDelete(path, { signal, timeoutMs = DEFAULT_API_POST_TIMEOUT_MS } = {}) {
  const controller = new AbortController();
  let timedOut = false;
  let timerId = null;
  const onExternalAbort = () => {
    controller.abort(signal?.reason);
  };
  if (signal) {
    if (signal.aborted) {
      controller.abort(signal.reason);
    } else {
      signal.addEventListener('abort', onExternalAbort, { once: true });
    }
  }
  const overrideTimeout = Number(window.__DEVICELAB_API_POST_TIMEOUT_MS);
  const effectiveTimeoutMs =
    Number.isFinite(overrideTimeout) && overrideTimeout > 0 ? overrideTimeout : timeoutMs;
  if (Number.isFinite(effectiveTimeoutMs) && effectiveTimeoutMs > 0) {
    timerId = setTimeout(() => {
      timedOut = true;
      controller.abort(new Error('Request timed out'));
    }, effectiveTimeoutMs);
  }
  const init = {
    method: 'DELETE',
    headers: {
      Authorization: `Bearer ${apiToken}`,
    },
    signal: controller.signal,
  };
  try {
    const res = await fetch(path, init);
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(err.detail || `${res.status}`);
    }
    return await res.json();
  } catch (err) {
    if (timedOut) {
      throw new Error(`Request timed out (${Math.round(effectiveTimeoutMs / 1000)}s)`);
    }
    throw err;
  } finally {
    if (timerId !== null) {
      clearTimeout(timerId);
    }
    if (signal) {
      signal.removeEventListener('abort', onExternalAbort);
    }
  }
}

const crossViewCoordinator = (() => {
  const scopes = {
    grid: new AbortController(),
    liveTouch: null,
  };
  let gridSuspended = false;
  let liveTouchActive = false;

  const deferredRefresh = {
    pending: false,
    refreshShots: false,
    shotSerials: new Set(),
    forceInspectSelected: false,
    needsRender: false,
  };

  function isAbortError(err) {
    return Boolean(err && (err.name === 'AbortError' || err.code === 20));
  }

  function isGridSuspended() {
    return gridSuspended;
  }

  function getGridSignal() {
    if (gridSuspended) {
      if (!scopes.grid) {
        scopes.grid = new AbortController();
        scopes.grid.abort();
      } else if (!scopes.grid.signal.aborted) {
        scopes.grid.abort();
      }
      return scopes.grid.signal;
    }
    if (!scopes.grid || scopes.grid.signal.aborted) {
      scopes.grid = new AbortController();
    }
    return scopes.grid.signal;
  }

  function isLiveTouchActive() {
    return Boolean(liveTouchActive && scopes.liveTouch && !scopes.liveTouch.signal.aborted);
  }

  function getLiveTouchSignal() {
    if (!isLiveTouchActive()) {
      return null;
    }
    return scopes.liveTouch.signal;
  }

  function shouldSuppressLiveTouchError(err, signal = null) {
    return Boolean(
      isAbortError(err) ||
        signal?.aborted ||
        !isLiveTouchActive() ||
        !els.liveTouchModal?.open
    );
  }

  function mergeDeferredRefresh(options = {}) {
    deferredRefresh.pending = true;
    if (options.refreshShots) {
      deferredRefresh.refreshShots = true;
    }
    if (Array.isArray(options.shotSerials)) {
      for (const serial of options.shotSerials) {
        if (typeof serial === 'string' && serial) {
          deferredRefresh.shotSerials.add(serial);
        }
      }
    }
    if (options.forceInspectSelected) {
      deferredRefresh.forceInspectSelected = true;
    }
  }

  function requestRefresh(options = {}) {
    if (gridSuspended || isBlockingModalOpen()) {
      mergeDeferredRefresh(options);
      return Promise.resolve();
    }
    return scheduleRefresh(options).catch(() => {});
  }

  function requestRenderOrDefer() {
    if (gridSuspended || isBlockingModalOpen()) {
      deferredRefresh.needsRender = true;
      return;
    }
    renderAll();
  }

  function flushDeferredRefresh() {
    if (gridSuspended || isBlockingModalOpen()) {
      return false;
    }
    if (deferredRefresh.pending) {
      const options = {
        refreshShots: deferredRefresh.refreshShots,
        shotSerials: deferredRefresh.refreshShots ? [] : [...deferredRefresh.shotSerials],
        forceInspectSelected: deferredRefresh.forceInspectSelected,
        immediate: true,
      };
      deferredRefresh.pending = false;
      deferredRefresh.refreshShots = false;
      deferredRefresh.shotSerials.clear();
      deferredRefresh.forceInspectSelected = false;
      deferredRefresh.needsRender = false;
      scheduleRefresh(options).catch(() => {});
      return true;
    }
    if (deferredRefresh.needsRender) {
      deferredRefresh.needsRender = false;
      renderAll();
      return true;
    }
    return false;
  }

  function enterLiveTouch() {
    stopLiveMonitor();
    if (refreshScheduler.timer !== null) {
      clearTimeout(refreshScheduler.timer);
      refreshScheduler.timer = null;
    }
    if (refreshScheduler.pending) {
      mergeDeferredRefresh({
        refreshShots: refreshScheduler.refreshAllShots,
        shotSerials: refreshScheduler.refreshAllShots ? [] : [...refreshScheduler.shotSerials],
        forceInspectSelected: refreshScheduler.forceInspectSelected,
      });
      refreshScheduler.pending = false;
      refreshScheduler.pendingImmediate = false;
      refreshScheduler.refreshAllShots = false;
      refreshScheduler.shotSerials.clear();
      refreshScheduler.forceInspectSelected = false;
      const waiters = refreshScheduler.queuedWaiters;
      refreshScheduler.queuedWaiters = [];
      for (const waiter of waiters) {
        waiter.resolve();
      }
    }
    if (refreshAllFollowupOptions) {
      mergeDeferredRefresh(refreshAllFollowupOptions);
      refreshAllFollowupOptions = null;
    }

    gridSuspended = true;
    if (scopes.grid && !scopes.grid.signal.aborted) {
      scopes.grid.abort();
    }

    if (scopes.liveTouch && !scopes.liveTouch.signal.aborted) {
      scopes.liveTouch.abort();
    }
    scopes.liveTouch = new AbortController();
    liveTouchActive = true;
    return scopes.liveTouch.signal;
  }

  function exitLiveTouch() {
    if (!liveTouchActive && !gridSuspended && !state.liveTouchSerial) {
      return;
    }
    const closedSerial = state.liveTouchSerial;
    liveTouchActive = false;
    if (scopes.liveTouch && !scopes.liveTouch.signal.aborted) {
      scopes.liveTouch.abort();
    }
    scopes.liveTouch = null;

    const returnFocus = state.liveTouchReturnFocus;
    state.liveTouchReturnFocus = null;
    resetLiveTouchModalState();
    clearLiveTouchVisualQa(closedSerial);
    restoreFocusTarget(returnFocus);

    gridSuspended = false;
    scopes.grid = new AbortController();

    flushDeferredRefresh();
    if (state.liveMonitorEnabled && !document.hidden && !isBlockingModalOpen()) {
      scheduleLiveMonitor({ immediate: true });
    }
  }

  return {
    isAbortError,
    isGridSuspended,
    getGridSignal,
    isLiveTouchActive,
    getLiveTouchSignal,
    shouldSuppressLiveTouchError,
    requestRefresh,
    requestRenderOrDefer,
    flushDeferredRefresh,
    enterLiveTouch,
    exitLiveTouch,
  };
})();

function escapeHtml(text) {
  return String(text ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}

function getSelectedDevice() {
  return (
    state.devices.find((d) => d.serial === state.selectedSerial) ||
    state.devices[0] ||
    null
  );
}

function statusMeta(dev) {
  if (dev.status === 'hitl_required') return { cls: 'status-fail', label: 'HITL' };
  if (dev.status === 'running') return { cls: 'status-info', label: 'RUN' };
  if ((dev.console_errors || 0) > 0 || dev.status === 'error') {
    return { cls: 'status-fail', label: 'ERR' };
  }
  if ((dev.qa_issues || []).length > 0) return { cls: 'status-warn', label: 'QA' };
  return { cls: 'status-pass', label: 'PASS' };
}

function renderMobileChromeBadge({ pass = 0, qa = 0, err = 0, running = 0, vlm = 0 } = {}) {
  if (!els.mobileChromeBadge) return;
  let text;
  let tone;
  if (err > 0) {
    text = `ERR ${err}`;
    tone = 'is-fail';
  } else if (state.mode === 'fleet') {
    if (running > 0) {
      text = `RUN ${running}`;
      tone = 'is-info';
    } else if (vlm > 0) {
      text = `VLM ${vlm}`;
      tone = 'is-warn';
    } else if (state.view === 'compare') {
      text = 'Compare';
      tone = 'is-info';
    } else {
      text = `RUN ${running}`;
      tone = 'is-info';
    }
  } else if (qa > 0) {
    text = `QA ${qa}`;
    tone = 'is-warn';
  } else if (state.view === 'compare') {
    text = 'Compare';
    tone = 'is-info';
  } else {
    text = `PASS ${pass}`;
    tone = 'is-pass';
  }
  const badgeKey = `${tone}:${text}`;
  if (state.renderCache.mobileChromeBadgeKey === badgeKey) return;
  state.renderCache.mobileChromeBadgeKey = badgeKey;
  els.mobileChromeBadge.textContent = text;
  els.mobileChromeBadge.className = `mobile-chrome-badge mono ${tone}`;
}

function renderSummary() {
  let nextHtml;
  let counts;
  if (state.mode === 'fleet') {
    const running = state.jobs.filter((j) => j.status === 'running' || j.status === 'queued').length;
    const vlm = state.jobs.filter((j) => j.layer === 'vlm').length;
    const err = state.jobs.filter((j) => j.status === 'failed' || j.status === 'hitl_required').length;
    counts = { running, vlm, err };
    nextHtml =
      `<span class="sum-info">RUN ${running}</span>` +
      `<span class="sum-warn">VLM ${vlm}</span>` +
      `<span class="sum-fail">ERR ${err}</span>`;
  } else {
    let pass = 0;
    let qa = 0;
    let err = 0;

    for (const dev of state.devices) {
      const meta = statusMeta(dev);
      if (meta.label === 'PASS') pass += 1;
      else if (meta.label === 'QA') qa += 1;
      else err += 1;
    }
    counts = { pass, qa, err };
    nextHtml =
      `<span class="sum-pass">PASS ${pass}</span>` +
      `<span class="sum-warn">QA ${qa}</span>` +
      `<span class="sum-fail">ERR ${err}</span>`;
  }
  renderMobileChromeBadge(counts);
  if (state.renderCache.summaryHtml === nextHtml) return;
  state.renderCache.summaryHtml = nextHtml;
  els.summaryStrip.innerHTML = nextHtml;
}

function getBrowserViewportInset(device) {
  if (!device) return { topPct: 0, bottomPct: 0 };
  if (isIosDevice(device)) {
    return { topPct: 6.5, bottomPct: 12.0 };
  }
  const platform = String(device.platform || '').toLowerCase();
  const os = String(device.os || '');
  if (platform === 'android' || /\bandroid\b/i.test(os)) {
    return { topPct: 11.5, bottomPct: 4.0 };
  }
  return { topPct: 0, bottomPct: 0 };
}

function mapQaBboxForOverlay(issue, device) {
  const raw = issue?.bbox || {};
  const rawLeft = Number(raw.left ?? 0);
  const rawTop = Number(raw.top ?? 0);
  const rawWidth = Number(raw.width ?? 0);
  const rawHeight = Number(raw.height ?? 0);

  const isFullscreen =
    issue?.category === 'black-screen' ||
    String(issue?.id || '').includes('black-screen') ||
    (rawTop === 0 && rawHeight >= 99);

  let mappedTop = rawTop;
  let mappedHeight = rawHeight;
  if (!isFullscreen) {
    const { topPct, bottomPct } = getBrowserViewportInset(device);
    const contentHeightPct = Math.max(1, 100 - topPct - bottomPct);
    mappedTop = topPct + (rawTop / 100) * contentHeightPct;
    mappedHeight = (rawHeight / 100) * contentHeightPct;
  }

  const left = Math.max(0, Math.min(100, rawLeft));
  const top = Math.max(0, Math.min(100, mappedTop));
  const width = Math.max(0, Math.min(100 - left, rawWidth));
  const height = Math.max(0, Math.min(100 - top, mappedHeight));
  return {
    left: Number(left.toFixed(2)),
    top: Number(top.toFixed(2)),
    width: Number(width.toFixed(2)),
    height: Number(height.toFixed(2)),
  };
}

function renderBboxesHtml(issues, device = null) {
  if (state.mode === 'fleet') return '';
  if (state.mode !== 'qa') return '';
  return (issues || [])
    .map((issue) => {
      const box = mapQaBboxForOverlay(issue, device);
      const errCls = issue.severity === 'error' ? ' is-error' : '';
      let focusCls = '';
      if (state.highlightedIssueId) {
        focusCls = issue.id === state.highlightedIssueId ? ' is-highlighted' : ' is-dimmed';
      }
      return `
        <div class="qa-bbox${errCls}${focusCls}" data-issue-id="${escapeHtml(issue.id)}" style="left:${box.left}%;top:${box.top}%;width:${box.width}%;height:${box.height}%">
          <span class="qa-bbox__tag mono">${escapeHtml(issue.label)}</span>
        </div>`;
    })
    .join('');
}

function getActiveTargetUrl(serial = null) {
  const inputUrl = els.targetUrlInput?.value.trim();
  if (inputUrl) return inputUrl;
  const dev = serial ? state.devices.find((d) => d.serial === serial) : getSelectedDevice();
  return dev?.current_url || DEFAULT_TARGET_URL;
}

function syncPinButtonState() {
  if (!els.btnPinUrl || !els.targetUrlInput) return;
  const currentUrl = normalizeUrlEntry(els.targetUrlInput.value);
  const pinned = Boolean(currentUrl) && state.pinnedUrls.includes(currentUrl);
  els.btnPinUrl.classList.toggle('is-pinned', pinned);
  els.btnPinUrl.setAttribute('aria-pressed', String(pinned));
  const label = pinned ? 'このURLのピン留めを解除' : '現在のURLをピン留め';
  els.btnPinUrl.setAttribute('aria-label', label);
  els.btnPinUrl.title = label;
}

function renderUrlPresetSelect() {
  if (!els.routePreset) return;
  const currentUrl = normalizeUrlEntry(els.targetUrlInput?.value || '');
  const pinnedSet = new Set(state.pinnedUrls);
  const recentUnpinned = state.urlHistory.filter((u) => !pinnedSet.has(u));

  els.routePreset.innerHTML = '';

  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent =
    state.pinnedUrls.length || state.urlHistory.length ? '履歴 / ピン' : '履歴なし';
  els.routePreset.appendChild(placeholder);

  if (state.pinnedUrls.length > 0) {
    const pinnedGroup = document.createElement('optgroup');
    pinnedGroup.label = '★ ピン留め';
    for (const url of state.pinnedUrls) {
      const opt = document.createElement('option');
      opt.value = url;
      opt.textContent = `★ ${formatUrlOptionLabel(url)}`;
      pinnedGroup.appendChild(opt);
    }
    els.routePreset.appendChild(pinnedGroup);
  }

  if (recentUnpinned.length > 0) {
    const historyGroup = document.createElement('optgroup');
    historyGroup.label = '最近の履歴';
    for (const url of recentUnpinned) {
      const opt = document.createElement('option');
      opt.value = url;
      opt.textContent = formatUrlOptionLabel(url);
      historyGroup.appendChild(opt);
    }
    els.routePreset.appendChild(historyGroup);
  }

  const hasCurrent =
    Boolean(currentUrl) &&
    (pinnedSet.has(currentUrl) || recentUnpinned.includes(currentUrl));
  els.routePreset.value = hasCurrent ? currentUrl : '';
  syncPinButtonState();
}

function recordUrlHistory(rawUrl) {
  const url = normalizeUrlEntry(rawUrl);
  if (!url) return;
  state.urlHistory = [url, ...state.urlHistory.filter((item) => item !== url)].slice(
    0,
    MAX_URL_HISTORY
  );
  saveStoredUrlList(URL_HISTORY_STORAGE_KEY, state.urlHistory);
  renderUrlPresetSelect();
}

function togglePinUrl(rawUrl) {
  const url = normalizeUrlEntry(rawUrl);
  if (!url) {
    showToast('ピン留めするURLを入力してください', 'warn');
    return;
  }
  const exists = state.pinnedUrls.includes(url);
  if (exists) {
    state.pinnedUrls = state.pinnedUrls.filter((item) => item !== url);
    saveStoredUrlList(PINNED_URLS_STORAGE_KEY, state.pinnedUrls);
    renderUrlPresetSelect();
    showToast(`ピン留めを解除しました: ${formatUrlOptionLabel(url)}`, 'info');
  } else {
    state.pinnedUrls = [url, ...state.pinnedUrls];
    saveStoredUrlList(PINNED_URLS_STORAGE_KEY, state.pinnedUrls);
    renderUrlPresetSelect();
    showToast(`ピン留めしました: ${formatUrlOptionLabel(url)}`, 'pass');
  }
}

function syncTargetUrlRoutePreset() {
  if (!els.routePreset || !els.targetUrlInput) return;
  const currentUrl = normalizeUrlEntry(els.targetUrlInput.value);
  const matchesOption = Array.from(els.routePreset.options).some(
    (opt) => opt.value && opt.value === currentUrl
  );
  els.routePreset.value = matchesOption ? currentUrl : '';
}

function syncFleetTargetUrlUi() {
  const rawUrl = els.targetUrlInput?.value.trim() || '';
  const displayUrl = rawUrl || DEFAULT_TARGET_URL;
  if (els.fleetTargetUrlValue) {
    els.fleetTargetUrlValue.textContent = displayUrl;
  }
  if (els.btnFleetTargetUrl) {
    els.btnFleetTargetUrl.title = `対象URL: ${displayUrl}（クリックして編集）`;
    els.btnFleetTargetUrl.setAttribute('aria-label', `対象URL ${displayUrl} を編集`);
  }
  if (els.fleetTargetUrlInput && !state.fleetUrlEditing) {
    els.fleetTargetUrlInput.value = rawUrl || displayUrl;
  }
}

function openFleetTargetUrlEditor() {
  if (!els.btnFleetTargetUrl || !els.fleetTargetUrlInput || state.fleetUrlEditing) return;
  const currentUrl = els.targetUrlInput?.value ?? DEFAULT_TARGET_URL;
  state.fleetUrlEditSnapshot = currentUrl;
  state.fleetUrlEditing = true;
  els.fleetTargetUrlInput.value = currentUrl;
  els.btnFleetTargetUrl.hidden = true;
  els.fleetTargetUrlInput.hidden = false;
  els.fleetTargetUrlControl?.classList.add('is-editing');
  els.fleetTargetUrlInput.focus();
  els.fleetTargetUrlInput.select();
}

function closeFleetTargetUrlEditor({ commit = true, restoreFocus = false } = {}) {
  if (!state.fleetUrlEditing || !els.btnFleetTargetUrl || !els.fleetTargetUrlInput) return;
  state.fleetUrlEditing = false;
  if (commit) {
    const nextUrl = els.fleetTargetUrlInput.value.trim();
    if (els.targetUrlInput) {
      els.targetUrlInput.value = nextUrl || state.fleetUrlEditSnapshot || DEFAULT_TARGET_URL;
    }
  } else if (els.targetUrlInput) {
    els.targetUrlInput.value = state.fleetUrlEditSnapshot;
  }
  els.fleetTargetUrlInput.hidden = true;
  els.btnFleetTargetUrl.hidden = false;
  els.fleetTargetUrlControl?.classList.remove('is-editing');
  syncPinButtonState();
  syncTargetUrlRoutePreset();
  syncFleetTargetUrlUi();
  if (restoreFocus) {
    els.btnFleetTargetUrl.focus();
  }
}

function initUrlControls() {
  const initialUrl =
    state.urlHistory[0] || state.pinnedUrls[0] || DEFAULT_TARGET_URL;
  if (els.targetUrlInput) {
    els.targetUrlInput.value = initialUrl;
  }
  renderUrlPresetSelect();
  syncFleetTargetUrlUi();
}

function applyInspectionToDevice(serial, res) {
  const dev = state.devices.find((d) => d.serial === serial);
  if (!dev || !res) return;
  if (res.cached === false) {
    if (Array.isArray(res.qa_issues) && res.qa_issues.length > 0) {
      dev.qa_issues = res.qa_issues;
    }
    return;
  }
  dev.qa_issues = Array.isArray(res.qa_issues) ? res.qa_issues : [];
  dev.console_errors = (res.console_logs || []).filter((c) => c.level === 'error').length;
  dev.network_errors = (res.network_logs || []).filter((n) => Number(n.status) >= 400).length;
  dev.scroll_percent = res.scroll_percent ?? dev.scroll_percent ?? 0;
  dev.current_url = res.url || dev.current_url;
  if (res.black_screen_detected) {
    dev.status = 'hitl_required';
  } else if (dev.console_errors > 0 && dev.status !== 'running') {
    dev.status = 'error';
  } else if (dev.status === 'error' && dev.console_errors === 0) {
    dev.status = 'idle';
  }
}

async function ensureInspection(serial, { force = false, cacheOnly = true } = {}) {
  if (!serial) return null;
  const url = getActiveTargetUrl(serial);

  if (!force && state.inspections[serial] && state.inspectHydratedUrl[serial] === url) {
    return state.inspections[serial];
  }

  const existing = state.inspectInFlight[serial];
  if (!force && existing && existing.url === url && existing.cacheOnly === cacheOnly) {
    return existing.promise;
  }

  const seq = (state.inspectSeq[serial] || 0) + 1;
  state.inspectSeq[serial] = seq;

  const promise = (async () => {
    try {
      const qs = new URLSearchParams({ url });
      if (cacheOnly) {
        qs.set('cache_only', '1');
      }
      const res = await apiGet(`/api/devices/${encodeURIComponent(serial)}/inspect?${qs.toString()}`);
      if (state.inspectSeq[serial] !== seq) {
        return null;
      }
      state.inspections[serial] = res;
      state.inspectHydratedUrl[serial] = res.cached === false ? url : res.url || url;
      applyInspectionToDevice(serial, res);

      renderSummary();
      if (state.view === 'grid') renderGrid();
      else renderCompare();
      if (state.selectedSerial === serial) {
        renderInspector();
      }
      return res;
    } catch {
      if (
        state.inspectSeq[serial] === seq &&
        state.selectedSerial === serial &&
        (state.activeTab === 'console-net' || state.openAccordions['console-net'])
      ) {
        renderInspector();
      }
      return null;
    } finally {
      if (state.inspectInFlight[serial]?.seq === seq) {
        delete state.inspectInFlight[serial];
      }
    }
  })();

  state.inspectInFlight[serial] = { url, cacheOnly, seq, promise };
  if (
    state.selectedSerial === serial &&
    (state.activeTab === 'console-net' || state.openAccordions['console-net']) &&
    !state.inspections[serial]
  ) {
    renderInspector();
  }
  return promise;
}

async function reverifyDevice(dev) {
  if (!dev || state.reverifyInFlight[dev.serial]) return;
  const url = getActiveTargetUrl(dev.serial);
  state.reverifyInFlight[dev.serial] = true;
  renderInspector();
  showToast(`${dev.name} をキャッシュクリアして再検証中...`, 'info');
  try {
    refreshScheduler.localQaSyncInFlight += 1;
    let syncResults;
    let visualMap;
    try {
      syncResults = await apiPost('/api/qa/sync', {
        url,
        serials: [dev.serial],
        clear_cache: true,
      });
      visualMap = await apiPost('/api/qa/visual', {
        url,
        serials: [dev.serial],
      });
      const latestIssues = visualMap?.[dev.serial] || [];
      const syncItem = Array.isArray(syncResults) ? syncResults[0] : null;
      recordUrlHistory(url);
      if (syncItem) {
        syncItem.qa_issues = latestIssues;
        state.inspectSeq[dev.serial] = (state.inspectSeq[dev.serial] || 0) + 1;
        state.inspections[dev.serial] = syncItem;
        state.inspectHydratedUrl[dev.serial] = syncItem.url || url;
        refreshScheduler.lastLocalInspectHydrateAt[dev.serial] = Date.now();
        if (dev.serial === state.selectedSerial) {
          refreshScheduler.forceInspectSelected = false;
        }
        applyInspectionToDevice(dev.serial, syncItem);
      }
      if (
        state.highlightedIssueId &&
        !latestIssues.some((issue) => issue.id === state.highlightedIssueId)
      ) {
        state.highlightedIssueId = null;
      }
      const now = Date.now();
      refreshScheduler.lastLocalQaSyncAt = now;
      refreshScheduler.lastLocalQaVisualAt = now;
      clearPreviewEtags([dev.serial]);
      await scheduleRefresh({ shotSerials: [dev.serial], immediate: true });
      const issueSummary =
        latestIssues.length === 0
          ? 'Visual QA 崩れなし'
          : `${latestIssues.length}件のVisual QA項目を検知`;
      showToast(`${dev.name} の再検証完了 (${issueSummary})`, latestIssues.length === 0 ? 'pass' : 'warn');
    } finally {
      refreshScheduler.localQaSyncInFlight = Math.max(0, refreshScheduler.localQaSyncInFlight - 1);
    }
  } catch (err) {
    showToast(`${dev.name} の再検証失敗: ${err.message}`, 'fail');
  } finally {
    delete state.reverifyInFlight[dev.serial];
    renderInspector();
  }
}

function getPreviewSrc(serial) {
  return state.previewObjectUrls[serial] || '';
}

function clearPreviewEtags(serials = null) {
  const targets = serials
    ? [...new Set(serials.filter(Boolean))]
    : [
        ...new Set([
          ...Object.keys(state.previewEtags),
          ...Object.keys(state.previewInFlight),
          ...Object.keys(state.previewSeq),
          ...state.devices.map((d) => d.serial).filter(Boolean),
        ]),
      ];
  if (!serials) {
    state.previewEtags = {};
  }
  for (const serial of targets) {
    delete state.previewEtags[serial];
    state.previewSeq[serial] = (state.previewSeq[serial] || 0) + 1;
    delete state.previewInFlight[serial];
  }
}

const visibleGridSerials = new Set();
let gridVisibilityObserver = null;
let gridVisibilityObserverReady = false;
const observedGridCards = new Set();

function ensureGridVisibilityObserver() {
  if (gridVisibilityObserver || typeof IntersectionObserver === 'undefined') {
    return gridVisibilityObserver;
  }
  gridVisibilityObserver = new IntersectionObserver(
    (entries) => {
      gridVisibilityObserverReady = true;
      const newlyVisibleSerials = [];
      for (const entry of entries) {
        const serial = entry.target?.getAttribute?.('data-serial');
        if (!serial) continue;
        const wasVisible = visibleGridSerials.has(serial);
        if (entry.isIntersecting) {
          visibleGridSerials.add(serial);
          if (
            !wasVisible &&
            (state.liveMonitorEnabled || !state.previewObjectUrls[serial]) &&
            state.view === 'grid' &&
            !isBlockingModalOpen() &&
            !document.hidden &&
            !crossViewCoordinator.isGridSuspended()
          ) {
            newlyVisibleSerials.push(serial);
          }
        } else {
          visibleGridSerials.delete(serial);
        }
      }
      if (newlyVisibleSerials.length > 0) {
        previewRequestPool.enqueueMany(newlyVisibleSerials, { scheduled: true });
      }
    },
    { root: null, threshold: 0.01 }
  );
  return gridVisibilityObserver;
}

function syncGridCardVisibilityObserver({ reset = false } = {}) {
  const observer = ensureGridVisibilityObserver();
  const cards = els.gridView
    ? Array.from(els.gridView.querySelectorAll('.device-card[data-serial]'))
    : [];

  if (!observer || cards.length === 0) {
    if (observer) {
      observer.disconnect();
    }
    observedGridCards.clear();
    visibleGridSerials.clear();
    gridVisibilityObserverReady = false;
    return;
  }

  const activeSerialSet = new Set(
    cards.map((card) => card.getAttribute('data-serial')).filter(Boolean)
  );

  if (reset) {
    observer.disconnect();
    observedGridCards.clear();
  } else {
    const activeCardSet = new Set(cards);
    for (const card of Array.from(observedGridCards)) {
      if (!card.isConnected || !activeCardSet.has(card)) {
        observer.unobserve(card);
        observedGridCards.delete(card);
      }
    }
  }

  for (const serial of Array.from(visibleGridSerials)) {
    if (!activeSerialSet.has(serial)) {
      visibleGridSerials.delete(serial);
    }
  }

  for (const card of cards) {
    if (!observedGridCards.has(card)) {
      observer.observe(card);
      observedGridCards.add(card);
    }
  }
}

function getGridVisibleSerialsFallback() {
  const allSerials = state.devices.map((d) => d.serial);
  const grid = els.gridView;
  if (!grid || grid.hidden) {
    return [];
  }
  const gridRect = grid.getBoundingClientRect();
  if (gridRect.width <= 0 || gridRect.height <= 0) {
    return [];
  }
  const viewportW = window.innerWidth || document.documentElement.clientWidth || 0;
  const viewportH = window.innerHeight || document.documentElement.clientHeight || 0;
  const clipLeft = Math.max(0, gridRect.left);
  const clipTop = Math.max(0, gridRect.top);
  const clipRight = viewportW > 0 ? Math.min(viewportW, gridRect.right) : gridRect.right;
  const clipBottom = viewportH > 0 ? Math.min(viewportH, gridRect.bottom) : gridRect.bottom;
  if (clipRight <= clipLeft || clipBottom <= clipTop) {
    return [];
  }

  const cards = grid.querySelectorAll('.device-card[data-serial]');
  if (!cards.length) {
    return [];
  }
  const visibleSet = new Set();
  for (const card of cards) {
    const serial = card.getAttribute('data-serial');
    if (!serial) continue;
    const rect = card.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    const interW = Math.min(rect.right, clipRight) - Math.max(rect.left, clipLeft);
    const interH = Math.min(rect.bottom, clipBottom) - Math.max(rect.top, clipTop);
    if (interW > 0 && interH > 0) {
      const ratio = (interW * interH) / (rect.width * rect.height);
      if (ratio >= 0.01) {
        visibleSet.add(serial);
      }
    }
  }
  return allSerials.filter((serial) => visibleSet.has(serial));
}

function getVisiblePreviewSerials() {
  const includeInspectorTouch =
    Boolean(state.openAccordions['live-touch']) &&
    !state.drawerCollapsed &&
    Boolean(state.selectedSerial);

  if (state.view === 'compare') {
    const visible = new Set(state.compareSerials.filter(Boolean));
    if (includeInspectorTouch) {
      visible.add(state.selectedSerial);
    }
    return [...visible];
  }

  let gridSerials;
  if (typeof IntersectionObserver !== 'undefined' && gridVisibilityObserverReady) {
    gridSerials = state.devices
      .map((d) => d.serial)
      .filter((serial) => visibleGridSerials.has(serial));
  } else {
    gridSerials = getGridVisibleSerialsFallback();
  }

  if (includeInspectorTouch && !gridSerials.includes(state.selectedSerial)) {
    gridSerials = [...gridSerials, state.selectedSerial];
  }
  return gridSerials;
}

function applyPreviewUrlToDom(serial, objectUrl) {
  const imgs = document.querySelectorAll(
    `img[data-preview-serial="${CSS.escape(serial)}"]`
  );
  for (const img of imgs) {
    if (img.src !== objectUrl) {
      img.src = objectUrl;
      const frame = img.closest('.preview-frame, .compare-shot-wrap');
      if (frame) {
        syncPreviewOverlayForFrame(frame);
      }
    }
  }
}

function syncPreviewOverlayForFrame(frame) {
  if (!frame) return;
  const img = frame.querySelector('img[data-preview-serial]');
  const overlay = frame.querySelector('.preview-overlay-layer');
  if (!img || !overlay) return;

  const containerW = frame.clientWidth;
  const containerH = frame.clientHeight;
  if (containerW <= 0 || containerH <= 0) return;

  const natW = img.naturalWidth || Number(img.getAttribute('data-device-width')) || 0;
  const natH = img.naturalHeight || Number(img.getAttribute('data-device-height')) || 0;
  let renderedW;
  let renderedH;
  let offsetX;
  let offsetY;

  if (natW <= 0 || natH <= 0) {
    offsetX = 0;
    offsetY = 0;
    renderedW = containerW;
    renderedH = containerH;
  } else {
    const containerAspect = containerW / containerH;
    const imageAspect = natW / natH;
    if (imageAspect > containerAspect) {
      renderedW = containerW;
      renderedH = containerW / imageAspect;
      offsetX = 0;
      offsetY = (containerH - renderedH) / 2;
    } else {
      renderedH = containerH;
      renderedW = containerH * imageAspect;
      offsetX = (containerW - renderedW) / 2;
      offsetY = 0;
    }
  }

  const boundsKey = `${offsetX}|${offsetY}|${renderedW}|${renderedH}`;
  if (overlay.dataset.overlayBounds !== boundsKey) {
    overlay.dataset.overlayBounds = boundsKey;
    overlay.style.left = `${offsetX}px`;
    overlay.style.top = `${offsetY}px`;
    overlay.style.width = `${renderedW}px`;
    overlay.style.height = `${renderedH}px`;
  }

  const tapOverlay = frame.querySelector('.card-tap-overlay');
  if (tapOverlay && tapOverlay.dataset.overlayBounds !== boundsKey) {
    tapOverlay.dataset.overlayBounds = boundsKey;
    tapOverlay.style.left = `${offsetX}px`;
    tapOverlay.style.top = `${offsetY}px`;
    tapOverlay.style.width = `${renderedW}px`;
    tapOverlay.style.height = `${renderedH}px`;
  }
}

function syncPreviewOverlayBounds(root = document) {
  const frames = root.querySelectorAll('.preview-frame, .compare-shot-wrap');
  for (const frame of frames) {
    syncPreviewOverlayForFrame(frame);
  }
}

function patchPreviewImageSrc(container, shotUrl) {
  const img = container?.querySelector('img[data-preview-serial]') || null;
  if (img && shotUrl && img.src !== shotUrl) img.src = shotUrl;
  return img;
}

function patchPreviewFrameState(container, options) {
  const { width, height, alt, bboxesHtml, bboxCache, cacheKey, frameSelector } = options;
  const img = options.img !== undefined ? options.img : container?.querySelector('img[data-preview-serial]') || null;
  let dimsChanged = false;
  if (img) {
    const nextW = String(width || 0);
    const nextH = String(height || 0);
    if (img.getAttribute('data-device-width') !== nextW) {
      img.setAttribute('data-device-width', nextW);
      dimsChanged = true;
    }
    if (img.getAttribute('data-device-height') !== nextH) {
      img.setAttribute('data-device-height', nextH);
      dimsChanged = true;
    }
    if (alt !== undefined && img.alt !== alt) img.alt = alt;
  }
  if (bboxCache && bboxCache[cacheKey] !== bboxesHtml) {
    const overlay = container?.querySelector('.preview-overlay-layer');
    if (overlay) overlay.innerHTML = bboxesHtml;
    bboxCache[cacheKey] = bboxesHtml;
    dimsChanged = true;
  }
  if (dimsChanged && frameSelector) {
    syncPreviewOverlayForFrame(container?.querySelector(frameSelector));
  }
}

function patchStatusDot(container, st, selector = '.status-dot') {
  if (!container || !st) return;
  const statusEl = container.querySelector(selector);
  if (!statusEl) return;
  const nextCls = `status-dot mono ${st.cls}`;
  if (statusEl.className !== nextCls) statusEl.className = nextCls;
  if (statusEl.textContent !== st.label) statusEl.textContent = st.label;
}

function schedulePreviewOverlaySync(root = document) {
  syncPreviewOverlayBounds(root);
  requestAnimationFrame(() => syncPreviewOverlayBounds(root));
}

let previewOverlayResizeObserver = null;
function ensurePreviewOverlayObserver() {
  if (previewOverlayResizeObserver || typeof ResizeObserver === 'undefined') return;
  previewOverlayResizeObserver = new ResizeObserver(() => {
    syncPreviewOverlayBounds();
  });
  if (els.gridView) {
    previewOverlayResizeObserver.observe(els.gridView);
  }
  if (els.compareSlots) {
    previewOverlayResizeObserver.observe(els.compareSlots);
  }
}

let lastStickyTopOffset = null;
let lastCockpitHeaderHeight = null;
let stickyTopOffsetRafId = null;

function syncStickyTopOffset() {
  const topBar = els.topBar || document.querySelector('.top-bar');
  if (!topBar) return;
  const shell = document.getElementById('commandChromeShell');
  const topBarStyle = window.getComputedStyle(topBar);
  const anchor = topBarStyle.display === 'contents' && shell ? shell : topBar;
  const anchorHeight = Math.ceil(anchor.getBoundingClientRect().height);
  let chromeHeight = anchorHeight;
  if (anchor === topBar) {
    for (const bar of document.querySelectorAll('.mode-bar')) {
      if (!bar.hidden && window.getComputedStyle(bar).display !== 'none') {
        chromeHeight += Math.ceil(bar.getBoundingClientRect().height);
      }
    }
  }
  const chromeHeightPx = `${chromeHeight}px`;
  if (chromeHeightPx !== lastCockpitHeaderHeight) {
    lastCockpitHeaderHeight = chromeHeightPx;
    document.documentElement.style.setProperty('--cockpit-header-h', chromeHeightPx);
  }
  const isSticky = window.getComputedStyle(anchor).position === 'sticky';
  const offset = isSticky ? `${anchorHeight + 8}px` : '0px';
  if (offset === lastStickyTopOffset) return;
  lastStickyTopOffset = offset;
  document.documentElement.style.setProperty('--sticky-top-offset', offset);
}

function scheduleStickyTopOffsetSync() {
  if (typeof window.requestAnimationFrame !== 'function') {
    syncStickyTopOffset();
    return;
  }
  if (stickyTopOffsetRafId !== null) return;
  stickyTopOffsetRafId = window.requestAnimationFrame(() => {
    stickyTopOffsetRafId = null;
    syncStickyTopOffset();
  });
}

let stickyTopOffsetResizeObserver = null;
let stickyTopOffsetResizeBound = false;
function ensureStickyTopOffsetObserver() {
  const topBar = els.topBar || document.querySelector('.top-bar');
  if (!topBar) return;
  syncStickyTopOffset();
  if (!stickyTopOffsetResizeBound) {
    stickyTopOffsetResizeBound = true;
    window.addEventListener('resize', scheduleStickyTopOffsetSync, { passive: true });
  }
  if (stickyTopOffsetResizeObserver || typeof ResizeObserver === 'undefined') return;
  stickyTopOffsetResizeObserver = new ResizeObserver(() => {
    scheduleStickyTopOffsetSync();
  });
  stickyTopOffsetResizeObserver.observe(topBar);
  for (const bar of document.querySelectorAll('.mode-bar')) {
    stickyTopOffsetResizeObserver.observe(bar);
  }
}

function isActiveDeviceSerial(serial) {
  return Boolean(serial) && state.devices.some((d) => d.serial === serial);
}

function isPreviewBackedOff(serial, now = Date.now()) {
  const deadline = state.previewBackoffUntil[serial];
  return Boolean(deadline && now < deadline);
}

function recordPreviewFailure(serial, now = Date.now()) {
  if (!serial || !isActiveDeviceSerial(serial)) return;
  const failures = (state.previewFailures[serial] || 0) + 1;
  state.previewFailures[serial] = failures;
  const delayMs = Math.min(
    PREVIEW_BACKOFF_MAX_MS,
    PREVIEW_BACKOFF_BASE_MS * Math.pow(2, failures - 1)
  );
  state.previewBackoffUntil[serial] = now + delayMs;
}

const IMAGE_VIEWER_MIN_SCALE = 1.0;
const IMAGE_VIEWER_MAX_SCALE = 6.0;
const imageViewerState = {
  open: false,
  serial: null,
  url: '',
  needsRevoke: false,
  scale: 1.0,
  tx: 0,
  ty: 0,
  pointers: new Map(),
  panStart: null,
  pinchStart: null,
  lastTapAt: 0,
  triggerEl: null,
};

function revokePreviewUrlSafely(url) {
  if (!url) return;
  if (imageViewerState.open && imageViewerState.url === url) {
    imageViewerState.needsRevoke = true;
    return;
  }
  URL.revokeObjectURL(url);
}

function clampImageViewerTransform(scale, tx, ty) {
  const nextScale = Math.max(IMAGE_VIEWER_MIN_SCALE, Math.min(IMAGE_VIEWER_MAX_SCALE, scale));
  if (nextScale <= 1.001) {
    return { scale: 1.0, tx: 0, ty: 0 };
  }
  const maxX = Math.max(0, (window.innerWidth || 1280) * (nextScale - 1) * 0.6);
  const maxY = Math.max(0, (window.innerHeight || 720) * (nextScale - 1) * 0.6);
  return {
    scale: nextScale,
    tx: Math.max(-maxX, Math.min(maxX, tx)),
    ty: Math.max(-maxY, Math.min(maxY, ty)),
  };
}

function applyImageViewerTransform() {
  const { scale, tx, ty } = imageViewerState;
  const img = els.imageViewerImg;
  const viewer = els.imageViewer;
  if (img) {
    img.style.transform = `translate(${tx}px, ${ty}px) scale(${scale})`;
    img.classList.toggle('is-zoomed', scale > 1.01);
  }
  if (viewer) {
    viewer.setAttribute('data-scale', scale.toFixed(2));
    viewer.setAttribute('data-tx', String(Math.round(tx)));
    viewer.setAttribute('data-ty', String(Math.round(ty)));
  }
}

function resetImageViewerTransform() {
  imageViewerState.scale = 1.0;
  imageViewerState.tx = 0;
  imageViewerState.ty = 0;
  applyImageViewerTransform();
}

function openImageViewer(serial, triggerEl = null) {
  if (!serial || !els.imageViewer || !els.imageViewerImg) return;
  let url = state.previewObjectUrls[serial] || '';
  if (!url) {
    const cardImg = els.gridView?.querySelector(
      `.device-card[data-serial="${CSS.escape(serial)}"] img[data-preview-serial]`
    );
    url = cardImg?.currentSrc || cardImg?.getAttribute('src') || '';
  }
  if (!url) {
    showToast('表示中のプレビュー画像がありません', 'warn');
    return;
  }
  if (imageViewerState.open) {
    closeImageViewer({ restoreFocus: false });
  }
  imageViewerState.open = true;
  imageViewerState.serial = serial;
  imageViewerState.url = url;
  imageViewerState.needsRevoke = false;
  imageViewerState.pointers.clear();
  imageViewerState.panStart = null;
  imageViewerState.pinchStart = null;
  imageViewerState.triggerEl = triggerEl instanceof HTMLElement ? triggerEl : null;

  resetImageViewerTransform();
  const dev = state.devices.find((d) => d.serial === serial);
  els.imageViewerImg.alt = `${dev?.name || serial} 拡大プレビュー`;
  els.imageViewerImg.src = url;
  els.imageViewer.hidden = false;
  els.btnCloseImageViewer?.focus();
}

function closeImageViewer({ restoreFocus = true } = {}) {
  if (!imageViewerState.open) return;
  const prevUrl = imageViewerState.url;
  const prevSerial = imageViewerState.serial;
  const needsRevoke = imageViewerState.needsRevoke;
  const prevTrigger = imageViewerState.triggerEl;

  imageViewerState.open = false;
  imageViewerState.serial = null;
  imageViewerState.url = '';
  imageViewerState.needsRevoke = false;
  imageViewerState.pointers.clear();
  imageViewerState.panStart = null;
  imageViewerState.pinchStart = null;
  imageViewerState.triggerEl = null;

  if (els.imageViewerImg) {
    els.imageViewerImg.classList.remove('is-zoomed', 'is-panning');
    els.imageViewerImg.style.transform = '';
    els.imageViewerImg.removeAttribute('src');
  }
  if (els.imageViewer) {
    els.imageViewer.hidden = true;
    els.imageViewer.removeAttribute('data-scale');
    els.imageViewer.removeAttribute('data-tx');
    els.imageViewer.removeAttribute('data-ty');
  }
  if (needsRevoke && prevUrl && prevUrl !== state.previewObjectUrls[prevSerial]) {
    URL.revokeObjectURL(prevUrl);
  }
  if (restoreFocus && prevTrigger && prevTrigger.isConnected) {
    prevTrigger.focus();
  }
}

function revokePreviewObjectUrlLater(prevUrl) {
  setTimeout(() => revokePreviewUrlSafely(prevUrl), 250);
}

function resetPreviewBackoff(serial) {
  if (!serial) return;
  delete state.previewFailures[serial];
  delete state.previewBackoffUntil[serial];
}

const previewRequestPool = (() => {
  const maxConcurrency = PREVIEW_POOL_CONCURRENCY;
  let activeCount = 0;
  const queue = [];
  const queuedBySerial = new Map();
  const activeControllers = new Set();

  function drainQueue() {
    while (activeCount < maxConcurrency && queue.length > 0) {
      const entry = queue.shift();
      if (!entry) break;
      if (queuedBySerial.get(entry.serial) === entry) {
        queuedBySerial.delete(entry.serial);
      }

      if (
        crossViewCoordinator.isGridSuspended() ||
        (entry.scheduled &&
          (isBlockingModalOpen() || state.auditGenerationInFlight || document.hidden)) ||
        !isActiveDeviceSerial(entry.serial) ||
        state.previewSeq[entry.serial] !== entry.seq ||
        (entry.scheduled && !entry.fresh && isPreviewBackedOff(entry.serial))
      ) {
        entry.resolve(null);
        continue;
      }

      activeCount += 1;
      executePreviewFrame(entry.serial, {
        maxEdge: entry.maxEdge,
        fresh: entry.fresh,
        timeoutMs: entry.timeoutMs,
        seq: entry.seq,
      })
        .then(
          (result) => entry.resolve(result),
          () => entry.resolve(null)
        )
        .finally(() => {
          activeCount = Math.max(0, activeCount - 1);
          drainQueue();
        });
    }
  }

  function enqueue(
    serial,
    {
      maxEdge = 480,
      fresh = false,
      scheduled = false,
      timeoutMs = PREVIEW_REQUEST_TIMEOUT_MS,
    } = {}
  ) {
    if (!serial) return Promise.resolve(null);
    if (crossViewCoordinator.isGridSuspended()) return Promise.resolve(null);
    const gridSignal = crossViewCoordinator.getGridSignal();
    if (gridSignal?.aborted) return Promise.resolve(null);
    if (
      scheduled &&
      (isBlockingModalOpen() || state.auditGenerationInFlight || document.hidden)
    ) {
      return Promise.resolve(null);
    }

    if (fresh) {
      resetPreviewBackoff(serial);
    } else if (scheduled && isPreviewBackedOff(serial)) {
      return Promise.resolve(null);
    }

    if (!fresh && state.previewInFlight[serial]) {
      return state.previewInFlight[serial];
    }

    const existing = queuedBySerial.get(serial);
    if (existing) {
      if (existing.seq !== state.previewSeq[serial]) {
        queuedBySerial.delete(serial);
      } else {
        if (fresh) {
          existing.fresh = true;
          existing.scheduled = false;
          existing.maxEdge = maxEdge;
          existing.timeoutMs = timeoutMs;
          const seq = (state.previewSeq[serial] || 0) + 1;
          state.previewSeq[serial] = seq;
          existing.seq = seq;
        }
        return existing.promise;
      }
    }

    const seq = (state.previewSeq[serial] || 0) + 1;
    state.previewSeq[serial] = seq;

    let resolveEntry;
    const promise = new Promise((resolve) => {
      resolveEntry = resolve;
    });
    const entry = {
      serial,
      maxEdge,
      fresh,
      scheduled,
      timeoutMs,
      seq,
      promise,
      resolve: resolveEntry,
    };
    queuedBySerial.set(serial, entry);
    queue.push(entry);
    drainQueue();
    return promise;
  }

  function enqueueMany(serials, options = {}) {
    if (!Array.isArray(serials) || serials.length === 0) {
      return Promise.resolve([]);
    }
    const uniqueSerials = [...new Set(serials.filter(Boolean))];
    if (uniqueSerials.length === 0) {
      return Promise.resolve([]);
    }
    return Promise.allSettled(uniqueSerials.map((serial) => enqueue(serial, options)));
  }

  function abortAll() {
    while (queue.length > 0) {
      const entry = queue.shift();
      if (entry) {
        if (queuedBySerial.get(entry.serial) === entry) {
          queuedBySerial.delete(entry.serial);
        }
        entry.resolve(null);
      }
    }
    queuedBySerial.clear();

    for (const controller of Array.from(activeControllers)) {
      if (!controller.signal.aborted) {
        controller.abort();
      }
    }
  }

  return {
    enqueue,
    enqueueMany,
    abortAll,
    registerController(controller) {
      activeControllers.add(controller);
    },
    unregisterController(controller) {
      activeControllers.delete(controller);
    },
  };
})();

function enqueueMissingPreviews(serialsOrGetter) {
  if (crossViewCoordinator.isGridSuspended()) return;
  const serials = typeof serialsOrGetter === 'function' ? serialsOrGetter() : serialsOrGetter;
  if (!Array.isArray(serials) || serials.length === 0) return;
  const missingSerials = serials.filter((serial) => serial && !state.previewObjectUrls[serial]);
  if (missingSerials.length > 0) {
    previewRequestPool.enqueueMany(missingSerials, { scheduled: true });
  }
}

async function executePreviewFrame(
  serial,
  { maxEdge = 480, fresh = false, timeoutMs = PREVIEW_REQUEST_TIMEOUT_MS, seq = 0 } = {}
) {
  if (!serial) return null;
  if (crossViewCoordinator.isGridSuspended()) return null;
  const gridSignal = crossViewCoordinator.getGridSignal();
  if (gridSignal?.aborted) return null;

  const effectiveSeq = seq || (state.previewSeq[serial] || 0) + 1;
  if (!seq) {
    state.previewSeq[serial] = effectiveSeq;
  }

  const requestController = new AbortController();
  const isStaleRequest = () =>
    requestController.signal.aborted ||
    gridSignal?.aborted ||
    state.previewSeq[serial] !== effectiveSeq ||
    !isActiveDeviceSerial(serial);
  let timedOut = false;
  let timeoutId = null;

  const onGridAbort = () => {
    if (!requestController.signal.aborted) {
      requestController.abort();
    }
  };
  gridSignal?.addEventListener('abort', onGridAbort, { once: true });
  previewRequestPool.registerController(requestController);

  if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
    timeoutId = setTimeout(() => {
      timedOut = true;
      if (!requestController.signal.aborted) {
        requestController.abort();
      }
    }, timeoutMs);
  }

  const task = (async () => {
    try {
      const qs = new URLSearchParams({
        max_edge: String(maxEdge),
        format: 'webp',
      });
      const headers = {};
      const cachedMeta = state.previewEtags[serial];
      if (fresh) {
        qs.set('fresh', '1');
        qs.set('t', String(Date.now()));
      } else if (
        cachedMeta &&
        cachedMeta.etag &&
        cachedMeta.maxEdge === maxEdge &&
        state.previewObjectUrls[serial]
      ) {
        headers['If-None-Match'] = cachedMeta.etag;
      }

      const res = await fetch(
        `/api/devices/${encodeURIComponent(serial)}/screenshot?${qs.toString()}`,
        { headers, signal: requestController.signal }
      );
      if (isStaleRequest()) {
        return null;
      }
      if (res.status === 304) {
        resetPreviewBackoff(serial);
        return state.previewObjectUrls[serial] || null;
      }
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const nextEtag = res.headers.get('ETag') || '';
      const blob = await res.blob();
      if (isStaleRequest()) {
        return null;
      }
      const nextUrl = URL.createObjectURL(blob);

      // Decode off-screen before swapping so visible frames never flash black
      const probe = new Image();
      probe.src = nextUrl;
      if (typeof probe.decode === 'function') {
        try {
          await probe.decode();
        } catch {
          URL.revokeObjectURL(nextUrl);
          return null;
        }
      }

      if (isStaleRequest()) {
        URL.revokeObjectURL(nextUrl);
        return null;
      }

      resetPreviewBackoff(serial);
      if (nextEtag) {
        state.previewEtags[serial] = { etag: nextEtag, maxEdge };
      } else {
        delete state.previewEtags[serial];
      }

      const prevUrl = state.previewObjectUrls[serial];
      state.previewObjectUrls[serial] = nextUrl;
      state.previewMimeTypes[serial] = blob.type || '';
      applyPreviewUrlToDom(serial, nextUrl);
      computeOverviewFrameDiff(serial, probe);
      if (prevUrl && prevUrl !== nextUrl) {
        revokePreviewObjectUrlLater(prevUrl);
      }
      return nextUrl;
    } catch (err) {
      if (timedOut) {
        recordPreviewFailure(serial);
        return null;
      }
      if (
        crossViewCoordinator.isAbortError(err) ||
        gridSignal?.aborted ||
        requestController.signal.aborted ||
        state.previewSeq[serial] !== effectiveSeq
      ) {
        return null;
      }
      recordPreviewFailure(serial);
      return null;
    } finally {
      if (timeoutId !== null) {
        clearTimeout(timeoutId);
      }
      gridSignal?.removeEventListener('abort', onGridAbort);
      previewRequestPool.unregisterController(requestController);
      if (state.previewInFlight[serial] === task) {
        delete state.previewInFlight[serial];
      }
    }
  })();

  state.previewInFlight[serial] = task;
  return task;
}

async function loadPreviewFrame(
  serial,
  {
    maxEdge = 480,
    fresh = false,
    scheduled = false,
    timeoutMs = PREVIEW_REQUEST_TIMEOUT_MS,
  } = {}
) {
  return previewRequestPool.enqueue(serial, { maxEdge, fresh, scheduled, timeoutMs });
}

async function refreshDevicePreview(
  serial,
  { buttonEl = null, maxEdge = 480, showFeedback = false, deviceName = '' } = {}
) {
  if (!serial || !isActiveDeviceSerial(serial)) return null;
  if (buttonEl instanceof HTMLButtonElement) {
    buttonEl.disabled = true;
    buttonEl.setAttribute('aria-busy', 'true');
  }
  try {
    clearPreviewEtags([serial]);
    const nextUrl = await loadPreviewFrame(serial, { maxEdge, fresh: true });
    if (showFeedback && nextUrl) {
      const label = deviceName || serial;
      showToast(`${label} のプレビューを更新しました`, 'info');
    } else if (showFeedback && !crossViewCoordinator.isGridSuspended()) {
      const label = deviceName || serial;
      showToast(`${label} のプレビュー更新に失敗しました`, 'warn');
    }
    return nextUrl;
  } finally {
    if (buttonEl instanceof HTMLButtonElement) {
      buttonEl.disabled = false;
      buttonEl.removeAttribute('aria-busy');
    }
  }
}

function getEmbedBaseUrl() {
  if (state.scrcpyEmbedBaseUrl) {
    return state.scrcpyEmbedBaseUrl.replace(/\/+$/, '');
  }
  return `https://${location.hostname}:8450`;
}

function getEmbedOrigin() {
  try {
    const parsed = new URL(getEmbedBaseUrl(), location.href);
    return parsed.origin && parsed.origin !== 'null' ? parsed.origin : '';
  } catch {
    return '';
  }
}

function isTrustedLiveTouchMessage(event) {
  const iframeWindow = els.liveTouchIframe?.contentWindow;
  if (!iframeWindow || event.source !== iframeWindow) {
    return false;
  }
  const expectedOrigin = getEmbedOrigin();
  if (!expectedOrigin) {
    return false;
  }
  return event.origin === expectedOrigin;
}

function getLiveTouchDevice() {
  if (!state.liveTouchSerial) return null;
  return state.devices.find((d) => d.serial === state.liveTouchSerial) || null;
}

function buildLiveTouchEmbedUrl(dev, { nativeBar = false } = {}) {
  const base = getEmbedBaseUrl();
  const isHttpsEmbed = base.startsWith('https://');
  const deviceKind =
    dev?.device_kind === 'tablet' || dev?.form_factor === 'tablet' ? 'tablet' : 'phone';
  const params = new URLSearchParams({
    device: dev.serial,
    audio: 'false',
    deviceKind,
  });
  if (isHttpsEmbed) {
    params.set('secure', 'true');
  }
  if (!nativeBar) {
    params.set('toolbar', '0');
  }
  return `${base}/embed.html?${params.toString()}`;
}

function parsePositiveDimension(value) {
  const num = Number(value);
  return Number.isFinite(num) && num > 0 ? num : 0;
}

function getDeviceFormFactor(dev) {
  return dev?.device_kind === 'tablet' || dev?.form_factor === 'tablet' ? 'tablet' : 'phone';
}

function getDeviceDefaultOrientation(dev) {
  const rawW = parsePositiveDimension(dev?.viewport_width) || parsePositiveDimension(dev?.width);
  const rawH = parsePositiveDimension(dev?.viewport_height) || parsePositiveDimension(dev?.height);
  if (rawW > 0 && rawH > 0) {
    return rawW > rawH ? 'landscape' : 'portrait';
  }
  return getDeviceFormFactor(dev) === 'tablet' ? 'landscape' : 'portrait';
}

function getDeviceAspectRatio(dev, orientation = null, streamDimensions = null) {
  if (
    streamDimensions &&
    Number.isFinite(streamDimensions.width) &&
    Number.isFinite(streamDimensions.height) &&
    streamDimensions.width > 0 &&
    streamDimensions.height > 0
  ) {
    return streamDimensions.width / streamDimensions.height;
  }
  const deviceKind = getDeviceFormFactor(dev);
  const rawW = parsePositiveDimension(dev?.viewport_width) || parsePositiveDimension(dev?.width);
  const rawH = parsePositiveDimension(dev?.viewport_height) || parsePositiveDimension(dev?.height);
  const baseRatio =
    rawW > 0 && rawH > 0 ? rawW / rawH : deviceKind === 'tablet' ? 4 / 3 : 9 / 19.5;
  const targetOrientation = orientation || getDeviceDefaultOrientation(dev);
  if (targetOrientation === 'landscape') {
    return baseRatio >= 1 ? baseRatio : 1 / baseRatio;
  }
  return baseRatio <= 1 ? baseRatio : 1 / baseRatio;
}

function computeLiveTouchModalWidth(
  dev,
  { nativeBar = false, orientation = null, streamDimensions = null } = {}
) {
  const FALLBACK_HEADER_HEIGHT = 52;
  const FALLBACK_HTTPS_NOTICE_HEIGHT = 48;
  const DEFAULT_TOOLBAR_WIDTH = 48;
  const NATIVE_BAR_WIDTH = 60;
  // 2px modal border (1px left + 1px right); stage flex gap is 0
  const BORDER_AND_GAP_SLACK = 2;
  // ws-scrcpy-web renders an internal status bar inside the Android iframe
  const SCRCPY_STATUS_BAR_HEIGHT = 32;
  const MIN_MODAL_WIDTH = 260;

  const aspectRatio = getDeviceAspectRatio(dev, orientation, streamDimensions);

  let stageHeight = 0;
  if (els.liveTouchModal?.open && els.liveTouchStage) {
    const stageRect = els.liveTouchStage.getBoundingClientRect();
    const stageStyle = window.getComputedStyle(els.liveTouchStage);
    const padY =
      (parseFloat(stageStyle.paddingTop) || 0) +
      (parseFloat(stageStyle.paddingBottom) || 0);
    stageHeight = Math.max(0, stageRect.height - padY);
  }
  if (stageHeight <= 0) {
    const headerEl = els.liveTouchModal?.querySelector('.live-touch-modal__header');
    const measuredHeader =
      els.liveTouchModal?.open && headerEl
        ? headerEl.getBoundingClientRect().height
        : 0;
    const headerHeight = measuredHeader > 0 ? measuredHeader : FALLBACK_HEADER_HEIGHT;
    let noticeHeight = 0;
    if (els.liveTouchHttpsNotice && !els.liveTouchHttpsNotice.hidden) {
      const measuredNotice = els.liveTouchModal?.open
        ? els.liveTouchHttpsNotice.getBoundingClientRect().height
        : 0;
      noticeHeight = measuredNotice > 0 ? measuredNotice : FALLBACK_HTTPS_NOTICE_HEIGHT;
    }
    stageHeight = Math.max(200, window.innerHeight * 0.9 - headerHeight - noticeHeight);
  }

  let customToolbarWidth = DEFAULT_TOOLBAR_WIDTH;
  if (els.liveTouchModal?.open && els.liveTouchToolbar) {
    const measuredToolbarWidth = els.liveTouchToolbar.getBoundingClientRect().width;
    if (measuredToolbarWidth > 0) {
      customToolbarWidth = measuredToolbarWidth;
    }
  }

  const scrcpyStatusBarOffset = isIosDevice(dev) ? 0 : SCRCPY_STATUS_BAR_HEIGHT;
  const effectiveStreamHeight = Math.max(1, stageHeight - scrcpyStatusBarOffset);
  const streamWidth = effectiveStreamHeight * aspectRatio;
  const nativeBarWidth = nativeBar ? NATIVE_BAR_WIDTH : 0;
  const totalWidth = Math.round(
    streamWidth + customToolbarWidth + nativeBarWidth + BORDER_AND_GAP_SLACK
  );
  return `clamp(${MIN_MODAL_WIDTH}px, ${totalWidth}px, 94vw)`;
}

function updateLiveTouchModalWidth(dev) {
  if (!dev || !els.liveTouchModal) return;
  const streamDims = state.liveTouchStreamDimensions;
  const orientation = streamDims
    ? streamDims.width > streamDims.height
      ? 'landscape'
      : 'portrait'
    : state.liveTouchOrientation || getDeviceDefaultOrientation(dev);
  state.liveTouchOrientation = orientation;
  els.liveTouchModal.dataset.formFactor = getDeviceFormFactor(dev);
  els.liveTouchModal.dataset.orientation = orientation;
  els.liveTouchModal.style.setProperty(
    '--live-touch-modal-width',
    computeLiveTouchModalWidth(dev, {
      nativeBar: state.liveTouchNativeBar,
      orientation,
      streamDimensions: streamDims,
    })
  );
}

function syncLiveTouchOrientationFromDevice(dev) {
  if (!dev || !isLiveModalOpen()) return;
  if (state.liveTouchStreamDimensions) {
    // Real stream dimensions from ws-scrcpy-web are the single source of truth.
    return;
  }
  const nextReported = getDeviceDefaultOrientation(dev);
  if (nextReported !== state.liveTouchOrientation) {
    state.liveTouchOrientation = nextReported;
    updateLiveTouchModalWidth(dev);
  }
}

function handleLiveTouchDimensionsMessage(event) {
  if (!isLiveModalOpen()) return;
  if (!isTrustedLiveTouchMessage(event)) return;
  const data = event.data;
  if (!data || typeof data !== 'object' || data.type !== 'devicelab:scrcpy-dimensions') {
    return;
  }
  if (
    data.connected === false ||
    data.ready === false ||
    data.streamReady === false ||
    data.streaming === false ||
    data.state === 'connecting' ||
    data.state === 'disconnected' ||
    data.status === 'connecting' ||
    data.status === 'disconnected'
  ) {
    return;
  }
  const { width, height } = data;
  if (
    typeof width !== 'number' ||
    typeof height !== 'number' ||
    !Number.isFinite(width) ||
    !Number.isFinite(height) ||
    width <= 0 ||
    height <= 0
  ) {
    return;
  }
  // Ignore uninitialized HTML5 <canvas> default (300x150) or implausibly tiny pre-stream sizes.
  if ((width === 300 && height === 150) || Math.max(width, height) < 200) {
    return;
  }
  const activeDev = getLiveTouchDevice();
  if (!activeDev) return;

  // Ignore iframe viewport dimensions leaked before the actual video stream settles.
  const iframe = els.liveTouchIframe;
  const iframeW = iframe?.clientWidth || 0;
  const iframeH = iframe?.clientHeight || 0;
  if (
    iframeW > 0 &&
    iframeH > 0 &&
    Math.abs(width - iframeW) <= 4 &&
    Math.abs(height - iframeH) <= 4
  ) {
    const devW = parsePositiveDimension(activeDev.viewport_width) || parsePositiveDimension(activeDev.width);
    const devH = parsePositiveDimension(activeDev.viewport_height) || parsePositiveDimension(activeDev.height);
    if (devW > 0 && devH > 0) {
      const msgRatio = width / height;
      const portraitRatio = Math.min(devW, devH) / Math.max(devW, devH);
      const landscapeRatio = Math.max(devW, devH) / Math.min(devW, devH);
      const matchesPortrait = Math.abs(msgRatio - portraitRatio) / portraitRatio <= 0.25;
      const matchesLandscape = Math.abs(msgRatio - landscapeRatio) / landscapeRatio <= 0.25;
      if (!matchesPortrait && !matchesLandscape) {
        return;
      }
    }
  }

  const isInitialStreamResolution = state.liveTouchStreamDimensions === null;
  markLiveTouchEmbedReady();
  state.liveTouchStreamDimensions = { width, height };
  state.liveTouchOrientation = width > height ? 'landscape' : 'portrait';
  if (isInitialStreamResolution && els.liveTouchModal) {
    els.liveTouchModal.style.transition = 'none';
    updateLiveTouchModalWidth(activeDev);
    void els.liveTouchModal.offsetWidth;
    els.liveTouchModal.style.removeProperty('transition');
  } else {
    updateLiveTouchModalWidth(activeDev);
  }
}

function requestLiveTouchDimensions() {
  if (!isLiveModalOpen()) return;
  const iframe = els.liveTouchIframe;
  const iframeWindow = iframe?.contentWindow;
  if (!iframeWindow) return;

  const rawSrc = (iframe.getAttribute('src') || '').trim();
  const resolvedSrc = (iframe.src || '').trim();
  if (
    !rawSrc ||
    !resolvedSrc ||
    rawSrc.toLowerCase().startsWith('about:blank') ||
    resolvedSrc.toLowerCase().startsWith('about:blank')
  ) {
    return;
  }

  try {
    let targetOrigin = '*';
    try {
      const parsedOrigin = new URL(resolvedSrc, location.href).origin;
      if (parsedOrigin && parsedOrigin !== 'null') {
        targetOrigin = parsedOrigin;
      }
    } catch {
      targetOrigin = '*';
    }
    iframeWindow.postMessage({ type: 'devicelab:request-dimensions' }, targetOrigin);
  } catch {
    // ignore cross-origin or detached iframe errors
  }
}

function renderLiveTouchNativeBarToggle() {
  if (!els.btnLiveTouchNativeBar) return;
  const isOn = Boolean(state.liveTouchNativeBar);
  els.btnLiveTouchNativeBar.classList.toggle('is-on', isOn);
  els.btnLiveTouchNativeBar.setAttribute('aria-pressed', String(isOn));
}

const IOS_WDA_CAPABILITIES = [
  'live_touch',
  'swipe',
  'keyevent',
  'input_text',
  'statusbar',
  'rotation',
  'wake',
  'visual_qa',
];

function hasDeviceCapability(dev, cap) {
  if (!cap) return true;
  if (!dev) return false;
  if (state.liveTouchSerial === dev.serial && isIosDevice(dev) && cap !== 'visual_qa') {
    return Boolean(state.liveTouchWdaReady) && IOS_WDA_CAPABILITIES.includes(cap);
  }
  if (!Array.isArray(dev.capabilities)) return false;
  return dev.capabilities.includes(cap);
}

function syncLiveTouchToolbarCapabilities(dev) {
  if (!els.liveTouchModal) return;
  const ios = isIosDevice(dev);
  const buttons = els.liveTouchModal.querySelectorAll('[data-lt-cap]');
  for (const btn of buttons) {
    const cap = btn.getAttribute('data-lt-cap');
    const defaultLabel = btn.getAttribute('data-lt-label') || btn.getAttribute('aria-label') || '';
    const iosLabel = btn.getAttribute('data-lt-ios-label') || '';
    const label = ios && iosLabel ? iosLabel : defaultLabel;
    if (iosLabel) {
      btn.textContent = label;
    }
    const hotkey = btn.getAttribute('data-lt-hotkey') || '';
    const supported = hasDeviceCapability(dev, cap);
    btn.disabled = !supported;
    if (supported) {
      btn.removeAttribute('aria-disabled');
      btn.title = hotkey ? `${label} (${hotkey})` : label;
    } else {
      btn.setAttribute('aria-disabled', 'true');
      btn.title = label ? `${label} — この端末では非対応` : 'この端末では非対応';
    }
  }
  for (const row of els.liveTouchModal.querySelectorAll('[data-lt-platform]')) {
    const platform = row.getAttribute('data-lt-platform');
    row.hidden = (platform === 'android' && ios) || (platform === 'ios' && !ios);
  }
  if (state.liveTouchOpenPopover === 'text' && !hasDeviceCapability(dev, 'input_text')) {
    closeLiveTouchPopovers();
  }
}

const FOCUSABLE_ELEMENT_SELECTOR = [
  'a[href]',
  'button:not(:disabled)',
  'input:not(:disabled):not([type="hidden"])',
  'select:not(:disabled)',
  'textarea:not(:disabled)',
  '[tabindex]:not([tabindex="-1"])',
].join(', ');

function isElementVisibleForFocus(el) {
  if (!(el instanceof HTMLElement)) return false;
  if (el.hidden || el.closest('[hidden]')) return false;
  if (el.getAttribute('aria-hidden') === 'true') return false;
  if (el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true') return false;
  if (el.getClientRects().length === 0) return false;
  return getComputedStyle(el).visibility !== 'hidden';
}

function getVisibleFocusableElements(container) {
  if (!(container instanceof HTMLElement) || container.hidden) return [];
  return Array.from(container.querySelectorAll(FOCUSABLE_ELEMENT_SELECTOR)).filter(
    isElementVisibleForFocus
  );
}

function trapScopedTab(event, focusables, { boundaryOnly = false, preventScroll = false } = {}) {
  if (focusables.length === 0) {
    event.preventDefault();
    return;
  }
  const focusEl = (el) => (preventScroll ? el.focus({ preventScroll: true }) : el.focus());
  if (focusables.length === 1) {
    event.preventDefault();
    focusEl(focusables[0]);
    return;
  }
  const lastIndex = focusables.length - 1;
  const activeIndex = focusables.indexOf(document.activeElement);
  if (activeIndex === -1) {
    event.preventDefault();
    focusEl(event.shiftKey ? focusables[lastIndex] : focusables[0]);
    return;
  }
  if (boundaryOnly) {
    if (event.shiftKey && activeIndex === 0) {
      event.preventDefault();
      focusEl(focusables[lastIndex]);
    } else if (!event.shiftKey && activeIndex === lastIndex) {
      event.preventDefault();
      focusEl(focusables[0]);
    }
    return;
  }
  event.preventDefault();
  const nextIndex = event.shiftKey
    ? (activeIndex - 1 + focusables.length) % focusables.length
    : (activeIndex + 1) % focusables.length;
  focusEl(focusables[nextIndex]);
}

function trapLiveTouchPopoverTab(event, popoverName) {
  if (!els.liveTouchModal || !popoverName) return;
  const panel = els.liveTouchModal.querySelector(
    `[data-lt-popover-panel="${CSS.escape(popoverName)}"]`
  );
  if (!(panel instanceof HTMLElement) || panel.hidden) return;
  trapScopedTab(event, getVisibleFocusableElements(panel), {
    boundaryOnly: true,
    preventScroll: false,
  });
}

function closeLiveTouchPopovers({ restoreFocus = false } = {}) {
  const prevPopover = state.liveTouchOpenPopover;
  state.liveTouchOpenPopover = null;
  if (!els.liveTouchModal) return;
  for (const panel of els.liveTouchModal.querySelectorAll('[data-lt-popover-panel]')) {
    panel.hidden = true;
  }
  for (const btn of els.liveTouchModal.querySelectorAll('[data-lt-popover]')) {
    btn.classList.remove('is-active');
    btn.setAttribute('aria-expanded', 'false');
  }
  if (restoreFocus && prevPopover) {
    const trigger = els.liveTouchModal.querySelector(`[data-lt-popover="${CSS.escape(prevPopover)}"]`);
    if (trigger instanceof HTMLElement && !trigger.disabled) {
      trigger.focus({ preventScroll: true });
    }
  }
}

function toggleLiveTouchPopover(name) {
  if (!name || !els.liveTouchModal) return;
  if (state.liveTouchOpenPopover === name) {
    closeLiveTouchPopovers({ restoreFocus: true });
    return;
  }
  const dev = getLiveTouchDevice();
  if (name === 'text' && !hasDeviceCapability(dev, 'input_text')) {
    return;
  }
  closeLiveTouchPopovers();
  const panel = els.liveTouchModal.querySelector(`[data-lt-popover-panel="${name}"]`);
  const trigger = els.liveTouchModal.querySelector(`[data-lt-popover="${name}"]`);
  if (!panel) return;
  panel.hidden = false;
  state.liveTouchOpenPopover = name;
  if (trigger) {
    trigger.classList.add('is-active');
    trigger.setAttribute('aria-expanded', 'true');
  }
  requestAnimationFrame(() => {
    if (state.liveTouchOpenPopover !== name) return;
    if (name === 'text' && els.liveTouchTextInput) {
      els.liveTouchTextInput.focus();
      return;
    }
    const focusTarget =
      panel.querySelector('.lt-shortcut-item:not(:disabled)') ||
      panel.querySelector('[data-lt-close-popover]');
    if (focusTarget instanceof HTMLElement) {
      focusTarget.focus();
    }
  });
}

function isIosDevice(dev) {
  if (!dev) return false;
  if (String(dev.platform || '').toLowerCase() === 'ios') return true;
  if (/\b(ios|ipados)\b/i.test(String(dev.os || ''))) return true;
  return false;
}

function isLiveTouchSupported(dev) {
  if (!dev || isIosDevice(dev)) return false;
  if (Array.isArray(dev.capabilities)) {
    return dev.capabilities.includes('live_touch');
  }
  return true;
}

function ensureLiveTouchUnsupportedNotice() {
  if (!els.liveTouchStage) return null;
  let notice = document.getElementById('liveTouchUnsupportedNotice');
  if (!notice) {
    notice = document.createElement('div');
    notice.id = 'liveTouchUnsupportedNotice';
    notice.className = 'live-touch-unsupported';
    notice.setAttribute('role', 'status');
    notice.hidden = true;
    notice.style.cssText = [
      'display:flex',
      'flex-direction:column',
      'align-items:center',
      'justify-content:center',
      'gap:10px',
      'width:100%',
      'height:100%',
      'min-height:240px',
      'padding:24px',
      'box-sizing:border-box',
      'text-align:center',
      'color:#e5e7eb',
      'background:#0b0e14',
      'border-radius:10px',
    ].join(';');
    const title = document.createElement('strong');
    title.textContent = 'iOS 実機は Live Touch 非対応です';
    title.style.fontSize = '15px';
    const desc = document.createElement('p');
    desc.textContent =
      'ws-scrcpy-web は Android 専用のため、iOS / iPadOS 端末では画面ミラーリングおよび Live Touch 操作を利用できません。Web QA・スクリーンショット確認・監査バンドルをご利用ください。';
    desc.style.cssText = 'margin:0;max-width:340px;font-size:13px;line-height:1.55;color:#9ca3af;';
    notice.append(title, desc);
    els.liveTouchStage.appendChild(notice);
  }
  return notice;
}

function teardownLiveTouchWdaView() {
  state.liveTouchWdaReady = false;
  state.liveTouchWdaRequestId = (state.liveTouchWdaRequestId || 0) + 1;
  if (typeof state.liveTouchWdaCleanup === 'function') {
    const cleanup = state.liveTouchWdaCleanup;
    state.liveTouchWdaCleanup = null;
    cleanup();
  }
  const container = document.getElementById('liveTouchWdaContainer');
  if (!container) return;
  for (const img of container.querySelectorAll('img')) {
    img.removeAttribute('src');
  }
  container.remove();
}

function getContainedImagePoint(img, clientX, clientY, { clamp = false } = {}) {
  const rect = img.getBoundingClientRect();
  if (!rect || rect.width <= 0 || rect.height <= 0) {
    return null;
  }

  const natW = Number(img.naturalWidth) || 0;
  const natH = Number(img.naturalHeight) || 0;
  if (natW <= 0 || natH <= 0) {
    return null;
  }

  let drawLeft = rect.left;
  let drawTop = rect.top;
  let drawWidth = rect.width;
  let drawHeight = rect.height;

  const imgAspect = natW / natH;
  const boxAspect = rect.width / rect.height;
  if (boxAspect > imgAspect) {
    drawHeight = rect.height;
    drawWidth = drawHeight * imgAspect;
    drawLeft = rect.left + (rect.width - drawWidth) / 2;
  } else {
    drawWidth = rect.width;
    drawHeight = drawWidth / imgAspect;
    drawTop = rect.top + (rect.height - drawHeight) / 2;
  }

  if (drawWidth <= 0 || drawHeight <= 0) {
    return null;
  }

  const rawX = (clientX - drawLeft) / drawWidth;
  const rawY = (clientY - drawTop) / drawHeight;
  if (!Number.isFinite(rawX) || !Number.isFinite(rawY)) {
    return null;
  }
  if (!clamp && (rawX < 0 || rawX > 1 || rawY < 0 || rawY > 1)) {
    return null;
  }

  const x = clamp ? Math.min(1, Math.max(0, rawX)) : rawX;
  const y = clamp ? Math.min(1, Math.max(0, rawY)) : rawY;
  return { x: Number(x.toFixed(4)), y: Number(y.toFixed(4)) };
}

const ACTION_PULSE_MAX_PER_LAYER = 6;

function getContainedImageRect(img, container) {
  if (!img || !container) return null;
  const imgRect = img.getBoundingClientRect();
  const boxRect = container.getBoundingClientRect();
  if (!imgRect || !boxRect || imgRect.width <= 0 || imgRect.height <= 0) {
    return null;
  }
  const natW = Number(img.naturalWidth) || Number(img.dataset?.deviceWidth) || 0;
  const natH = Number(img.naturalHeight) || Number(img.dataset?.deviceHeight) || 0;
  if (natW <= 0 || natH <= 0) {
    return null;
  }
  let drawLeft = imgRect.left;
  let drawTop = imgRect.top;
  let drawWidth = imgRect.width;
  let drawHeight = imgRect.height;

  const imgAspect = natW / natH;
  const boxAspect = imgRect.width / imgRect.height;
  if (boxAspect > imgAspect) {
    drawHeight = imgRect.height;
    drawWidth = drawHeight * imgAspect;
    drawLeft = imgRect.left + (imgRect.width - drawWidth) / 2;
  } else {
    drawWidth = imgRect.width;
    drawHeight = drawWidth / imgAspect;
    drawTop = imgRect.top + (imgRect.height - drawHeight) / 2;
  }
  if (!Number.isFinite(drawWidth) || !Number.isFinite(drawHeight) || drawWidth <= 0 || drawHeight <= 0) {
    return null;
  }
  return {
    left: drawLeft - boxRect.left,
    top: drawTop - boxRect.top,
    width: drawWidth,
    height: drawHeight,
  };
}

function clampPulsePct(val) {
  const n = Number(val);
  if (!Number.isFinite(n)) return null;
  return Math.max(0, Math.min(100, n));
}

function pruneActionPulseLayer(layer) {
  while (layer.childElementCount >= ACTION_PULSE_MAX_PER_LAYER) {
    const oldest = layer.firstElementChild;
    if (!oldest) break;
    oldest.remove();
  }
}

function schedulePulseRemoval(node, cleanupAfterMs) {
  let removed = false;
  const removeNode = () => {
    if (removed) return;
    removed = true;
    node.remove();
  };
  node.addEventListener('animationend', removeNode, { once: true });
  setTimeout(removeNode, cleanupAfterMs);
}

function appendPulseToLayer(layer, img, pulse) {
  const rect = getContainedImageRect(img, layer);
  if (!rect) return;
  pruneActionPulseLayer(layer);

  const px = rect.left + (pulse.xPct / 100) * rect.width;
  const py = rect.top + (pulse.yPct / 100) * rect.height;
  const isError = pulse.ok === false;
  const errCls = isError ? ' is-error' : '';

  if (pulse.kind === 'swipe' && pulse.x2Pct !== null && pulse.y2Pct !== null) {
    const px2 = rect.left + (pulse.x2Pct / 100) * rect.width;
    const py2 = rect.top + (pulse.y2Pct / 100) * rect.height;
    const displayMs = Math.max(450, Math.min(1200, Math.round(pulse.durationMs || 450)));

    const wrap = document.createElement('div');
    wrap.className = `action-pulse-swipe${errCls}`;
    wrap.style.left = `${rect.left}px`;
    wrap.style.top = `${rect.top}px`;
    wrap.style.width = `${rect.width}px`;
    wrap.style.height = `${rect.height}px`;
    wrap.style.setProperty('--pulse-duration', `${displayMs}ms`);

    const svgNS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(svgNS, 'svg');
    svg.setAttribute('class', 'action-pulse-swipe-svg');
    svg.setAttribute('viewBox', `0 0 ${rect.width} ${rect.height}`);
    svg.setAttribute('width', String(rect.width));
    svg.setAttribute('height', String(rect.height));

    const x1 = px - rect.left;
    const y1 = py - rect.top;
    const x2 = px2 - rect.left;
    const y2 = py2 - rect.top;

    const line = document.createElementNS(svgNS, 'line');
    line.setAttribute('class', 'action-pulse-swipe__line');
    line.setAttribute('x1', x1.toFixed(1));
    line.setAttribute('y1', y1.toFixed(1));
    line.setAttribute('x2', x2.toFixed(1));
    line.setAttribute('y2', y2.toFixed(1));

    const startDot = document.createElementNS(svgNS, 'circle');
    startDot.setAttribute('class', 'action-pulse-swipe__dot');
    startDot.setAttribute('cx', x1.toFixed(1));
    startDot.setAttribute('cy', y1.toFixed(1));
    startDot.setAttribute('r', '4');

    const endDot = document.createElementNS(svgNS, 'circle');
    endDot.setAttribute('class', 'action-pulse-swipe__head');
    endDot.setAttribute('cx', x2.toFixed(1));
    endDot.setAttribute('cy', y2.toFixed(1));
    endDot.setAttribute('r', '6');

    svg.append(line, startDot, endDot);
    wrap.appendChild(svg);
    layer.appendChild(wrap);
    schedulePulseRemoval(wrap, displayMs + 250);
    return;
  }

  const isPicker = pulse.kind === 'picker';
  const node = document.createElement('span');
  node.className = `${isPicker ? 'action-pulse-picker' : 'action-pulse-tap'}${errCls}`;
  node.style.left = `${px.toFixed(1)}px`;
  node.style.top = `${py.toFixed(1)}px`;

  if (isPicker) {
    const r1 = document.createElement('span');
    r1.className = 'action-pulse-picker__ring';
    const r2 = document.createElement('span');
    r2.className = 'action-pulse-picker__ring action-pulse-picker__ring--outer';
    const core = document.createElement('span');
    core.className = 'action-pulse-picker__core';
    node.append(r1, r2, core);
    layer.appendChild(node);
    schedulePulseRemoval(node, 850 + 250);
  } else {
    const ring = document.createElement('span');
    ring.className = 'action-pulse-tap__ring';
    const core = document.createElement('span');
    core.className = 'action-pulse-tap__core';
    node.append(ring, core);
    layer.appendChild(node);
    schedulePulseRemoval(node, 750 + 250);
  }
}

function renderActionPulse(event) {
  const payload =
    event && typeof event === 'object' && event.payload && typeof event.payload === 'object'
      ? event.payload
      : event;
  if (!payload || typeof payload !== 'object') return;
  const serial = typeof payload.serial === 'string' ? payload.serial : '';
  if (!serial) return;
  const xPct = clampPulsePct(payload.x_pct);
  const yPct = clampPulsePct(payload.y_pct);
  if (xPct === null || yPct === null) return;
  const x2Pct = payload.x2_pct != null ? clampPulsePct(payload.x2_pct) : null;
  const y2Pct = payload.y2_pct != null ? clampPulsePct(payload.y2_pct) : null;
  const kind = payload.kind === 'swipe' || payload.kind === 'picker' ? payload.kind : 'tap';
  const durationMs = Number.isFinite(Number(payload.duration_ms)) ? Number(payload.duration_ms) : 0;
  const pulse = {
    serial,
    kind,
    xPct,
    yPct,
    x2Pct,
    y2Pct,
    durationMs,
    ok: payload.ok !== false,
  };

  const layers = document.querySelectorAll('.action-pulse-layer[data-action-pulse-serial]');
  for (const layer of layers) {
    if (layer.dataset.actionPulseSerial !== serial) continue;
    const frame = layer.closest('.preview-frame');
    const img = frame ? frame.querySelector('img[data-preview-serial]') : null;
    if (img) {
      appendPulseToLayer(layer, img, pulse);
    }
  }

  if (els.liveTouchModal?.open && state.liveTouchSerial === serial) {
    const wdaLayer = document.getElementById('liveTouchWdaPulseLayer');
    const wdaImg = document.getElementById('liveTouchWdaImg');
    if (wdaLayer && wdaImg) {
      appendPulseToLayer(wdaLayer, wdaImg, pulse);
    }
  }
}

function renderIosWdaUnavailable(container, dev, detailText = '') {
  state.liveTouchWdaReady = false;
  syncLiveTouchToolbarCapabilities(dev);
  container.replaceChildren();
  if (els.liveTouchStatusPill) {
    els.liveTouchStatusPill.textContent = 'iOS WDA · 未接続';
    els.liveTouchStatusPill.classList.add('is-error');
  }
  const box = document.createElement('div');
  box.id = 'liveTouchWdaUnavailable';
  box.className = 'live-touch-wda__unavailable';
  box.setAttribute('role', 'status');

  const title = document.createElement('strong');
  title.textContent = 'WDA が起動していません';

  const desc = document.createElement('p');
  desc.append(
    document.createTextNode('iOS Live Touch を利用するには Mac mini で '),
    (() => {
      const code = document.createElement('code');
      code.textContent = './scripts/start_wda.sh';
      return code;
    })(),
    document.createTextNode(' を実行してください。')
  );

  box.append(title, desc);
  if (detailText) {
    const detail = document.createElement('p');
    detail.textContent = detailText;
    box.appendChild(detail);
  }

  const retryBtn = document.createElement('button');
  retryBtn.id = 'btnLiveTouchWdaRetry';
  retryBtn.type = 'button';
  retryBtn.className = 'live-touch-wda__retry-btn';
  retryBtn.textContent = '再試行';
  retryBtn.addEventListener('click', () => {
    void mountIosWdaView(dev);
  });
  box.appendChild(retryBtn);

  container.appendChild(box);
}

function renderIosWdaLiveView(container, dev, status) {
  state.liveTouchWdaReady = true;
  syncLiveTouchToolbarCapabilities(dev);
  container.replaceChildren();
  const winW = Number(status?.windowSize?.width) || 0;
  const winH = Number(status?.windowSize?.height) || 0;
  if (winW > 0 && winH > 0) {
    state.liveTouchStreamDimensions = { width: winW, height: winH };
    updateLiveTouchModalWidth(dev);
  }
  const nominalPillText =
    winW > 0 && winH > 0 ? `iOS WDA · ${winW}×${winH}` : 'iOS WDA · Live Touch';
  if (els.liveTouchStatusPill) {
    els.liveTouchStatusPill.textContent = nominalPillText;
    els.liveTouchStatusPill.classList.remove('is-error');
  }

  const encodedSerial = encodeURIComponent(dev.serial);
  const mjpegBaseUrl = `/api/devices/${encodedSerial}/wda/mjpeg`;
  const MJPEG_BACKOFF_DELAYS_MS = [1000, 2000, 4000, 8000, 15000];
  let lastMjpegTs = 0;
  const buildMjpegUrl = () => {
    const now = Date.now();
    lastMjpegTs = now > lastMjpegTs ? now : lastMjpegTs + 1;
    return `${mjpegBaseUrl}?t=${lastMjpegTs}`;
  };

  const viewport = document.createElement('div');
  viewport.className = 'live-touch-wda__viewport';

  const img = document.createElement('img');
  img.id = 'liveTouchWdaImg';
  img.className = 'live-touch-wda__img';
  img.draggable = false;
  img.alt = `${dev.name} WDA ライブ画面`;
  if (winW > 0 && winH > 0) {
    img.dataset.deviceWidth = String(winW);
    img.dataset.deviceHeight = String(winH);
  }

  const pulseLayer = document.createElement('div');
  pulseLayer.id = 'liveTouchWdaPulseLayer';
  pulseLayer.className = 'action-pulse-layer action-pulse-layer--live-touch';
  pulseLayer.setAttribute('aria-hidden', 'true');

  const banner = document.createElement('div');
  banner.id = 'liveTouchWdaReconnectBanner';
  banner.className = 'live-touch-wda__reconnect-banner';
  banner.setAttribute('role', 'status');
  banner.setAttribute('aria-live', 'polite');
  banner.hidden = true;

  const bannerText = document.createElement('span');
  bannerText.className = 'live-touch-wda__reconnect-text';

  const retryBtn = document.createElement('button');
  retryBtn.id = 'btnLiveTouchWdaStreamRetry';
  retryBtn.type = 'button';
  retryBtn.className = 'live-touch-wda__retry-btn';
  retryBtn.textContent = '再接続';

  banner.append(bannerText, retryBtn);

  let activePointer = null;
  const inFlightGestures = new Set(); // 'tap' | 'swipe'
  const onPointerDown = (e) => {
    if (state.liveTouchOpenPopover) return;
    if (activePointer || !e.isPrimary) return;
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    const startNorm = getContainedImagePoint(img, e.clientX, e.clientY);
    if (!startNorm) return;
    activePointer = {
      pointerId: e.pointerId,
      startClientX: e.clientX,
      startClientY: e.clientY,
      startNorm,
    };
    try {
      img.setPointerCapture?.(e.pointerId);
    } catch {
      // ignore synthetic pointer events without an active browser pointer
    }
  };

  const onPointerUp = (e) => {
    if (!activePointer || activePointer.pointerId !== e.pointerId) return;
    const gesture = activePointer;
    activePointer = null;
    try {
      if (typeof img.hasPointerCapture !== 'function' || img.hasPointerCapture(e.pointerId)) {
        img.releasePointerCapture?.(e.pointerId);
      }
    } catch {
      // ignore if pointer capture was already released
    }
    const signal = crossViewCoordinator.getLiveTouchSignal();
    if (!signal || signal.aborted) return;
    const endNorm =
      getContainedImagePoint(img, e.clientX, e.clientY, { clamp: true }) || gesture.startNorm;
    const dist = Math.hypot(e.clientX - gesture.startClientX, e.clientY - gesture.startClientY);
    const gestureKind = dist < 10 ? 'tap' : 'swipe';
    if (inFlightGestures.has(gestureKind)) return;
    inFlightGestures.add(gestureKind);
    if (gestureKind === 'tap') {
      appendPulseToLayer(pulseLayer, img, {
        serial: dev.serial,
        kind: 'tap',
        xPct: clampPulsePct(gesture.startNorm.x * 100) ?? 0,
        yPct: clampPulsePct(gesture.startNorm.y * 100) ?? 0,
        x2Pct: null,
        y2Pct: null,
        durationMs: 0,
        ok: true,
      });
      apiPost(
        `/api/devices/${encodedSerial}/wda/tap`,
        {
          x: gesture.startNorm.x,
          y: gesture.startNorm.y,
        },
        { signal }
      )
        .catch((err) => {
          if (crossViewCoordinator.shouldSuppressLiveTouchError(err, signal)) return;
          showToast(`WDA タップ失敗: ${err.message}`, 'fail');
        })
        .finally(() => {
          inFlightGestures.delete('tap');
        });
    } else {
      appendPulseToLayer(pulseLayer, img, {
        serial: dev.serial,
        kind: 'swipe',
        xPct: clampPulsePct(gesture.startNorm.x * 100) ?? 0,
        yPct: clampPulsePct(gesture.startNorm.y * 100) ?? 0,
        x2Pct: clampPulsePct(endNorm.x * 100) ?? 0,
        y2Pct: clampPulsePct(endNorm.y * 100) ?? 0,
        durationMs: 250,
        ok: true,
      });
      apiPost(
        `/api/devices/${encodedSerial}/wda/swipe`,
        {
          from_x: gesture.startNorm.x,
          from_y: gesture.startNorm.y,
          to_x: endNorm.x,
          to_y: endNorm.y,
          duration: 0.25,
        },
        { signal }
      )
        .catch((err) => {
          if (crossViewCoordinator.shouldSuppressLiveTouchError(err, signal)) return;
          showToast(`WDA スワイプ失敗: ${err.message}`, 'fail');
        })
        .finally(() => {
          inFlightGestures.delete('swipe');
        });
    }
  };

  const onPointerClear = (e) => {
    if (activePointer && activePointer.pointerId === e.pointerId) {
      activePointer = null;
    }
  };

  img.addEventListener('pointerdown', onPointerDown);
  img.addEventListener('pointerup', onPointerUp);
  img.addEventListener('pointercancel', onPointerClear);
  img.addEventListener('lostpointercapture', onPointerClear);

  const clampNum = (val, min, max) => Number(Math.min(max, Math.max(min, val)).toFixed(4));
  let disposed = false;
  let reconnectAttempt = 0;
  let reconnectTimer = null;
  let wheelTimer = null;
  let wheelInFlight = false;
  let accX = 0;
  let accY = 0;
  let lastOrigin = { x: 0.5, y: 0.5 };

  const clearReconnectTimer = () => {
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  };

  const setStreamErrorUi = (pillText, bannerMessage) => {
    viewport.classList.add('is-stream-error');
    bannerText.textContent = bannerMessage;
    banner.hidden = false;
    if (els.liveTouchStatusPill) {
      els.liveTouchStatusPill.textContent = pillText;
      els.liveTouchStatusPill.classList.add('is-error');
    }
  };

  const clearStreamErrorUi = () => {
    viewport.classList.remove('is-stream-error');
    banner.hidden = true;
    if (els.liveTouchStatusPill) {
      els.liveTouchStatusPill.textContent = nominalPillText;
      els.liveTouchStatusPill.classList.remove('is-error');
    }
  };

  const onImgLoad = () => {
    if (disposed) return;
    clearReconnectTimer();
    reconnectAttempt = 0;
    clearStreamErrorUi();
    applyIosLiveTouchDimensions(dev, img.naturalWidth, img.naturalHeight, img);
  };

  const onImgError = () => {
    if (disposed) return;
    clearReconnectTimer();
    if (reconnectAttempt < MJPEG_BACKOFF_DELAYS_MS.length) {
      const delayMs = MJPEG_BACKOFF_DELAYS_MS[reconnectAttempt];
      reconnectAttempt += 1;
      const delaySec = Math.round(delayMs / 1000);
      setStreamErrorUi(
        'iOS WDA · 再接続中',
        `映像ストリーム切断 — ${delaySec}秒後に再接続 (${reconnectAttempt}/${MJPEG_BACKOFF_DELAYS_MS.length})`
      );
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        if (disposed || !img.isConnected) return;
        img.src = buildMjpegUrl();
      }, delayMs);
    } else {
      setStreamErrorUi(
        'iOS WDA · 映像エラー',
        '映像ストリームの再接続に失敗しました。「再接続」をクリックしてください。'
      );
    }
  };

  const onManualRetry = () => {
    if (disposed) return;
    clearReconnectTimer();
    reconnectAttempt = 0;
    setStreamErrorUi('iOS WDA · 再接続中', '映像ストリームへ再接続中...');
    img.src = buildMjpegUrl();
  };

  img.addEventListener('load', onImgLoad);
  img.addEventListener('error', onImgError);
  retryBtn.addEventListener('click', onManualRetry);
  img.src = buildMjpegUrl();

  const flushWheelSwipe = () => {
    wheelTimer = null;
    if (disposed || wheelInFlight) return;
    const sumX = accX;
    const sumY = accY;
    accX = 0;
    accY = 0;
    if (state.liveTouchOpenPopover) return;
    if (sumX === 0 && sumY === 0) return;

    const absX = Math.abs(sumX);
    const absY = Math.abs(sumY);
    const magnitude = Math.max(absX, absY);
    const dist = Math.min(0.55, Math.max(0.18, 0.18 + (magnitude / 600) * (0.55 - 0.18)));
    let fromX = clampNum(lastOrigin.x, 0.15, 0.85);
    let fromY = clampNum(lastOrigin.y, 0.15, 0.85);
    let toX = fromX;
    let toY = fromY;
    if (absY >= absX) {
      if (sumY > 0) {
        fromY = clampNum(lastOrigin.y, 0.08 + dist, 0.92);
        toY = clampNum(fromY - dist, 0.08, 0.92);
      } else {
        fromY = clampNum(lastOrigin.y, 0.08, 0.92 - dist);
        toY = clampNum(fromY + dist, 0.08, 0.92);
      }
    } else if (sumX > 0) {
      fromX = clampNum(lastOrigin.x, 0.08 + dist, 0.92);
      toX = clampNum(fromX - dist, 0.08, 0.92);
    } else {
      fromX = clampNum(lastOrigin.x, 0.08, 0.92 - dist);
      toX = clampNum(fromX + dist, 0.08, 0.92);
    }

    const signal = crossViewCoordinator.getLiveTouchSignal();
    if (!signal || signal.aborted) return;

    wheelInFlight = true;
    apiPost(
      `/api/devices/${encodedSerial}/wda/swipe`,
      {
        from_x: fromX,
        from_y: fromY,
        to_x: toX,
        to_y: toY,
        duration: 0.15,
      },
      { signal }
    )
      .catch((err) => {
        if (!disposed && !crossViewCoordinator.shouldSuppressLiveTouchError(err, signal)) {
          showToast(`WDA スクロール失敗: ${err.message}`, 'fail');
        }
      })
      .finally(() => {
        wheelInFlight = false;
        if (
          !disposed &&
          !signal.aborted &&
          crossViewCoordinator.isLiveTouchActive() &&
          (accX !== 0 || accY !== 0)
        ) {
          wheelTimer = setTimeout(flushWheelSwipe, 120);
        }
      });
  };

  const onWheel = (e) => {
    if (state.liveTouchOpenPopover) return;
    const pt = getContainedImagePoint(img, e.clientX, e.clientY);
    if (!pt) return;
    e.preventDefault();
    const scale = e.deltaMode === 1 ? 24 : e.deltaMode === 2 ? 240 : 1;
    const dx = (Number(e.deltaX) || 0) * scale;
    const dy = (Number(e.deltaY) || 0) * scale;
    if (dx === 0 && dy === 0) return;

    lastOrigin = { x: pt.x, y: pt.y };
    accX += dx;
    accY += dy;

    if (!wheelInFlight) {
      if (wheelTimer !== null) {
        clearTimeout(wheelTimer);
      }
      wheelTimer = setTimeout(flushWheelSwipe, 120);
    }
  };

  img.addEventListener('wheel', onWheel, { passive: false });
  state.liveTouchWdaCleanup = () => {
    disposed = true;
    activePointer = null;
    inFlightGestures.clear();
    clearReconnectTimer();
    if (wheelTimer !== null) {
      clearTimeout(wheelTimer);
      wheelTimer = null;
    }
    accX = 0;
    accY = 0;
    wheelInFlight = false;
    img.removeEventListener('pointerdown', onPointerDown);
    img.removeEventListener('pointerup', onPointerUp);
    img.removeEventListener('pointercancel', onPointerClear);
    img.removeEventListener('lostpointercapture', onPointerClear);
    img.removeEventListener('load', onImgLoad);
    img.removeEventListener('error', onImgError);
    img.removeEventListener('wheel', onWheel);
    retryBtn.removeEventListener('click', onManualRetry);
    if (els.liveTouchStatusPill) {
      els.liveTouchStatusPill.classList.remove('is-error');
    }
  };

  viewport.append(img, pulseLayer, banner);
  container.appendChild(viewport);
}

async function mountIosWdaView(dev) {
  if (!dev || !els.liveTouchStage) return;
  teardownLiveTouchWdaView();
  const reqId = state.liveTouchWdaRequestId;

  if (els.liveTouchIframe) {
    els.liveTouchIframe.hidden = true;
    els.liveTouchIframe.src = 'about:blank';
  }
  if (els.liveTouchExternalLink) {
    els.liveTouchExternalLink.hidden = true;
    els.liveTouchExternalLink.removeAttribute('href');
  }
  if (els.btnLiveTouchNativeBar) {
    els.btnLiveTouchNativeBar.hidden = true;
  }
  const legacyNotice = document.getElementById('liveTouchUnsupportedNotice');
  if (legacyNotice) {
    legacyNotice.hidden = true;
    legacyNotice.style.display = 'none';
  }
  if (els.liveTouchStatusPill) {
    els.liveTouchStatusPill.textContent = 'iOS WDA · 確認中...';
    els.liveTouchStatusPill.classList.remove('is-error');
  }

  const container = document.createElement('div');
  container.id = 'liveTouchWdaContainer';
  container.className = 'live-touch-wda';
  const loadingBox = document.createElement('div');
  loadingBox.className = 'live-touch-wda__unavailable';
  const loadingText = document.createElement('p');
  loadingText.textContent = 'WebDriverAgent へ接続中...';
  loadingBox.appendChild(loadingText);
  container.appendChild(loadingBox);

  const toolbar = document.getElementById('liveTouchToolbar');
  if (toolbar && toolbar.parentElement === els.liveTouchStage) {
    els.liveTouchStage.insertBefore(container, toolbar);
  } else {
    els.liveTouchStage.appendChild(container);
  }

  const signal = crossViewCoordinator.getLiveTouchSignal();
  if (!signal || signal.aborted) return;

  try {
    const status = await apiGet(`/api/devices/${encodeURIComponent(dev.serial)}/wda/status`, {
      signal,
    });
    if (
      signal.aborted ||
      !crossViewCoordinator.isLiveTouchActive() ||
      reqId !== state.liveTouchWdaRequestId ||
      state.liveTouchSerial !== dev.serial ||
      !els.liveTouchModal?.open ||
      !container.isConnected
    ) {
      return;
    }
    if (status?.ready) {
      renderIosWdaLiveView(container, dev, status);
    } else {
      renderIosWdaUnavailable(container, dev);
    }
  } catch (err) {
    if (
      crossViewCoordinator.shouldSuppressLiveTouchError(err, signal) ||
      reqId !== state.liveTouchWdaRequestId ||
      state.liveTouchSerial !== dev.serial ||
      !els.liveTouchModal?.open ||
      !container.isConnected
    ) {
      return;
    }
    renderIosWdaUnavailable(container, dev, err?.message || '');
  }
}

function clearLiveTouchEmbedTimer() {
  if (state.liveTouchEmbedTimeoutId !== null) {
    clearTimeout(state.liveTouchEmbedTimeoutId);
    state.liveTouchEmbedTimeoutId = null;
  }
}

function removeLiveTouchEmbedOverlay() {
  const existing = document.getElementById('liveTouchEmbedOverlay');
  if (existing) {
    existing.remove();
  }
}

function teardownLiveTouchEmbedState() {
  state.liveTouchEmbedRequestId = (state.liveTouchEmbedRequestId || 0) + 1;
  clearLiveTouchEmbedTimer();
  removeLiveTouchEmbedOverlay();
  state.liveTouchEmbedHost = '';
}

function renderLiveTouchEmbedOverlay({ mode, title, description, onRetry = null }) {
  if (!els.liveTouchStage) return null;
  removeLiveTouchEmbedOverlay();
  const overlay = document.createElement('div');
  overlay.id = 'liveTouchEmbedOverlay';
  overlay.className = `live-touch-embed-overlay is-${mode}`;
  overlay.setAttribute('role', mode === 'error' ? 'alert' : 'status');
  overlay.setAttribute('aria-live', mode === 'error' ? 'assertive' : 'polite');

  const card = document.createElement('div');
  card.className = 'live-touch-embed-overlay__card';

  const heading = document.createElement('h3');
  heading.className = 'live-touch-embed-overlay__title';
  heading.textContent = title;
  card.appendChild(heading);

  if (description) {
    const desc = document.createElement('p');
    desc.className = 'live-touch-embed-overlay__desc';
    desc.textContent = description;
    card.appendChild(desc);
  }

  if (mode === 'error' && typeof onRetry === 'function') {
    const retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.id = 'btnLiveTouchEmbedRetry';
    retryBtn.className = 'btn btn-secondary btn-sm live-touch-embed-overlay__retry';
    retryBtn.textContent = '再試行';
    retryBtn.addEventListener('click', () => {
      onRetry();
    });
    card.appendChild(retryBtn);
  }

  overlay.appendChild(card);
  els.liveTouchStage.appendChild(overlay);
  return overlay;
}

function markLiveTouchEmbedReady() {
  clearLiveTouchEmbedTimer();
  removeLiveTouchEmbedOverlay();
  const activeDev = getLiveTouchDevice();
  if (!activeDev || isIosDevice(activeDev) || !isLiveTouchSupported(activeDev)) {
    return;
  }
  if (els.liveTouchStatusPill) {
    const hostLabel = state.liveTouchEmbedHost;
    els.liveTouchStatusPill.textContent = hostLabel
      ? `ws-scrcpy-web · ${hostLabel}`
      : 'ws-scrcpy-web';
    els.liveTouchStatusPill.classList.remove('is-error');
  }
}

function handleLiveTouchEmbedError(reason = 'timeout', requestId = state.liveTouchEmbedRequestId) {
  if (requestId !== state.liveTouchEmbedRequestId) return;
  const activeDev = getLiveTouchDevice();
  if (!isLiveModalOpen() || !activeDev || isIosDevice(activeDev) || !isLiveTouchSupported(activeDev)) {
    return;
  }
  clearLiveTouchEmbedTimer();
  if (els.liveTouchStatusPill) {
    els.liveTouchStatusPill.textContent = 'ws-scrcpy-web · 接続失敗';
    els.liveTouchStatusPill.classList.add('is-error');
  }
  const description =
    reason === 'timeout'
      ? '接続がタイムアウトしました。別タブで開くか再試行してください。'
      : 'ストリームの読み込みに失敗しました。別タブで開くか再試行してください。';
  renderLiveTouchEmbedOverlay({
    mode: 'error',
    title: 'ws-scrcpy-web に接続できません',
    description,
    onRetry: () => {
      const currentDev = getLiveTouchDevice();
      if (currentDev && isLiveModalOpen()) {
        applyLiveTouchEmbed(currentDev);
      }
    },
  });
}

function applyLiveTouchEmbed(dev) {
  if (!dev) return;
  teardownLiveTouchEmbedState();
  if (isIosDevice(dev)) {
    updateLiveTouchModalWidth(dev);
    void mountIosWdaView(dev);
    return;
  }
  teardownLiveTouchWdaView();
  const notice = ensureLiveTouchUnsupportedNotice();
  updateLiveTouchModalWidth(dev);
  if (!isLiveTouchSupported(dev)) {
    if (els.liveTouchStatusPill) {
      els.liveTouchStatusPill.textContent = 'iOS / WebKit · Live Touch 非対応';
      els.liveTouchStatusPill.classList.remove('is-error');
    }
    if (els.liveTouchExternalLink) {
      els.liveTouchExternalLink.hidden = true;
      els.liveTouchExternalLink.removeAttribute('href');
    }
    if (els.btnLiveTouchNativeBar) {
      els.btnLiveTouchNativeBar.hidden = true;
    }
    if (els.liveTouchIframe) {
      els.liveTouchIframe.hidden = true;
      els.liveTouchIframe.src = 'about:blank';
    }
    if (notice) {
      notice.hidden = false;
      notice.style.display = 'flex';
    }
    return;
  }
  if (notice) {
    notice.hidden = true;
    notice.style.display = 'none';
  }
  const requestId = state.liveTouchEmbedRequestId;
  const embedUrl = buildLiveTouchEmbedUrl(dev, { nativeBar: state.liveTouchNativeBar });
  let hostLabel = '';
  try {
    hostLabel = new URL(embedUrl, location.href).host;
  } catch {
    hostLabel = '';
  }
  state.liveTouchEmbedHost = hostLabel;
  if (els.liveTouchStatusPill) {
    els.liveTouchStatusPill.textContent = 'ws-scrcpy-web · 接続中...';
    els.liveTouchStatusPill.classList.remove('is-error');
  }
  if (els.liveTouchExternalLink) {
    els.liveTouchExternalLink.hidden = false;
    els.liveTouchExternalLink.href = embedUrl;
  }
  if (els.btnLiveTouchNativeBar) {
    els.btnLiveTouchNativeBar.hidden = false;
  }
  renderLiveTouchEmbedOverlay({
    mode: 'loading',
    title: 'ws-scrcpy-web に接続中...',
    description: hostLabel ? `${hostLabel} からの映像ストリームを待機しています。` : '',
  });
  state.liveTouchEmbedTimeoutId = setTimeout(() => {
    handleLiveTouchEmbedError('timeout', requestId);
  }, LIVE_TOUCH_EMBED_TIMEOUT_MS);
  if (els.liveTouchIframe) {
    els.liveTouchIframe.hidden = false;
    if (els.liveTouchIframe.getAttribute('src') === embedUrl) {
      els.liveTouchIframe.src = 'about:blank';
    }
    els.liveTouchIframe.src = embedUrl;
  }
  renderLiveTouchNativeBarToggle();
}

function toggleLiveTouchNativeBar() {
  const dev = getLiveTouchDevice();
  if (!dev || !isLiveTouchSupported(dev)) return;
  state.liveTouchNativeBar = !state.liveTouchNativeBar;
  applyLiveTouchEmbed(dev);
}

async function runLiveTouchVisualQa(dev) {
  if (!dev) return;
  if (!hasDeviceCapability(dev, 'visual_qa')) {
    showToast('この端末では Visual QA は非対応です', 'warn');
    return;
  }
  const signal = crossViewCoordinator.getLiveTouchSignal();
  if (!signal || signal.aborted) return;
  const url = getActiveTargetUrl(dev.serial);
  showToast(`${dev.name} の Visual QA を実行中...`, 'info');
  try {
    const visualMap = await apiPost(
      '/api/qa/visual',
      {
        url,
        serials: [dev.serial],
      },
      { signal }
    );
    if (signal.aborted || !crossViewCoordinator.isLiveTouchActive()) return;
    const issues = Array.isArray(visualMap?.[dev.serial]) ? visualMap[dev.serial] : [];
    dev.qa_issues = issues;
    dev.current_url = url || dev.current_url;
    if (state.inspections[dev.serial]) {
      if (state.inspectHydratedUrl[dev.serial] === url) {
        state.inspections[dev.serial].qa_issues = issues;
      } else {
        delete state.inspections[dev.serial];
        delete state.inspectHydratedUrl[dev.serial];
      }
    }
    renderAll();
    clearPreviewEtags([dev.serial]);
    await crossViewCoordinator.requestRefresh({ shotSerials: [dev.serial] });
    if (signal.aborted || !crossViewCoordinator.isLiveTouchActive()) return;
    const summary = issues.length === 0 ? '崩れなし' : `${issues.length}件検知`;
    showToast(`${dev.name}: Visual QA 完了 (${summary})`, issues.length === 0 ? 'pass' : 'warn');
  } catch (err) {
    if (crossViewCoordinator.shouldSuppressLiveTouchError(err, signal)) return;
    showToast(`Visual QA 失敗: ${err.message}`, 'fail');
  }
}

function applyIosLiveTouchDimensions(dev, width, height, imgEl = null) {
  if (!dev || !isLiveModalOpen() || state.liveTouchSerial !== dev.serial) return false;
  const w = Number(width);
  const h = Number(height);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return false;
  // Ignore tiny placeholder frames (e.g. 1x1 test PNGs) matching handleLiveTouchDimensionsMessage.
  if (Math.max(w, h) < 200) return false;

  const targetImg = imgEl || document.getElementById('liveTouchWdaImg');
  if (targetImg) {
    targetImg.dataset.deviceWidth = String(Math.round(w));
    targetImg.dataset.deviceHeight = String(Math.round(h));
  }

  const prev = state.liveTouchStreamDimensions;
  if (prev && prev.width === w && prev.height === h) {
    return false;
  }
  state.liveTouchStreamDimensions = { width: w, height: h };
  updateLiveTouchModalWidth(dev);
  return true;
}

async function refreshIosLiveTouchDimensions(dev, signal) {
  if (!dev || !isIosDevice(dev) || !isLiveModalOpen() || state.liveTouchSerial !== dev.serial) {
    return;
  }
  try {
    const status = await apiGet(
      `/api/devices/${encodeURIComponent(dev.serial)}/wda/status`,
      { signal }
    );
    if (
      signal?.aborted ||
      !crossViewCoordinator.isLiveTouchActive() ||
      state.liveTouchSerial !== dev.serial ||
      !els.liveTouchModal?.open
    ) {
      return;
    }
    const winW = Number(status?.windowSize?.width) || 0;
    const winH = Number(status?.windowSize?.height) || 0;
    if (winW > 0 && winH > 0) {
      applyIosLiveTouchDimensions(dev, winW, winH);
      return;
    }
  } catch (err) {
    if (crossViewCoordinator.shouldSuppressLiveTouchError(err, signal)) return;
  }
  const wdaImg = document.getElementById('liveTouchWdaImg');
  if (wdaImg) {
    applyIosLiveTouchDimensions(dev, wdaImg.naturalWidth, wdaImg.naturalHeight, wdaImg);
  }
}

function setLiveTouchActionBusy(action, busy) {
  if (!els.liveTouchModal || !action) return;
  const controls = els.liveTouchModal.querySelectorAll(
    `[data-lt-action="${CSS.escape(action)}"]`
  );
  for (const el of controls) {
    if (busy) {
      el.setAttribute('aria-busy', 'true');
      el.classList.add('is-busy');
    } else {
      el.removeAttribute('aria-busy');
      el.classList.remove('is-busy');
    }
  }
}

function clearLiveTouchBusyActions() {
  state.liveTouchBusyActions.clear();
  if (!els.liveTouchModal) return;
  for (const el of els.liveTouchModal.querySelectorAll('[data-lt-action]')) {
    el.removeAttribute('aria-busy');
    el.classList.remove('is-busy');
  }
}

async function dispatchLiveTouchAction(action, extraParams = {}) {
  const dev = getLiveTouchDevice();
  if (!dev || !action) return;
  const signal = crossViewCoordinator.getLiveTouchSignal();
  if (!signal || signal.aborted) return;
  if (state.liveTouchBusyActions.has(action)) return;

  const busyToken = ++state.liveTouchBusySeq;
  state.liveTouchBusyActions.set(action, busyToken);
  setLiveTouchActionBusy(action, true);
  try {
    if (action === 'visual_qa') {
      await runLiveTouchVisualQa(dev);
      return;
    }
    const params = { ...extraParams };
    if (action === 'open_url' && !params.url) {
      params.url = getActiveTargetUrl(dev.serial);
    }
    await apiPost(
      `/api/devices/${encodeURIComponent(dev.serial)}/action`,
      {
        action,
        params,
      },
      { signal }
    );
    if (signal.aborted || !crossViewCoordinator.isLiveTouchActive()) return;
    if (action === 'open_url' || action === 'open_settings' || action === 'close_statusbar') {
      closeLiveTouchPopovers({ restoreFocus: true });
    }
    if (action === 'rotate_toggle' && isIosDevice(dev)) {
      await refreshIosLiveTouchDimensions(dev, signal);
    }
  } catch (err) {
    if (crossViewCoordinator.shouldSuppressLiveTouchError(err, signal)) return;
    showToast(`操作失敗 (${action}): ${err.message}`, 'fail');
  } finally {
    if (state.liveTouchBusyActions.get(action) === busyToken) {
      state.liveTouchBusyActions.delete(action);
      setLiveTouchActionBusy(action, false);
    }
  }
}

async function sendLiveTouchText() {
  const dev = getLiveTouchDevice();
  if (!dev) return;
  if (!hasDeviceCapability(dev, 'input_text')) {
    showToast('この端末ではテキスト送信は非対応です', 'warn');
    return;
  }
  const text = els.liveTouchTextInput?.value ?? '';
  const clearFirst = Boolean(els.liveTouchTextClear?.checked);
  if (!text && !clearFirst) {
    showToast('送信するテキストを入力してください', 'warn');
    return;
  }
  const signal = crossViewCoordinator.getLiveTouchSignal();
  if (!signal || signal.aborted) return;
  try {
    await apiPost(
      `/api/devices/${encodeURIComponent(dev.serial)}/input-text`,
      {
        text,
        clear_first: clearFirst,
      },
      { signal }
    );
    if (signal.aborted || !crossViewCoordinator.isLiveTouchActive()) return;
    if (els.liveTouchTextInput) {
      els.liveTouchTextInput.value = '';
    }
    showToast('テキストを送信しました', 'pass');
    closeLiveTouchPopovers({ restoreFocus: true });
  } catch (err) {
    if (crossViewCoordinator.shouldSuppressLiveTouchError(err, signal)) return;
    showToast(`テキスト送信失敗: ${err.message}`, 'fail');
  }
}

async function sendLiveTouchKeyevent(keycode) {
  const dev = getLiveTouchDevice();
  if (!dev || !keycode) return;
  if (!hasDeviceCapability(dev, 'keyevent')) {
    showToast('この端末ではキー送信は非対応です', 'warn');
    return;
  }
  const signal = crossViewCoordinator.getLiveTouchSignal();
  if (!signal || signal.aborted) return;
  try {
    await apiPost(
      `/api/devices/${encodeURIComponent(dev.serial)}/keyevent`,
      { keycode },
      { signal }
    );
    if (signal.aborted || !crossViewCoordinator.isLiveTouchActive()) return;
    const label = keycode === 'KEYCODE_ENTER' ? 'Enter' : keycode === 'KEYCODE_DEL' ? 'Backspace' : keycode;
    showToast(`${label} を送信しました`, 'pass');
  } catch (err) {
    if (crossViewCoordinator.shouldSuppressLiveTouchError(err, signal)) return;
    showToast(`キー送信失敗 (${keycode}): ${err.message}`, 'fail');
  }
}

async function toggleLiveTouchSoftKeyboard() {
  const dev = getLiveTouchDevice();
  if (!dev) return;
  if (!hasDeviceCapability(dev, 'keyevent')) {
    showToast('この端末ではソフトキーボード操作は非対応です', 'warn');
    return;
  }
  const signal = crossViewCoordinator.getLiveTouchSignal();
  if (!signal || signal.aborted) return;
  try {
    const res = await apiPost(
      `/api/devices/${encodeURIComponent(dev.serial)}/soft-keyboard`,
      {},
      { signal }
    );
    if (signal.aborted || !crossViewCoordinator.isLiveTouchActive()) return;
    const visible = Boolean(res?.soft_keyboard_visible);
    showToast(
      `${dev.name}: ソフトキーボード ${visible ? '表示' : '非表示'}`,
      'info'
    );
  } catch (err) {
    if (crossViewCoordinator.shouldSuppressLiveTouchError(err, signal)) return;
    showToast(`ソフトキーボード切替に失敗: ${err.message}`, 'warn');
  }
}

function resetLiveTouchModalState() {
  teardownLiveTouchEmbedState();
  teardownLiveTouchWdaView();
  clearLiveTouchBusyActions();
  state.liveTouchSerial = null;
  state.liveTouchNativeBar = false;
  state.liveTouchOrientation = null;
  state.liveTouchStreamDimensions = null;
  closeLiveTouchPopovers();
  renderLiveTouchNativeBarToggle();
  if (els.liveTouchModal) {
    els.liveTouchModal.style.removeProperty('--live-touch-modal-width');
    delete els.liveTouchModal.dataset.orientation;
    delete els.liveTouchModal.dataset.formFactor;
  }
  if (els.liveTouchIframe) {
    els.liveTouchIframe.hidden = false;
    els.liveTouchIframe.src = 'about:blank';
  }
  if (els.liveTouchExternalLink) {
    els.liveTouchExternalLink.hidden = false;
  }
  if (els.btnLiveTouchNativeBar) {
    els.btnLiveTouchNativeBar.hidden = false;
  }
  if (els.liveTouchStatusPill) {
    els.liveTouchStatusPill.classList.remove('is-error');
  }
  const notice = document.getElementById('liveTouchUnsupportedNotice');
  if (notice) {
    notice.hidden = true;
    notice.style.display = 'none';
  }
}

function clearLiveTouchVisualQa(serial) {
  if (!serial) return;
  let hasVisualQaState = false;
  for (const dev of state.devices) {
    if (dev.serial === serial && Array.isArray(dev.qa_issues) && dev.qa_issues.length > 0) {
      hasVisualQaState = true;
      dev.qa_issues = [];
    }
  }
  const inspection = state.inspections[serial];
  if (inspection && Array.isArray(inspection.qa_issues) && inspection.qa_issues.length > 0) {
    hasVisualQaState = true;
    inspection.qa_issues = [];
  }
  const hadHighlight = Boolean(state.highlightedIssueId);
  if (hadHighlight) {
    state.highlightedIssueId = null;
  }
  if (!hasVisualQaState && !hadHighlight) {
    return;
  }
  renderAll();
  apiPost('/api/qa/visual/clear', { serial }).catch(() => {});
}

function closeLiveTouchModal() {
  if (els.liveTouchModal?.open) {
    els.liveTouchModal.close();
  }
  crossViewCoordinator.exitLiveTouch();
}

function openLiveTouchModal(dev) {
  if (!els.liveTouchModal?.open) {
    state.liveTouchReturnFocus = captureFocusTarget();
  }
  crossViewCoordinator.enterLiveTouch();
  clearLiveTouchBusyActions();
  state.liveTouchSerial = dev.serial;
  state.liveTouchNativeBar = false;
  state.liveTouchStreamDimensions = null;
  state.liveTouchOrientation = getDeviceDefaultOrientation(dev);
  closeLiveTouchPopovers();
  if (els.liveTouchTitle) {
    els.liveTouchTitle.textContent = `${dev.name} (${dev.viewport}) — Live Touch`;
  }
  const isSecureHost =
    location.protocol === 'https:' ||
    location.hostname === 'localhost' ||
    location.hostname === '127.0.0.1';
  if (els.liveTouchHttpsNotice && els.liveTouchHttpsUrl) {
    els.liveTouchHttpsNotice.hidden = isSecureHost || isIosDevice(dev);
    els.liveTouchHttpsUrl.href = `https://${location.hostname}:8449/`;
  }
  syncLiveTouchToolbarCapabilities(dev);
  if (els.liveTouchModal) {
    els.liveTouchModal.dataset.formFactor = getDeviceFormFactor(dev);
    els.liveTouchModal.dataset.orientation = state.liveTouchOrientation;
    els.liveTouchModal.style.transition = 'none';
    updateLiveTouchModalWidth(dev);
  }
  if (els.liveTouchModal && !els.liveTouchModal.open) {
    els.liveTouchModal.showModal();
    registerOpenModal(els.liveTouchModal);
  }
  applyLiveTouchEmbed(dev);
  if (els.liveTouchModal) {
    void els.liveTouchModal.offsetWidth;
    updateLiveTouchModalWidth(dev);
    void els.liveTouchModal.offsetWidth;
    els.liveTouchModal.style.removeProperty('transition');
    if (!els.liveTouchModal.contains(document.activeElement)) {
      document.getElementById('btnCloseLiveTouch')?.focus();
    }
  }
}

function switchLiveTouchDevice(dev) {
  if (!dev) return;
  if (els.liveTouchModal?.open && state.liveTouchSerial === dev.serial) {
    if (!els.liveTouchModal.contains(document.activeElement)) {
      document.getElementById('btnCloseLiveTouch')?.focus();
    }
    return;
  }
  if (els.liveTouchModal?.open && !isIosDevice(dev)) {
    const prevDev = getLiveTouchDevice();
    if (prevDev && !isIosDevice(prevDev) && els.liveTouchIframe) {
      els.liveTouchIframe.src = 'about:blank';
    }
  }
  openLiveTouchModal(dev);
}

function selectGridDevice(nextSerial) {
  if (!nextSerial) return;
  if (state.selectedSerial !== nextSerial) {
    state.selectedSerial = nextSerial;
    state.highlightedIssueId = null;
  }
  renderAll();
  ensureInspection(state.selectedSerial);
}

function shortProtocolLabel(protocol) {
  const raw = String(protocol || '');
  if (/webkit/i.test(raw)) return 'WK';
  if (/cdp/i.test(raw)) return 'CDP';
  return raw.slice(0, 4).toUpperCase() || 'CDP';
}

function formatFleetErrorMessage(err) {
  if (err instanceof Error && typeof err.message === 'string' && err.message.trim()) {
    return err.message.trim();
  }
  const text = String(err || '').trim();
  return text || '端末一覧の取得に失敗しました';
}

function buildFleetEmptyStateHtml({ surface = 'grid', compact = false } = {}) {
  const status = state.fleetStatus;
  const isError = status === 'error';
  const isLoading = status === 'loading';
  const errorDetail = isError ? formatFleetErrorMessage(state.fleetError) : '';
  const stateClass = isError ? ' is-error' : isLoading ? ' is-loading' : '';
  const compactClass = compact ? ' cockpit-empty-state--compact' : '';
  const heading = isError
    ? '端末一覧の取得に失敗しました'
    : isLoading
      ? '接続端末を読み込み中...'
      : surface === 'compare'
        ? '比較できる端末がありません'
        : '接続中の端末がありません';
  const body = isError
    ? 'バックエンドAPIから端末情報を取得できませんでした。サーバーの状態を確認して再試行してください。'
    : isLoading
      ? 'バックエンドから接続端末の状態を取得しています。'
      : surface === 'compare'
        ? '端末が接続されると、最大3台の画面とテレメトリを横並びで比較できます。'
        : 'USB接続またはモックドライバで端末が検出されると、ここにリアルタイム画面が表示されます。';
  const checklistHtml =
    !isError && !isLoading && !compact
      ? `
        <ul class="cockpit-empty-state__list">
          <li>USBケーブルの接続と端末の画面ロック解除を確認してください。</li>
          <li>Android は USB デバッグ許可、iOS は Web インスペクタ有効化を確認してください。</li>
        </ul>`
      : '';
  const errorDetailHtml = isError
    ? `<p class="cockpit-empty-state__error-detail mono" role="alert">${escapeHtml(errorDetail)}</p>`
    : '';
  const retryLabel = isLoading ? '再読み込み中...' : '再試行';

  return `
    <section
      class="cockpit-empty-state${stateClass}${compactClass}"
      data-empty-surface="${escapeHtml(surface)}"
      data-fleet-status="${escapeHtml(status)}"
      aria-live="${isError ? 'assertive' : 'polite'}"
    >
      <div class="cockpit-empty-state__head">
        <span class="cockpit-empty-state__badge mono">${isError ? 'エラー' : isLoading ? '読み込み中' : '0台'}</span>
        <h2 class="cockpit-empty-state__title">${escapeHtml(heading)}</h2>
      </div>
      <p class="cockpit-empty-state__desc">${escapeHtml(body)}</p>
      ${errorDetailHtml}
      ${checklistHtml}
      <div class="cockpit-empty-state__actions">
        <button
          type="button"
          class="btn btn-primary cockpit-empty-state__retry"
          data-action="retry-devices"
          ${isLoading ? 'disabled aria-busy="true"' : ''}
        >${escapeHtml(retryLabel)}</button>
      </div>
    </section>
  `;
}

function applyGridLayout() {
  const mode = VALID_GRID_LAYOUTS.has(state.gridLayout) ? state.gridLayout : 'fit-all';
  state.gridLayout = mode;
  const count = state.devices.length;
  const isEmpty = count === 0;
  const layoutKey = `${mode}:${count}`;
  if (
    state.renderCache.gridLayoutKey === layoutKey &&
    els.gridView?.getAttribute('data-layout') === mode &&
    els.gridView?.classList.contains('is-empty') === isEmpty
  ) {
    return;
  }
  state.renderCache.gridLayoutKey = layoutKey;
  if (els.gridView) {
    els.gridView.setAttribute('data-layout', mode);
    els.gridView.classList.toggle('is-empty', isEmpty);
    if (isEmpty) {
      els.gridView.style.removeProperty('--grid-cols');
      els.gridView.style.removeProperty('--grid-rows');
    } else if (mode === 'fit-all') {
      const { cols, rows } = computeFitAllGrid(count);
      els.gridView.style.setProperty('--grid-cols', String(cols));
      els.gridView.style.setProperty('--grid-rows', String(rows));
    } else if (mode === 'grid-2x2') {
      els.gridView.style.setProperty('--grid-cols', '2');
      els.gridView.style.setProperty('--grid-rows', '2');
    } else {
      els.gridView.style.removeProperty('--grid-cols');
      els.gridView.style.removeProperty('--grid-rows');
    }
  }
  syncToggleGroupButtons('[data-grid-layout]', (btn) => btn.getAttribute('data-grid-layout') === mode);
  if (els.gridLayoutMeta) {
    if (isEmpty) {
      els.gridLayoutMeta.textContent = '0台';
    } else if (mode === 'fit-all') {
      const { cols, rows } = computeFitAllGrid(count);
      els.gridLayoutMeta.textContent = `${count}台 · 俯瞰 ${cols}×${rows}`;
    } else if (mode === 'grid-2x2') {
      els.gridLayoutMeta.textContent = `${count}台 · 2×2`;
    } else {
      els.gridLayoutMeta.textContent = `${count}台 · 横1列`;
    }
  }
  requestAnimationFrame(() => syncPreviewOverlayBounds(els.gridView));
}

const GRID_LAYOUT_CYCLE = ['fit-all', 'grid-2x2', 'row-scroll'];

function setGridLayout(mode) {
  if (!VALID_GRID_LAYOUTS.has(mode)) return;
  state.gridLayout = mode;
  saveGridLayout(mode);
  applyGridLayout();
}

function setCockpitMode(nextMode) {
  if (!VALID_COCKPIT_MODES.has(nextMode)) return;
  const prevMode = state.mode;
  state.mode = nextMode;
  const targetBtn = document.querySelector(`[data-mode="${nextMode}"]`);
  if (targetBtn) {
    syncToggleGroupButtons('[data-mode]', targetBtn);
  }
  if (nextMode !== 'overview') {
    if (state.overviewTapAimSerial) {
      state.overviewTapAimSerial = null;
    }
    if (imageViewerState.open) {
      closeImageViewer({ restoreFocus: false });
    }
  }
  if (nextMode !== 'qa') {
    if (state.view === 'compare') {
      state.view = 'grid';
      const gridBtn = document.querySelector('[data-view="grid"]');
      if (gridBtn) {
        syncToggleGroupButtons('[data-view]', gridBtn);
      }
    }
    if (prevMode === 'qa') {
      clearVisualQaOverlays(null, { localOnly: true, silent: true });
    }
  }
  if (prevMode !== nextMode) {
    if (nextMode === 'overview') {
      setActiveInspectorTab('live-touch');
      state.openAccordions['visual-qa'] = false;
      state.openAccordions['live-touch'] = true;
    } else if (nextMode === 'qa') {
      setActiveInspectorTab('visual-qa');
      state.openAccordions['visual-qa'] = true;
    } else if (nextMode === 'fleet') {
      setActiveInspectorTab('fleet-job');
      state.openAccordions['visual-qa'] = false;
      state.openAccordions['fleet-job'] = true;
    }
  }
  renderAll();
  scheduleStickyTopOffsetSync();
}

function setViewMode(nextView) {
  if (nextView !== 'grid' && nextView !== 'compare') return;
  if (nextView === 'compare' && state.mode !== 'qa') return;
  state.view = nextView;
  const targetBtn = document.querySelector(`[data-view="${nextView}"]`);
  if (targetBtn) {
    syncToggleGroupButtons('[data-view]', targetBtn);
  }
  if (
    nextView === 'compare' &&
    window.matchMedia?.(COMPACT_CHROME_MEDIA_QUERY)?.matches &&
    state.mobileChromeExpanded
  ) {
    setMobileChromeExpanded(false);
  }
  renderAll();
}

function shouldBlockGlobalStreamDeckShortcut() {
  if (els.auditModal?.open || els.notifyModal?.open || els.watchersModal?.open) return true;
  if (state.liveTouchOpenPopover) return true;
  const activeEl = document.activeElement;
  if (
    activeEl instanceof Element &&
    (activeEl.matches('input, textarea, select') || activeEl.isContentEditable)
  ) {
    return true;
  }
  return false;
}

function handleGlobalStreamDeckShortcut(payload) {
  if (!payload || typeof payload !== 'object') return false;
  const { code, ctrlKey, altKey, shiftKey, metaKey } = payload;
  if (!ctrlKey || !altKey || !shiftKey || metaKey) return false;
  if (typeof code !== 'string' || !code) return false;

  if (code.startsWith('Digit')) {
    const digit = Number(code.slice(5));
    if (Number.isInteger(digit) && digit >= 1 && digit <= 9) {
      const dev = state.devices[digit - 1];
      if (dev) {
        switchLiveTouchDevice(dev);
      }
      return true;
    }
    if (digit === 0) {
      if (els.liveTouchModal?.open) {
        closeLiveTouchModal();
      }
      return true;
    }
  }

  if (code === 'KeyL') {
    const current = VALID_GRID_LAYOUTS.has(state.gridLayout) ? state.gridLayout : 'fit-all';
    const nextIdx = (GRID_LAYOUT_CYCLE.indexOf(current) + 1) % GRID_LAYOUT_CYCLE.length;
    setGridLayout(GRID_LAYOUT_CYCLE[nextIdx]);
    return true;
  }
  if (code === 'KeyF') {
    setGridLayout('fit-all');
    return true;
  }
  if (code === 'KeyG') {
    setGridLayout('grid-2x2');
    return true;
  }
  if (code === 'KeyR') {
    setGridLayout('row-scroll');
    return true;
  }
  if (code === 'KeyM') {
    if (state.view === 'compare') {
      setViewMode('grid');
    } else {
      if (state.mode !== 'qa') {
        setCockpitMode('qa');
      }
      setViewMode('compare');
    }
    return true;
  }
  if (code === 'KeyO') {
    setCockpitMode('overview');
    return true;
  }
  if (code === 'KeyQ') {
    setCockpitMode('qa');
    return true;
  }
  if (code === 'KeyD') {
    setCockpitMode('fleet');
    return true;
  }

  return false;
}

const OVERVIEW_QUICK_ACTION_COOLDOWN_MS = 600;
const OVERVIEW_QUICK_ACTIONS = Object.freeze([
  { action: 'f5', label: 'F5', keycode: 'KEYCODE_F5', title: 'F5（再読み込み）を送信' },
  { action: 'page_up', label: 'PgUp', keycode: 'KEYCODE_PAGE_UP', title: 'Page Up を送信' },
  { action: 'page_down', label: 'PgDn', keycode: 'KEYCODE_PAGE_DOWN', title: 'Page Down を送信' },
  { action: 'shot', label: 'Shot', keycode: null, title: '表示中のプレビュー画像を保存' },
  { action: 'tap', label: 'Tap', keycode: null, title: '保存済み座標をタップ（右クリック/Shiftで再設定）' },
]);
const overviewQuickActionCooldowns = new Map();

function canSendOverviewKeyevent(dev) {
  if (!dev) return false;
  return hasDeviceCapability(dev, 'keyevent');
}

function mimeTypeToImageExt(mimeType) {
  const mime = String(mimeType || '').split(';')[0].trim().toLowerCase();
  if (mime === 'image/png') return 'png';
  if (mime === 'image/jpeg' || mime === 'image/jpg') return 'jpg';
  if (mime === 'image/webp') return 'webp';
  return 'webp';
}

function formatDownloadTimestamp(date = new Date()) {
  const pad = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}_${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`;
}

async function resolvePreviewDownloadSrcAndExt(serial) {
  let src = state.previewObjectUrls[serial] || '';
  if (!src) {
    const img = document.querySelector(
      `.device-card[data-serial="${CSS.escape(serial)}"] img[data-preview-serial]`
    );
    const candidate = img?.currentSrc || img?.getAttribute('src') || '';
    if (candidate.startsWith('blob:') || candidate.startsWith('data:')) {
      src = candidate;
    }
  }
  if (!src) return null;

  let mimeType = state.previewMimeTypes[serial] || '';
  if (!mimeType && src.startsWith('data:')) {
    const match = src.match(/^data:([^;,]+)/i);
    mimeType = match ? match[1] : '';
  }
  return { src, ext: mimeTypeToImageExt(mimeType) };
}

async function loadImageSourceForCanvas(src, existingImg = null) {
  if (
    existingImg instanceof HTMLImageElement &&
    existingImg.complete &&
    existingImg.naturalWidth > 0 &&
    existingImg.naturalHeight > 0 &&
    (existingImg.currentSrc === src || existingImg.getAttribute('src') === src)
  ) {
    return { source: existingImg, width: existingImg.naturalWidth, height: existingImg.naturalHeight, cleanup: () => {} };
  }
  const img = new Image();
  img.src = src;
  if (typeof img.decode === 'function') {
    await img.decode();
  } else {
    await new Promise((resolve, reject) => {
      img.addEventListener('load', () => resolve(), { once: true });
      img.addEventListener('error', () => reject(new Error('image load failed')), { once: true });
    });
  }
  if (!img.naturalWidth || !img.naturalHeight) {
    throw new Error('empty image dimensions');
  }
  return { source: img, width: img.naturalWidth, height: img.naturalHeight, cleanup: () => {} };
}

async function convertPreviewSrcToPngBlob(src, existingImg = null) {
  const loaded = await loadImageSourceForCanvas(src, existingImg);
  try {
    const canvas = document.createElement('canvas');
    canvas.width = loaded.width;
    canvas.height = loaded.height;
    const ctx = canvas.getContext('2d');
    if (!ctx) {
      throw new Error('canvas 2d context unavailable');
    }
    ctx.drawImage(loaded.source, 0, 0, loaded.width, loaded.height);
    const pngBlob = await new Promise((resolve) => {
      canvas.toBlob((blob) => resolve(blob), 'image/png');
    });
    if (!pngBlob) {
      throw new Error('canvas.toBlob returned null');
    }
    return pngBlob;
  } finally {
    loaded.cleanup();
  }
}

function triggerAnchorDownload(href, filename) {
  const a = document.createElement('a');
  a.href = href;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function downloadDisplayedCardPreview(dev) {
  const resolved = await resolvePreviewDownloadSrcAndExt(dev.serial);
  if (!resolved) {
    showToast(`${dev.name}: 表示中のプレビュー画像がありません`, 'warn');
    return;
  }
  const cardImg = document.querySelector(
    `.device-card[data-serial="${CSS.escape(dev.serial)}"] img[data-preview-serial]`
  );
  const safeSerial =
    String(dev.serial).replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^_+|_+$/g, '') || 'device';
  const baseName = `${safeSerial}_${formatDownloadTimestamp()}`;
  const isAlreadyPng = resolved.ext === 'png';

  if (!isAlreadyPng) {
    try {
      const pngBlob = await convertPreviewSrcToPngBlob(resolved.src, cardImg);
      const pngUrl = URL.createObjectURL(pngBlob);
      triggerAnchorDownload(pngUrl, `${baseName}.png`);
      setTimeout(() => URL.revokeObjectURL(pngUrl), 1000);
      showToast(`${dev.name} の表示中画像を PNG で保存しました`, 'pass');
      return;
    } catch {
      triggerAnchorDownload(resolved.src, `${baseName}.${resolved.ext}`);
      showToast(
        `${dev.name}: PNG変換に失敗したため ${resolved.ext.toUpperCase()} で保存しました`,
        'warn'
      );
      return;
    }
  }

  triggerAnchorDownload(resolved.src, `${baseName}.png`);
  showToast(`${dev.name} の表示中画像を PNG で保存しました`, 'pass');
}

let overviewDiffCanvas = null;
let overviewDiffCtx = null;

function getOverviewDiffContext() {
  if (overviewDiffCtx) return overviewDiffCtx;
  const canvas = document.createElement('canvas');
  canvas.width = OVERVIEW_DIFF_GRID_SIZE;
  canvas.height = OVERVIEW_DIFF_GRID_SIZE;
  overviewDiffCanvas = canvas;
  overviewDiffCtx = canvas.getContext('2d', { willReadFrequently: true });
  return overviewDiffCtx;
}

function formatDiffPct(pct) {
  const safe = Math.min(100, Math.max(0, Number(pct) || 0));
  if (safe === 0) return '0%';
  if (safe < 10) return `${safe.toFixed(1)}%`;
  return `${Math.round(safe)}%`;
}

function formatDiffElapsed(tsMs, nowMs = Date.now()) {
  if (!tsMs) return '';
  const sec = Math.max(0, Math.floor((nowMs - tsMs) / 1000));
  if (sec < 3) return 'たった今';
  if (sec < 60) return `${sec}s前`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m前`;
  return `${Math.floor(sec / 3600)}h前`;
}

function buildCardDiffViewModel(dev) {
  const serial = dev?.serial || '';
  const name = dev?.name || serial;
  const enabled = isOverviewDiffEnabled(serial);
  if (!enabled) {
    return {
      enabled: false,
      pct: 0,
      barWidth: 0,
      stateClass: ' is-off',
      metaText: 'OFF',
      title: `${name}: 画面差分監視 OFF（クリックで ON）`,
    };
  }
  const metric = state.previewDiffMetrics[serial];
  if (!metric || !metric.hasBaseline) {
    return {
      enabled: true,
      pct: 0,
      barWidth: 0,
      stateClass: ' is-idle',
      metaText: '待機',
      title: `${name}: 画面差分監視 ON（初回フレーム待機中）`,
    };
  }
  const pct = Math.min(100, Math.max(0, Number(metric.pct) || 0));
  const nowMs = Date.now();
  const isRecent =
    metric.lastChangedAt > 0 && nowMs - metric.lastChangedAt < OVERVIEW_DIFF_RECENT_MS;
  const isChanged = pct >= OVERVIEW_DIFF_HIGHLIGHT_PCT || isRecent;
  const elapsed = formatDiffElapsed(metric.lastChangedAt, nowMs);
  const pctText = formatDiffPct(pct);
  const metaText =
    pct >= OVERVIEW_DIFF_HIGHLIGHT_PCT
      ? `${pctText} · ${elapsed || 'たった今'}`
      : elapsed || pctText;
  const titleDetail = elapsed ? `${pctText}（最終変化: ${elapsed}）` : `${pctText}（変化なし）`;
  return {
    enabled: true,
    pct,
    barWidth: pct,
    stateClass: isChanged ? ' is-changed' : '',
    metaText,
    title: `${name}: 画面変化 ${titleDetail}`,
  };
}

function buildCardTapOverlayInnerHtml(serial) {
  const target = state.overviewTapTargets[serial];
  if (!target) return '';
  const leftPct = (target.xNorm * 100).toFixed(2);
  const topPct = (target.yNorm * 100).toFixed(2);
  return `<span class="card-tap-marker" style="left: ${leftPct}%; top: ${topPct}%;" aria-hidden="true"><svg class="card-tap-marker__icon" width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M0 0L13.2 5.8L7.3 7.3L5.8 13.2L0 0Z" fill="#ff4d4f" stroke="#ffffff" stroke-width="1.2" stroke-linejoin="round"/></svg></span>`;
}

function buildCardExpandBtnHtml(dev) {
  const serial = dev?.serial || '';
  return `<button type="button" class="card-expand-btn" data-card-expand="${escapeHtml(serial)}" aria-label="画像を拡大表示" title="画像を拡大表示">⤢</button>`;
}

function buildCardTapOverlayHtml(dev) {
  const serial = dev?.serial || '';
  const isAiming = state.overviewTapAimSerial === serial;
  return `<div class="card-tap-overlay${isAiming ? ' is-aiming' : ''}" data-card-tap-overlay="${escapeHtml(serial)}">${buildCardTapOverlayInnerHtml(serial)}</div>`;
}

function syncCardTapOverlayDom(serial) {
  if (!serial) return;
  const card = els.gridView?.querySelector(`.device-card[data-serial="${CSS.escape(serial)}"]`);
  if (!card) return;
  const isAiming = state.overviewTapAimSerial === serial;
  card.classList.toggle('is-tap-aiming', isAiming);
  const overlay = card.querySelector('.card-tap-overlay');
  if (overlay) {
    overlay.classList.toggle('is-aiming', isAiming);
    const nextInner = buildCardTapOverlayInnerHtml(serial);
    if (overlay.innerHTML !== nextInner) {
      overlay.innerHTML = nextInner;
    }
    const frame = card.querySelector('.preview-frame');
    if (frame) {
      syncPreviewOverlayForFrame(frame);
    }
  }
  const tapBtn = card.querySelector('[data-card-quick-action="tap"]');
  if (tapBtn) {
    const target = state.overviewTapTargets[serial];
    tapBtn.classList.toggle('has-target', Boolean(target));
    tapBtn.classList.toggle('is-aiming', isAiming);
    tapBtn.setAttribute('data-has-target', target ? '1' : '0');
    const dev = state.devices.find((d) => d.serial === serial);
    const devName = dev?.name || serial;
    const detail = target
      ? `座標 (${Math.round(target.xNorm * 100)}%, ${Math.round(target.yNorm * 100)}%) をタップ（右クリック/Shiftで再設定）`
      : '座標未設定（クリックで照準モード）';
    tapBtn.title = `${devName}: ${detail}`;
    tapBtn.setAttribute('aria-label', `${devName}: ${detail}`);
  }
  const aimBtn = card.querySelector('[data-card-tap-aim]');
  if (aimBtn) {
    aimBtn.classList.toggle('is-active', isAiming);
    aimBtn.setAttribute('aria-pressed', isAiming ? 'true' : 'false');
  }
}

function enterOverviewTapAimMode(serial) {
  if (!serial || state.mode !== 'overview') return;
  const prev = state.overviewTapAimSerial;
  state.overviewTapAimSerial = serial;
  if (prev && prev !== serial) {
    syncCardTapOverlayDom(prev);
  }
  syncCardTapOverlayDom(serial);
  showToast('狙う場所をクリックして座標を保存してください', 'info');
}

function exitOverviewTapAimMode({ notify = false } = {}) {
  const prev = state.overviewTapAimSerial;
  if (!prev) return;
  state.overviewTapAimSerial = null;
  syncCardTapOverlayDom(prev);
  if (notify) {
    showToast('照準モードをキャンセルしました', 'info');
  }
}

function toggleOverviewTapAimMode(serial) {
  if (!serial || state.mode !== 'overview') return;
  if (state.overviewTapAimSerial === serial) {
    exitOverviewTapAimMode({ notify: true });
    return;
  }
  enterOverviewTapAimMode(serial);
}

function handleOverviewTapAimPick(overlayEl, event) {
  const serial = overlayEl.getAttribute('data-card-tap-overlay') || '';
  if (!serial || state.overviewTapAimSerial !== serial) return;
  const card = overlayEl.closest('.device-card');
  const img = card?.querySelector('img[data-preview-serial]');
  let point = img ? getContainedImagePoint(img, event.clientX, event.clientY, { clamp: true }) : null;
  if (!point) {
    const rect = overlayEl.getBoundingClientRect();
    if (!rect || rect.width <= 0 || rect.height <= 0) return;
    point = {
      x: Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)),
      y: Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height)),
    };
  }
  const normalized = normalizeTapTarget({ xNorm: point.x, yNorm: point.y });
  if (!normalized) return;
  state.overviewTapTargets[serial] = normalized;
  saveTapTargets(state.overviewTapTargets);
  state.overviewTapAimSerial = null;
  syncCardTapOverlayDom(serial);
  const dev = state.devices.find((d) => d.serial === serial);
  const label = dev?.name || serial;
  showToast(
    `${label}: Tap 座標を保存しました (${Math.round(normalized.xNorm * 100)}%, ${Math.round(normalized.yNorm * 100)}%)`,
    'pass'
  );
}

function buildCardDiffHtml(dev) {
  const vm = buildCardDiffViewModel(dev);
  const isAiming = state.overviewTapAimSerial === dev.serial;
  return `
    <div class="card-diff mono${vm.stateClass}" data-diff-serial="${escapeHtml(dev.serial)}" title="${escapeHtml(vm.title)}">
      <button type="button" class="card-diff__toggle${vm.enabled ? ' is-on' : ' is-off'}" data-card-diff-toggle="${escapeHtml(dev.serial)}" aria-pressed="${vm.enabled ? 'true' : 'false'}" aria-label="${escapeHtml(dev.name)} の画面差分監視を${vm.enabled ? 'OFF' : 'ON'}にする" title="${vm.enabled ? '差分監視 ON（クリックで OFF）' : '差分監視 OFF（クリックで ON）'}">${vm.enabled ? 'Δ' : 'OFF'}</button>
      <div class="card-diff__bar" role="progressbar" aria-label="${escapeHtml(dev.name)} 画面変化率" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(vm.pct)}">
        <div class="card-diff__fill" style="width: ${vm.barWidth}%"></div>
      </div>
      <span class="card-diff__meta">${escapeHtml(vm.metaText)}</span>
      <button type="button" class="card-diff__aim-btn${isAiming ? ' is-active' : ''}" data-card-tap-aim="${escapeHtml(dev.serial)}" aria-pressed="${isAiming ? 'true' : 'false'}" aria-label="${escapeHtml(dev.name)} の Tap 照準を設定" title="Tap 照準を設定 / 解除">⌖</button>
    </div>`;
}

function updateCardDiffDom(serial) {
  if (!serial || state.mode !== 'overview') return;
  const dev = state.devices.find((d) => d.serial === serial);
  if (!dev) return;
  const container = els.gridView?.querySelector(
    `.card-diff[data-diff-serial="${CSS.escape(serial)}"]`
  );
  if (!container) return;
  const vm = buildCardDiffViewModel(dev);
  container.className = `card-diff mono${vm.stateClass}`;
  container.title = vm.title;
  const toggleBtn = container.querySelector('.card-diff__toggle');
  if (toggleBtn) {
    toggleBtn.className = `card-diff__toggle${vm.enabled ? ' is-on' : ' is-off'}`;
    toggleBtn.setAttribute('aria-pressed', vm.enabled ? 'true' : 'false');
    toggleBtn.setAttribute(
      'aria-label',
      `${dev.name} の画面差分監視を${vm.enabled ? 'OFF' : 'ON'}にする`
    );
    toggleBtn.title = vm.enabled ? '差分監視 ON（クリックで OFF）' : '差分監視 OFF（クリックで ON）';
    toggleBtn.textContent = vm.enabled ? 'Δ' : 'OFF';
  }
  const barEl = container.querySelector('.card-diff__bar');
  if (barEl) {
    barEl.setAttribute('aria-valuenow', String(Math.round(vm.pct)));
  }
  const fillEl = container.querySelector('.card-diff__fill');
  if (fillEl) {
    fillEl.style.width = `${vm.barWidth}%`;
  }
  const metaEl = container.querySelector('.card-diff__meta');
  if (metaEl && metaEl.textContent !== vm.metaText) {
    metaEl.textContent = vm.metaText;
  }
}

function computeOverviewFrameDiff(serial, imageEl) {
  if (!serial || state.mode !== 'overview' || !isOverviewDiffEnabled(serial)) {
    return;
  }
  if (!imageEl || !imageEl.naturalWidth || !imageEl.naturalHeight) {
    return;
  }
  const ctx = getOverviewDiffContext();
  if (!ctx || !overviewDiffCanvas) return;

  const size = OVERVIEW_DIFF_GRID_SIZE;
  let pixels;
  try {
    ctx.drawImage(imageEl, 0, 0, size, size);
    pixels = ctx.getImageData(0, 0, size, size).data;
  } catch {
    return;
  }

  const curr = new Uint8Array(size * size);
  for (let i = 0, p = 0; i < curr.length; i += 1, p += 4) {
    curr[i] = (pixels[p] * 77 + pixels[p + 1] * 150 + pixels[p + 2] * 29) >> 8;
  }

  const prev = state.previewDiffFrames[serial];
  state.previewDiffFrames[serial] = curr;
  if (!prev) {
    state.previewDiffMetrics[serial] = { pct: 0, hasBaseline: true, lastChangedAt: 0 };
    updateCardDiffDom(serial);
    return;
  }

  const startIdx = OVERVIEW_DIFF_TOP_SKIP_ROWS * size;
  const total = curr.length - startIdx;
  let changed = 0;
  for (let i = startIdx; i < curr.length; i += 1) {
    if (Math.abs(curr[i] - prev[i]) > OVERVIEW_DIFF_PIXEL_THRESHOLD) {
      changed += 1;
    }
  }
  const pct = total > 0 ? Math.round((changed / total) * 1000) / 10 : 0;
  const prevMetric = state.previewDiffMetrics[serial];
  const lastChangedAt =
    pct >= OVERVIEW_DIFF_HIGHLIGHT_PCT ? Date.now() : prevMetric?.lastChangedAt || 0;
  state.previewDiffMetrics[serial] = { pct, hasBaseline: true, lastChangedAt };
  updateCardDiffDom(serial);
}

function toggleOverviewDiff(serial) {
  if (!serial) return;
  const nextEnabled = !isOverviewDiffEnabled(serial);
  state.previewDiffEnabled[serial] = nextEnabled;
  saveDiffEnabledMap(state.previewDiffEnabled);

  if (!nextEnabled) {
    delete state.previewDiffFrames[serial];
    delete state.previewDiffMetrics[serial];
    updateCardDiffDom(serial);
    return;
  }

  updateCardDiffDom(serial);
  const cardImg = els.gridView?.querySelector(
    `.device-card[data-serial="${CSS.escape(serial)}"] img[data-preview-serial]`
  );
  if (cardImg instanceof HTMLImageElement && cardImg.complete && cardImg.naturalWidth > 0) {
    computeOverviewFrameDiff(serial, cardImg);
  }
}

function buildOverviewQuickActionsHtml(dev) {
  const canKeyevent = canSendOverviewKeyevent(dev);
  return OVERVIEW_QUICK_ACTIONS.map((spec) => {
    if (spec.action === 'tap') {
      const target = state.overviewTapTargets[dev.serial];
      const isAiming = state.overviewTapAimSerial === dev.serial;
      const cls = `btn btn-secondary btn-sm card-quick-btn card-quick-btn--tap${target ? ' has-target' : ''}${isAiming ? ' is-aiming' : ''}`;
      const detail = target
        ? `座標 (${Math.round(target.xNorm * 100)}%, ${Math.round(target.yNorm * 100)}%) をタップ（右クリック/Shiftで再設定）`
        : '座標未設定（クリックで照準モード）';
      const labelTitle = `${dev.name}: ${detail}`;
      return `<button type="button" class="${cls}" data-card-quick-action="tap" data-serial="${escapeHtml(dev.serial)}" data-has-target="${target ? '1' : '0'}" aria-label="${escapeHtml(labelTitle)}" title="${escapeHtml(labelTitle)}">${spec.label}</button>`;
    }
    const isUnsupported = Boolean(spec.keycode) && !canKeyevent;
    const ariaDisabled = isUnsupported ? ' aria-disabled="true"' : '';
    const extraClass = isUnsupported ? ' is-unsupported' : '';
    const labelTitle = isUnsupported
      ? `${dev.name}: ${spec.label} はこの端末では非対応です`
      : `${dev.name}: ${spec.title}`;
    return `<button type="button" class="btn btn-secondary btn-sm card-quick-btn${extraClass}" data-card-quick-action="${spec.action}" data-serial="${escapeHtml(dev.serial)}" aria-label="${escapeHtml(labelTitle)}" title="${escapeHtml(labelTitle)}"${ariaDisabled}>${spec.label}</button>`;
  }).join('');
}

async function handleOverviewQuickAction(buttonEl, { shiftKey = false } = {}) {
  if (!(buttonEl instanceof HTMLButtonElement)) return;
  const serial = buttonEl.getAttribute('data-serial') || '';
  const action = buttonEl.getAttribute('data-card-quick-action') || '';
  const spec = OVERVIEW_QUICK_ACTIONS.find((item) => item.action === action);
  const dev = state.devices.find((d) => d.serial === serial);
  if (!serial || !spec || !dev) return;

  if (action === 'tap') {
    if (shiftKey) {
      toggleOverviewTapAimMode(serial);
      return;
    }
    const target = state.overviewTapTargets[serial];
    if (!target) {
      enterOverviewTapAimMode(serial);
      return;
    }
    const cooldownKey = `${serial}\0tap`;
    const now = Date.now();
    const until = overviewQuickActionCooldowns.get(cooldownKey) || 0;
    if (now < until || buttonEl.disabled) {
      return;
    }
    overviewQuickActionCooldowns.set(cooldownKey, now + OVERVIEW_QUICK_ACTION_COOLDOWN_MS);

    buttonEl.disabled = true;
    buttonEl.setAttribute('aria-busy', 'true');
    try {
      const encodedSerial = encodeURIComponent(serial);
      if (isIosDevice(dev)) {
        await apiPost(`/api/devices/${encodedSerial}/wda/tap`, {
          x: target.xNorm,
          y: target.yNorm,
        });
      } else {
        await apiPost(`/api/devices/${encodedSerial}/touch`, {
          x_pct: Number((target.xNorm * 100).toFixed(1)),
          y_pct: Number((target.yNorm * 100).toFixed(1)),
        });
      }
      showToast(
        `${dev.name}: Tap を送信しました (${Math.round(target.xNorm * 100)}%, ${Math.round(target.yNorm * 100)}%)`,
        'pass'
      );
      await refreshDevicePreview(serial);
    } catch (err) {
      showToast(`${dev.name}: Tap 送信失敗: ${err.message}`, 'fail');
    } finally {
      buttonEl.disabled = false;
      buttonEl.removeAttribute('aria-busy');
    }
    return;
  }

  if (spec.keycode && !canSendOverviewKeyevent(dev)) {
    const osLabel = dev.platform || dev.os || '非対応OS';
    showToast(`${dev.name}: ${spec.label} はこの端末では非対応です (${osLabel})`, 'warn');
    return;
  }

  const cooldownKey = `${serial}\0${action}`;
  const now = Date.now();
  const until = overviewQuickActionCooldowns.get(cooldownKey) || 0;
  if (now < until || buttonEl.disabled) {
    return;
  }
  overviewQuickActionCooldowns.set(cooldownKey, now + OVERVIEW_QUICK_ACTION_COOLDOWN_MS);

  if (action === 'shot') {
    await downloadDisplayedCardPreview(dev);
    return;
  }

  buttonEl.disabled = true;
  buttonEl.setAttribute('aria-busy', 'true');
  try {
    const res = await apiPost(`/api/devices/${encodeURIComponent(serial)}/keyevent`, {
      keycode: spec.keycode,
    });
    if (res?.status === 'skipped_push_app') {
      const pkg = String(res.package || '');
      const appLabel = pkg.toLowerCase() === 'com.discord' ? 'Discord' : pkg || 'このアプリ';
      showToast(`${appLabel} はプッシュ更新のため ${spec.label} 不要です`, 'info');
      return;
    }
    if (typeof res?.status === 'string' && res.status.startsWith('unsupported')) {
      showToast(`${dev.name}: ${spec.label} は非対応です (${res.reason || res.status})`, 'warn');
      return;
    }
    showToast(`${dev.name}: ${spec.label} を送信しました`, 'pass');
    await refreshDevicePreview(serial);
  } catch (err) {
    showToast(`${dev.name}: ${spec.label} 送信失敗: ${err.message}`, 'fail');
  } finally {
    buttonEl.disabled = false;
    buttonEl.removeAttribute('aria-busy');
  }
}

function buildGridCardViewModel(dev) {
  const isSelected = dev.serial === state.selectedSerial;
  const st = statusMeta(dev);
  const job = state.jobs.find((j) => j.serial === dev.serial);
  const shotUrl = getPreviewSrc(dev.serial);
  const consoleErrors = dev.console_errors || 0;
  const qaIssues = dev.qa_issues || [];
  const hasQaError = qaIssues.some((issue) => issue.severity === 'error');
  const errCls = consoleErrors > 0 ? ' is-fail' : '';
  const qaCls = hasQaError ? ' is-fail' : qaIssues.length > 0 ? ' is-warn' : '';
  const proto = shortProtocolLabel(dev.protocol);

  const fleetJobTitle = job?.title || dev.active_job || 'Idle';
  const fleetJobLayer = job?.layer || 'deterministic';
  const fleetJobProgress = job ? `${job.progress}% (${job.status})` : '0% (ready)';
  const fleetLockLabel = dev.lock_state?.locked ? 'LOCKED' : 'FREE';

  const metricsInnerHtml =
    state.mode === 'fleet'
      ? `
              <div class="metric-pill"><span class="metric-pill__k">Job</span><span class="metric-pill__v" title="${escapeHtml(fleetJobTitle)}">${escapeHtml(fleetJobTitle)}</span></div>
              <div class="metric-pill"><span class="metric-pill__k">Layer</span><span class="metric-pill__v" title="${escapeHtml(fleetJobLayer)}">${escapeHtml(fleetJobLayer)}</span></div>
              <div class="metric-pill"><span class="metric-pill__k">Prog</span><span class="metric-pill__v" title="${escapeHtml(fleetJobProgress)}">${escapeHtml(fleetJobProgress)}</span></div>
              <div class="metric-pill"><span class="metric-pill__k">Lock</span><span class="metric-pill__v" title="${escapeHtml(fleetLockLabel)}">${escapeHtml(fleetLockLabel)}</span></div>
            `
      : state.mode === 'overview'
        ? buildOverviewQuickActionsHtml(dev)
        : `
              <div class="metric-pill"><span class="metric-pill__k">${escapeHtml(proto)}</span><span class="metric-pill__v">${dev.latency_ms}ms</span></div>
              <div class="metric-pill"><span class="metric-pill__k">ERR</span><span class="metric-pill__v${errCls}">${consoleErrors}</span></div>
              <div class="metric-pill"><span class="metric-pill__k">QA</span><span class="metric-pill__v${qaCls}">${qaIssues.length}</span></div>
              <div class="metric-pill"><span class="metric-pill__k">LCP</span><span class="metric-pill__v">${dev.lcp_sec.toFixed(1)}s</span></div>
            `;

  const footerText =
    state.mode === 'fleet'
      ? job?.logs?.[job.logs.length - 1] || dev.current_url
      : dev.current_url;
  const bboxesHtml = state.mode === 'qa' ? renderBboxesHtml(qaIssues, dev) : '';
  const subLead = getAutomationMetricText(dev.serial) || dev.browser;
  const subText = `${subLead} · ${dev.viewport}`;
  const watcherBadgeHtml = buildTileWatcherBadgesHtml(dev.serial);
  const cardSig = [
    state.mode,
    isSelected ? '1' : '0',
    dev.name,
    subText,
    dev.width || 0,
    dev.height || 0,
    st.cls,
    st.label,
    watcherBadgeHtml,
    metricsInnerHtml,
    footerText,
    bboxesHtml,
  ].join('\0');

  return {
    isSelected,
    st,
    shotUrl,
    subText,
    watcherBadgeHtml,
    metricsInnerHtml,
    footerText,
    bboxesHtml,
    cardSig,
  };
}

function renderGrid() {
  applyGridLayout();

  if (state.devices.length === 0) {
    const emptySig = `${state.fleetStatus}\0${state.fleetError || ''}`;
    if (
      els.gridView &&
      (els.gridView.dataset.renderedMode !== '__empty__' ||
        els.gridView.dataset.emptySig !== emptySig)
    ) {
      els.gridView.innerHTML = buildFleetEmptyStateHtml({ surface: 'grid' });
      els.gridView.dataset.renderedMode = '__empty__';
      els.gridView.dataset.emptySig = emptySig;
      state.renderCache.gridCardSigs = {};
      state.renderCache.gridCardBboxSigs = {};
      syncGridCardVisibilityObserver({ reset: true });
    }
    return;
  }

  if (els.gridView?.dataset.emptySig) {
    delete els.gridView.dataset.emptySig;
  }

  const existingCards = els.gridView ? Array.from(els.gridView.children) : [];
  const canPatchInPlace =
    els.gridView?.dataset.renderedMode === state.mode &&
    existingCards.length === state.devices.length &&
    state.devices.every(
      (dev, idx) => existingCards[idx]?.getAttribute('data-serial') === dev.serial
    );

  if (canPatchInPlace) {
    for (let idx = 0; idx < state.devices.length; idx += 1) {
      const dev = state.devices[idx];
      const card = existingCards[idx];
      const vm = buildGridCardViewModel(dev);
      const img = patchPreviewImageSrc(card, vm.shotUrl);
      if (state.renderCache.gridCardSigs[dev.serial] === vm.cardSig) {
        continue;
      }

      card.classList.toggle('is-selected', vm.isSelected);
      card.setAttribute('aria-current', vm.isSelected ? 'true' : 'false');
      card.setAttribute('aria-label', `${dev.name} (${vm.st.label})`);

      patchPreviewFrameState(card, {
        img, width: dev.width, height: dev.height, alt: `${dev.name} live screen`,
        bboxesHtml: vm.bboxesHtml, bboxCache: state.renderCache.gridCardBboxSigs,
        cacheKey: dev.serial, frameSelector: '.preview-frame',
      });

      const nameEl = card.querySelector('.device-name');
      if (nameEl && nameEl.textContent !== dev.name) {
        nameEl.textContent = dev.name;
      }
      const subEl = card.querySelector('.device-sub');
      if (subEl && subEl.textContent !== vm.subText) {
        subEl.textContent = vm.subText;
      }
      patchStatusDot(card, vm.st, '.status-dot');
      const existingWatcherBadges = card.querySelector('.watcher-tile-badge-group');
      if (vm.watcherBadgeHtml) {
        if (existingWatcherBadges) {
          if (existingWatcherBadges.innerHTML !== vm.watcherBadgeHtml) {
            existingWatcherBadges.innerHTML = vm.watcherBadgeHtml;
          }
        } else {
          const statusDot = card.querySelector('.status-dot');
          if (statusDot && statusDot.parentElement) {
            const grp = document.createElement('span');
            grp.className = 'watcher-tile-badge-group';
            grp.innerHTML = vm.watcherBadgeHtml;
            statusDot.parentElement.insertBefore(grp, statusDot);
          }
        }
      } else if (existingWatcherBadges) {
        existingWatcherBadges.remove();
      }
      const metricsEl = card.querySelector('.card-metrics');
      if (metricsEl && metricsEl.innerHTML !== vm.metricsInnerHtml) {
        metricsEl.innerHTML = vm.metricsInnerHtml;
      }
      if (state.mode === 'overview') {
        updateCardDiffDom(dev.serial);
        syncCardTapOverlayDom(dev.serial);
      } else {
        const logEl = card.querySelector('.card-log');
        if (logEl) {
          if (logEl.textContent !== vm.footerText) logEl.textContent = vm.footerText;
          if (logEl.title !== vm.footerText) logEl.title = vm.footerText;
        }
      }
      const fsBtn = card.querySelector('.btn-open-fullscreen');
      const nextFsLabel = `${dev.name} を全画面で操作`;
      if (fsBtn && fsBtn.getAttribute('aria-label') !== nextFsLabel) {
        fsBtn.setAttribute('aria-label', nextFsLabel);
      }

      state.renderCache.gridCardSigs[dev.serial] = vm.cardSig;
    }

    syncGridCardVisibilityObserver({ reset: false });
    enqueueMissingPreviews(getVisiblePreviewSerials);
    return;
  }

  const activeInGrid =
    els.gridView && document.activeElement instanceof HTMLElement && els.gridView.contains(document.activeElement)
      ? captureFocusTarget(document.activeElement)
      : null;

  const nextCardSigs = {};
  const nextBboxSigs = {};

  els.gridView.innerHTML = state.devices
    .map((dev) => {
      const vm = buildGridCardViewModel(dev);
      nextCardSigs[dev.serial] = vm.cardSig;
      nextBboxSigs[dev.serial] = vm.bboxesHtml;
      const selected = vm.isSelected ? ' is-selected' : '';
      const aimingCls =
        state.mode === 'overview' && state.overviewTapAimSerial === dev.serial
          ? ' is-tap-aiming'
          : '';
      const metricsClass =
        state.mode === 'fleet'
          ? 'card-metrics card-metrics--fleet mono'
          : state.mode === 'overview'
            ? 'card-metrics card-metrics--overview-actions mono'
            : 'card-metrics mono';

      return `
        <article class="device-card${selected}${aimingCls}" data-serial="${escapeHtml(dev.serial)}" tabindex="0" aria-current="${vm.isSelected ? 'true' : 'false'}" aria-label="${escapeHtml(dev.name)} (${vm.st.label})">
          <div class="preview-frame">
            <img data-preview-serial="${escapeHtml(dev.serial)}" data-device-width="${dev.width || 0}" data-device-height="${dev.height || 0}" ${vm.shotUrl ? `src="${vm.shotUrl}"` : ''} alt="${escapeHtml(dev.name)} live screen" />
            <div class="preview-overlay-layer" data-overlay-serial="${escapeHtml(dev.serial)}">${vm.bboxesHtml}</div>
            ${buildCardTapOverlayHtml(dev)}
            <div class="action-pulse-layer" data-action-pulse-serial="${escapeHtml(dev.serial)}" aria-hidden="true"></div>
            ${buildCardExpandBtnHtml(dev)}
          </div>
          <div class="device-card__head">
            <div class="device-card__title-line">
              <h2 class="device-name">${escapeHtml(dev.name)}</h2>
              <span class="device-sub mono">${escapeHtml(vm.subText)}</span>
            </div>
            ${vm.watcherBadgeHtml ? `<span class="watcher-tile-badge-group">${vm.watcherBadgeHtml}</span>` : ''}
            <span class="status-dot mono ${vm.st.cls}">${vm.st.label}</span>
          </div>
          <div class="${metricsClass}">${vm.metricsInnerHtml}</div>
          <div class="device-card__footer">
            ${
              state.mode === 'overview'
                ? buildCardDiffHtml(dev)
                : `<div class="card-log mono" title="${escapeHtml(vm.footerText)}">${escapeHtml(vm.footerText)}</div>`
            }
            <button type="button" class="btn btn-info btn-open-fullscreen" data-fullscreen-serial="${escapeHtml(dev.serial)}" aria-label="${escapeHtml(dev.name)} を全画面で操作">全画面で操作</button>
          </div>
        </article>`;
    })
    .join('');

  els.gridView.dataset.renderedMode = state.mode;
  state.renderCache.gridCardSigs = nextCardSigs;
  state.renderCache.gridCardBboxSigs = nextBboxSigs;

  if (activeInGrid) {
    restoreFocusTarget(activeInGrid);
  }

  syncGridCardVisibilityObserver({ reset: true });

  enqueueMissingPreviews(getVisiblePreviewSerials);

  schedulePreviewOverlaySync(els.gridView);
}

function formatDpr(dpr) {
  if (typeof dpr !== 'number' || !Number.isFinite(dpr) || dpr <= 0) return '';
  return Number.isInteger(dpr) ? `${dpr}x` : `${Number(dpr.toFixed(2))}x`;
}

function formatViewportDpr(dev) {
  if (!dev) return '—';
  const w = Number(dev.width);
  const h = Number(dev.height);
  if (w > 0 && h > 0) {
    const dprLabel = formatDpr(dev.dpr);
    return dprLabel ? `${w}×${h} @${dprLabel}` : `${w}×${h}`;
  }
  return dev.viewport || '—';
}

function getDeviceErrorTotals(dev) {
  if (!dev) return { consoleErr: 0, netErr: 0, totalErr: 0 };
  const inspect = state.inspections[dev.serial];
  const consoleErr = inspect
    ? (inspect.console_logs || []).filter((c) => c.level === 'error').length
    : Number(dev.console_errors || 0);
  const netErr = inspect
    ? (inspect.network_logs || []).filter((n) => Number(n.status) >= 400).length
    : Number(dev.network_errors || 0);
  return { consoleErr, netErr, totalErr: consoleErr + netErr };
}

function formatSignedDelta(diff, unit = '', decimals = 0) {
  if (typeof diff !== 'number' || !Number.isFinite(diff)) return '—';
  const rounded = decimals > 0 ? Number(diff.toFixed(decimals)) : Math.round(diff);
  if (rounded === 0) {
    return decimals > 0 ? `±${(0).toFixed(decimals)}${unit}` : `±0${unit}`;
  }
  const sign = rounded > 0 ? '+' : '';
  return `${sign}${decimals > 0 ? rounded.toFixed(decimals) : rounded}${unit}`;
}

function shortDeviceName(dev) {
  if (!dev) return '—';
  return String(dev.name || dev.serial || '—').replace(/\s*\(Mock\)\s*$/, '');
}

function renderCompareSyncScrollButton() {
  if (!els.btnCompareSyncScroll) return;
  const on = Boolean(state.compareSyncScroll);
  els.btnCompareSyncScroll.classList.toggle('is-on', on);
  els.btnCompareSyncScroll.setAttribute('aria-pressed', String(on));
  els.btnCompareSyncScroll.textContent = on ? '同期スクロール: ON' : '同期スクロール: OFF';
}

function formatViewportCompact(dev) {
  if (!dev) return '—';
  const w = Number(dev.width);
  const h = Number(dev.height);
  if (w > 0 && h > 0) {
    return `${w}×${h}`;
  }
  return dev.viewport || '—';
}

function renderCompareDiffStrip(slotDevices) {
  if (!els.compareDiffStrip) return;
  const devices = Array.isArray(slotDevices) ? slotDevices : [];
  const baseDev = devices[0] || null;
  const peers = devices
    .slice(1)
    .map((dev, idx) => ({ dev, slotIdx: idx + 1 }))
    .filter(({ dev }) => Boolean(dev && baseDev && dev.serial !== baseDev.serial));

  let nextHtml;
  if (state.devices.length === 0) {
    if (state.fleetStatus === 'error') {
      nextHtml =
        '<span class="device-sub mono is-fail">端末一覧の取得に失敗しました。再試行してください。</span>';
    } else if (state.fleetStatus === 'loading') {
      nextHtml = '<span class="device-sub mono">端末一覧を読み込み中です...</span>';
    } else {
      nextHtml =
        '<span class="device-sub mono">接続中の端末がありません（0台）。端末を接続して再試行してください。</span>';
    }
  } else if (!baseDev || peers.length === 0) {
    nextHtml =
      '<span class="device-sub mono">比較対象の端末を2台以上選択してください。</span>';
  } else {
    const baseName = shortDeviceName(baseDev);
    const baseVp = formatViewportCompact(baseDev);
    const baseVpFull = formatViewportDpr(baseDev);
    const baseQa = Array.isArray(baseDev.qa_issues) ? baseDev.qa_issues.length : 0;
    const baseErr = getDeviceErrorTotals(baseDev);
    const hasBaseLcp = typeof baseDev.lcp_sec === 'number' && Number.isFinite(baseDev.lcp_sec);
    const baseLcpText = hasBaseLcp ? `${baseDev.lcp_sec.toFixed(1)}s` : '—';

    const targetsHtml = peers
      .map(({ dev: peerDev, slotIdx }) => {
        const peerName = shortDeviceName(peerDev);
        const peerQa = Array.isArray(peerDev.qa_issues) ? peerDev.qa_issues.length : 0;
        const qaDiff = peerQa - baseQa;
        const qaCls = qaDiff === 0 ? 'is-neutral' : qaDiff > 0 ? 'is-warn' : 'is-pass';

        const peerErr = getDeviceErrorTotals(peerDev);
        const errDiff = peerErr.totalErr - baseErr.totalErr;
        const errCls = errDiff === 0 ? 'is-neutral' : errDiff > 0 ? 'is-fail' : 'is-pass';
        const errBreakdown =
          peerErr.totalErr > 0 ? ` (${peerErr.consoleErr}c/${peerErr.netErr}n)` : '';

        const hasPeerLcp =
          typeof peerDev.lcp_sec === 'number' && Number.isFinite(peerDev.lcp_sec);
        const lcpDiff = hasBaseLcp && hasPeerLcp ? peerDev.lcp_sec - baseDev.lcp_sec : null;
        const lcpDeltaText = lcpDiff === null ? '—' : formatSignedDelta(lcpDiff, 's', 1);
        const lcpCls =
          lcpDiff === null || Math.abs(lcpDiff) < 0.05
            ? 'is-neutral'
            : lcpDiff > 0
              ? 'is-warn'
              : 'is-pass';

        const errTitle = `Console + Network errors (${baseName}: ${baseErr.consoleErr}c/${baseErr.netErr}n, ${peerName}: ${peerErr.consoleErr}c/${peerErr.netErr}n)`;

        return `
      <div class="compare-diff-target mono" data-slot="${slotIdx}" data-serial="${escapeHtml(peerDev.serial)}">
        <span class="compare-diff-target__name" title="${escapeHtml(peerDev.name)}">vs ${escapeHtml(peerName)}:</span>
        <span class="compare-diff-pill__delta ${qaCls}" data-diff-metric="qa">QA ${escapeHtml(formatSignedDelta(qaDiff))}</span>
        <span class="compare-diff-sep" aria-hidden="true">·</span>
        <span class="compare-diff-pill__delta ${errCls}" data-diff-metric="errors" title="${escapeHtml(errTitle)}">ERR ${escapeHtml(formatSignedDelta(errDiff))}${escapeHtml(errBreakdown)}</span>
        <span class="compare-diff-sep" aria-hidden="true">·</span>
        <span class="compare-diff-pill__delta ${lcpCls}" data-diff-metric="lcp">LCP ${escapeHtml(lcpDeltaText)}</span>
      </div>`;
      })
      .join('');

    const baseTitle = `${baseDev.name} (${baseVpFull} · ${baseQa} QA · ${baseErr.totalErr} err [${baseErr.consoleErr}c/${baseErr.netErr}n] · LCP ${baseLcpText})`;
    nextHtml = `
    <div class="compare-diff-baseline" data-baseline-serial="${escapeHtml(baseDev.serial)}" title="${escapeHtml(baseTitle)}">
      <span class="compare-diff-baseline__badge">基準</span>
      <span class="compare-diff-baseline__meta mono">${escapeHtml(baseName)} (${escapeHtml(baseVp)} · ${baseQa} QA · ${baseErr.totalErr} err · ${escapeHtml(baseLcpText)})</span>
    </div>
    <div class="compare-diff-targets">${targetsHtml}
    </div>
  `;
  }
  if (state.renderCache.compareDiffHtml === nextHtml) return;
  state.renderCache.compareDiffHtml = nextHtml;
  els.compareDiffStrip.innerHTML = nextHtml;
}

function buildCompareSlotViewModel(slotIdx, serial) {
  const dev = state.devices.find((d) => d.serial === serial);
  const shotUrl = serial ? getPreviewSrc(serial) : '';
  const isSelected = Boolean(serial && serial === state.selectedSerial);
  const st = dev ? statusMeta(dev) : null;
  const errTotals = getDeviceErrorTotals(dev);
  const qaIssues = dev?.qa_issues || [];
  const hasQaError = qaIssues.some((issue) => issue.severity === 'error');
  const consoleCls = errTotals.totalErr > 0 ? ' is-fail' : '';
  const layoutCls = hasQaError ? ' is-fail' : qaIssues.length > 0 ? ' is-warn' : '';
  const lcpLabel =
    typeof dev?.lcp_sec === 'number' && Number.isFinite(dev.lcp_sec)
      ? `${dev.lcp_sec.toFixed(1)}s`
      : '—';
  const latencyLabel =
    typeof dev?.latency_ms === 'number' && Number.isFinite(dev.latency_ms)
      ? `${dev.latency_ms}ms`
      : '—';
  const metricsHtml = dev
    ? `
          <div class="metrics-grid">
            <div class="metric-cell">
              <span class="metric-label">${escapeHtml(dev.protocol || 'Web')}</span>
              <span class="metric-value mono">${escapeHtml(latencyLabel)}</span>
            </div>
            <div class="metric-cell" title="Console + Network errors (${errTotals.consoleErr}c/${errTotals.netErr}n)">
              <span class="metric-label">Errors</span>
              <span class="metric-value mono${consoleCls}">${errTotals.totalErr} err</span>
            </div>
            <div class="metric-cell">
              <span class="metric-label">Layout</span>
              <span class="metric-value mono${layoutCls}">${qaIssues.length} issues</span>
            </div>
            <div class="metric-cell">
              <span class="metric-label">LCP</span>
              <span class="metric-value mono">${escapeHtml(lcpLabel)} · ${state.scrollPercents[serial] ?? dev.scroll_percent ?? 0}%</span>
            </div>
          </div>`
    : '';
  const bboxesHtml = state.mode === 'qa' ? renderBboxesHtml(qaIssues, dev) : '';
  const slotSig = [
    serial,
    isSelected ? '1' : '0',
    dev?.name || '',
    dev?.width || 0,
    dev?.height || 0,
    st?.cls || '',
    st?.label || '',
    metricsHtml,
    bboxesHtml,
  ].join('\0');

  return {
    slotIdx,
    serial,
    dev,
    shotUrl,
    isSelected,
    st,
    metricsHtml,
    bboxesHtml,
    slotSig,
  };
}

function renderCompare() {
  if (state.devices.length === 0) {
    state.compareSerials = [];
    renderCompareSyncScrollButton();
    renderCompareDiffStrip([]);
    const emptySig = `${state.fleetStatus}\0${state.fleetError || ''}`;
    if (els.compareSlots) {
      els.compareSlots.classList.add('is-empty');
      if (
        els.compareSlots.dataset.optionsSig !== '__empty__' ||
        els.compareSlots.dataset.emptySig !== emptySig
      ) {
        els.compareSlots.innerHTML = buildFleetEmptyStateHtml({ surface: 'compare' });
        els.compareSlots.dataset.optionsSig = '__empty__';
        els.compareSlots.dataset.emptySig = emptySig;
        state.renderCache.compareSlotSigs = {};
        state.renderCache.compareSlotBboxSigs = {};
      }
    }
    return;
  }

  if (els.compareSlots) {
    els.compareSlots.classList.remove('is-empty');
    if (els.compareSlots.dataset.emptySig) {
      delete els.compareSlots.dataset.emptySig;
    }
  }

  const activeSerials = new Set(state.devices.map((d) => d.serial));
  state.compareSerials = state.compareSerials.filter(
    (serial) => Boolean(serial) && activeSerials.has(serial)
  );
  if (!state.compareSerials.length && state.devices.length) {
    state.compareSerials = state.devices.slice(0, 3).map((d) => d.serial);
  }
  const usedSerials = new Set(state.compareSerials);
  const slotSerials = [0, 1, 2].map((slotIdx) => {
    const existing = state.compareSerials[slotIdx];
    if (existing) {
      return existing;
    }
    const fallback = state.devices.find((d) => !usedSerials.has(d.serial))?.serial || '';
    if (fallback) {
      usedSerials.add(fallback);
    }
    return fallback;
  });
  state.compareSerials = state.devices.length ? [...slotSerials] : [];

  renderCompareSyncScrollButton();
  const slotDevices = slotSerials.map(
    (serial) => state.devices.find((d) => d.serial === serial) || null
  );
  renderCompareDiffStrip(slotDevices);

  const optionsSig = state.devices
    .map((d) => `${d.serial}\0${d.name}\0${d.viewport}`)
    .join('\n');
  const existingSlots = els.compareSlots ? Array.from(els.compareSlots.children) : [];
  const canPatchInPlace =
    els.compareSlots?.dataset.optionsSig === optionsSig &&
    existingSlots.length === 3 &&
    [0, 1, 2].every(
      (idx) =>
        existingSlots[idx]?.matches('.compare-slot') &&
        existingSlots[idx]?.getAttribute('data-serial') === slotSerials[idx]
    );

  if (canPatchInPlace) {
    for (let slotIdx = 0; slotIdx < 3; slotIdx += 1) {
      const slot = existingSlots[slotIdx];
      const vm = buildCompareSlotViewModel(slotIdx, slotSerials[slotIdx]);
      const img = patchPreviewImageSrc(slot, vm.shotUrl);
      if (state.renderCache.compareSlotSigs[slotIdx] === vm.slotSig) {
        continue;
      }

      slot.classList.toggle('is-selected', vm.isSelected);
      slot.setAttribute('aria-current', vm.isSelected ? 'true' : 'false');
      slot.setAttribute('aria-label', vm.dev?.name || `Compare slot ${slotIdx + 1}`);

      patchStatusDot(slot, vm.st, '.compare-slot__head .status-dot');
      patchPreviewFrameState(slot, {
        img, width: vm.dev?.width, height: vm.dev?.height, alt: vm.dev?.name || vm.serial,
        bboxesHtml: vm.bboxesHtml, bboxCache: state.renderCache.compareSlotBboxSigs,
        cacheKey: slotIdx, frameSelector: '.compare-shot-wrap',
      });

      const existingMetrics = slot.querySelector('.metrics-grid');
      if (vm.metricsHtml) {
        if (existingMetrics) {
          existingMetrics.outerHTML = vm.metricsHtml;
        } else {
          slot.insertAdjacentHTML('beforeend', vm.metricsHtml);
        }
      } else if (existingMetrics) {
        existingMetrics.remove();
      }

      state.renderCache.compareSlotSigs[slotIdx] = vm.slotSig;
    }

    enqueueMissingPreviews(state.compareSerials);
    return;
  }

  let activeCompareSelector = null;
  if (
    els.compareSlots &&
    document.activeElement instanceof HTMLElement &&
    els.compareSlots.contains(document.activeElement)
  ) {
    const active = document.activeElement;
    if (active.matches('.compare-select[data-slot]')) {
      activeCompareSelector = `.compare-select[data-slot="${CSS.escape(active.getAttribute('data-slot') || '')}"]`;
    } else if (active.matches('.compare-slot[data-serial]')) {
      activeCompareSelector = `.compare-slot[data-serial="${CSS.escape(active.getAttribute('data-serial') || '')}"]`;
    }
  }

  const optionsHtml = (selectedSerial) =>
    state.devices
      .map(
        (d) =>
          `<option value="${escapeHtml(d.serial)}"${d.serial === selectedSerial ? ' selected' : ''}>${escapeHtml(d.name)} (${escapeHtml(d.viewport)})</option>`
      )
      .join('');

  const nextSlotSigs = {};
  const nextSlotBboxSigs = {};

  els.compareSlots.innerHTML = [0, 1, 2]
    .map((slotIdx) => {
      const vm = buildCompareSlotViewModel(slotIdx, slotSerials[slotIdx]);
      nextSlotSigs[slotIdx] = vm.slotSig;
      nextSlotBboxSigs[slotIdx] = vm.bboxesHtml;
      const selected = vm.isSelected ? ' is-selected' : '';
      return `
        <article class="compare-slot${selected}" data-slot="${slotIdx}" data-serial="${escapeHtml(vm.serial)}" tabindex="0" aria-current="${vm.isSelected ? 'true' : 'false'}" aria-label="${escapeHtml(vm.dev?.name || `Compare slot ${slotIdx + 1}`)}">
          <div class="compare-slot__head">
            <select class="control-select compare-select" data-slot="${slotIdx}" aria-label="Compare device ${slotIdx + 1}">
              ${optionsHtml(vm.serial)}
            </select>
            ${vm.st ? `<span class="status-dot mono ${vm.st.cls}">${vm.st.label}</span>` : ''}
          </div>
          <div class="compare-shot-wrap">
            ${vm.serial ? `<img data-preview-serial="${escapeHtml(vm.serial)}" data-device-width="${vm.dev?.width || 0}" data-device-height="${vm.dev?.height || 0}" ${vm.shotUrl ? `src="${vm.shotUrl}"` : ''} alt="${escapeHtml(vm.dev?.name || vm.serial)}" />` : ''}
            <div class="preview-overlay-layer" data-overlay-serial="${escapeHtml(vm.serial)}">${vm.bboxesHtml}</div>
          </div>
          ${vm.metricsHtml}
        </article>`;
    })
    .join('');

  els.compareSlots.dataset.optionsSig = optionsSig;
  state.renderCache.compareSlotSigs = nextSlotSigs;
  state.renderCache.compareSlotBboxSigs = nextSlotBboxSigs;

  if (activeCompareSelector) {
    const restored = els.compareSlots.querySelector(activeCompareSelector);
    if (restored instanceof HTMLElement) {
      restored.focus({ preventScroll: true });
    }
  }

  enqueueMissingPreviews(state.compareSerials);

  schedulePreviewOverlaySync(els.compareSlots);
}

function setActiveInspectorTab(tabKey) {
  if (!tabKey) return;
  state.activeTab = tabKey;
  syncToggleGroupButtons('[data-tab]', (b) => b.getAttribute('data-tab') === tabKey);
}

function setDrawerCollapsed(collapsed, options = {}) {
  const { persist = false } = options;
  state.drawerCollapsed = Boolean(collapsed);
  els.inspectorDrawer?.classList.toggle('is-collapsed', state.drawerCollapsed);
  els.workspaceShell?.classList.toggle('is-inspector-collapsed', state.drawerCollapsed);
  if (els.btnToggleDrawer) {
    els.btnToggleDrawer.textContent = state.drawerCollapsed ? '展開する' : '折りたたむ';
    els.btnToggleDrawer.setAttribute('aria-expanded', String(!state.drawerCollapsed));
  }
  if (persist && isStackedInspectorViewport()) {
    saveStackedDrawerCollapsed(state.drawerCollapsed);
  }
}

function syncMobileChromeUi() {
  document.body.classList.toggle('is-mobile-chrome-expanded', state.mobileChromeExpanded);
  const toggleBtn =
    els.btnToggleMobileChrome || document.getElementById('btnToggleMobileChrome');
  if (toggleBtn) {
    els.btnToggleMobileChrome = toggleBtn;
    const controls =
      state.mode === 'qa'
        ? 'topBarSecondary qaBar gridToolbar'
        : state.mode === 'fleet'
          ? 'topBarSecondary fleetBar gridToolbar'
          : 'topBarSecondary gridToolbar';
    toggleBtn.setAttribute('aria-controls', controls);
    toggleBtn.setAttribute('aria-expanded', String(state.mobileChromeExpanded));
    toggleBtn.classList.toggle('is-expanded', state.mobileChromeExpanded);
  }
}

function setMobileChromeExpanded(expanded) {
  state.mobileChromeExpanded = Boolean(expanded);
  syncMobileChromeUi();
  scheduleStickyTopOffsetSync();
}

function collapseMobileChromeOnCompact() {
  if (window.matchMedia?.(COMPACT_CHROME_MEDIA_QUERY)?.matches && state.mobileChromeExpanded) {
    setMobileChromeExpanded(false);
  }
}

function focusAccordionSection(tabKey) {
  const section = els.inspectorBody?.querySelector(
    `[data-accordion-section="${CSS.escape(tabKey)}"]`
  );
  if (!section) return;
  const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
  section.scrollIntoView({
    behavior: reducedMotion ? 'auto' : 'smooth',
    block: 'nearest',
  });
  for (const s of els.inspectorBody.querySelectorAll('.accordion-section.is-focused')) {
    s.classList.remove('is-focused');
  }
  section.classList.add('is-focused');
  setTimeout(() => {
    section.classList.remove('is-focused');
  }, 1200);
}

function renderAccordionSection({ key, title, badgeHtml, contentHtml }) {
  const isOpen = Boolean(state.openAccordions[key]);
  const safeKey = escapeHtml(key);
  return `
    <section class="accordion-section${isOpen ? ' is-open' : ''}" data-accordion-section="${safeKey}">
      <h3 class="accordion-heading">
        <button
          type="button"
          class="accordion-header"
          id="accordion-trigger-${safeKey}"
          data-accordion-toggle="${safeKey}"
          aria-expanded="${isOpen}"
          aria-controls="accordion-panel-${safeKey}"
        >
          <span class="accordion-header__left">
            <span class="accordion-chevron" aria-hidden="true">${isOpen ? '▼' : '▶'}</span>
            <span class="accordion-title">${escapeHtml(title)}</span>
          </span>
          <span class="accordion-header__badges">${badgeHtml}</span>
        </button>
      </h3>
      <div
        id="accordion-panel-${safeKey}"
        class="accordion-content"
        role="region"
        aria-labelledby="accordion-trigger-${safeKey}"${isOpen ? '' : ' hidden'}
      >
        ${contentHtml}
      </div>
    </section>
  `;
}

function getAutomationMetricText(serial) {
  if (!serial) return '';
  const val = state.automations?.metric_by_serial?.[serial];
  return typeof val === 'string' && val.trim() ? val.trim() : '';
}

function formatAutomationTimestamp(tsSec) {
  if (!tsSec) return '未実行';
  const elapsedSec = Math.max(0, Math.floor(Date.now() / 1000 - Number(tsSec)));
  if (elapsedSec < 5) return 'たった今';
  if (elapsedSec < 60) return `${elapsedSec}s前`;
  if (elapsedSec < 3600) return `${Math.floor(elapsedSec / 60)}m前`;
  return `${Math.floor(elapsedSec / 3600)}h前`;
}

function applyAutomationSnapshot(data) {
  if (!data || typeof data !== 'object') return false;
  const watchers = Array.isArray(data.watchers) ? data.watchers : [];
  const nextSnapshot = {
    scripts: Array.isArray(data.scripts) ? data.scripts : [],
    devices: data.devices && typeof data.devices === 'object' ? data.devices : {},
    metric_by_serial:
      data.metric_by_serial && typeof data.metric_by_serial === 'object'
        ? data.metric_by_serial
        : {},
    latest_event_seq: Number(data.latest_event_seq) || 0,
    skip_by_serial:
      data.skip_by_serial && typeof data.skip_by_serial === 'object' ? data.skip_by_serial : {},
    watchers,
    active_watcher_count:
      typeof data.active_watcher_count === 'number' ? data.active_watcher_count : watchers.length,
  };
  const signature = JSON.stringify(nextSnapshot);
  const changed = signature !== state.lastAutomationsSignature;
  state.automations = nextSnapshot;
  state.lastAutomationsSignature = signature;
  return changed;
}

function getWatchersForSerial(serial) {
  if (!serial || !Array.isArray(state.automations?.watchers)) return [];
  return state.automations.watchers.filter(
    (w) => w && Array.isArray(w.serials) && w.serials.includes(serial)
  );
}

function getRecentSkipForSerial(serial) {
  const skip = state.automations?.skip_by_serial?.[serial];
  if (!skip || typeof skip !== 'object' || !skip.reason) return null;
  const ts = Number(skip.ts) || 0;
  if (!ts || Date.now() / 1000 - ts > 30) return null;
  return skip;
}

function buildTileWatcherBadgesHtml(serial) {
  const active = getWatchersForSerial(serial);
  const skip = getRecentSkipForSerial(serial);
  if (active.length === 0 && !skip) return '';
  const parts = [];
  if (active.length > 0) {
    const names = active.map((w) => w.name || w.watcher_id).join(', ');
    parts.push(
      `<span class="watcher-tile-badge mono" title="${escapeHtml(names)}">W:${active.length}</span>`
    );
  }
  if (skip) {
    const skipLabel =
      skip.reason === 'skipped_human_active'
        ? 'HOLD'
        : skip.reason === 'skipped_locked'
          ? 'LOCK'
          : skip.reason === 'skipped_hitl'
            ? 'HITL'
            : 'SKIP';
    parts.push(
      `<span class="watcher-skip-badge mono" title="${escapeHtml(skip.reason)}">${escapeHtml(skipLabel)}</span>`
    );
  }
  return parts.join('');
}

function hasAnyEnabledAutomationScript() {
  const devicesMap = state.automations?.devices;
  if (!devicesMap || typeof devicesMap !== 'object') return false;
  return Object.values(devicesMap).some(
    (scriptsById) =>
      scriptsById &&
      typeof scriptsById === 'object' &&
      Object.values(scriptsById).some((entry) => Boolean(entry?.enabled))
  );
}

function shouldPollAutomationsInLiveMonitor() {
  if (!state.wsConnected) return true;
  if ((Number(state.automations?.active_watcher_count) || 0) > 0) return true;
  if (hasAnyEnabledAutomationScript()) return true;
  if (Boolean(els.watchersModal?.open)) return true;
  if (Boolean(state.openAccordions?.automation) && !state.drawerCollapsed) return true;
  return false;
}

function fetchAutomations({ force = false } = {}) {
  if (!force && state.automationsFetchInFlight) {
    return state.automationsFetchInFlight;
  }
  const now = Date.now();
  if (!force && now - state.lastAutomationsFetchAt < 10_000) {
    return Promise.resolve();
  }
  const reqSeq = ++state.automationsRequestSeq;
  const requestPromise = (async () => {
    try {
      const data = await apiGet('/api/automations');
      if (reqSeq !== state.automationsRequestSeq) {
        return;
      }
      if (data && typeof data === 'object') {
        state.lastAutomationsFetchAt = Date.now();
        const changed = applyAutomationSnapshot(data);
        if (changed) {
          renderGrid();
          renderInspector();
          if (els.watchersModal?.open) {
            renderWatchersModal();
          }
        }
      }
    } catch {
      // Keep last known automation snapshot on transient errors.
    } finally {
      if (state.automationsFetchInFlight === requestPromise) {
        state.automationsFetchInFlight = null;
      }
    }
  })();
  state.automationsFetchInFlight = requestPromise;
  return requestPromise;
}

async function toggleAutomationScript(serial, scriptId, nextEnabled) {
  const key = `${serial}\0${scriptId}`;
  if (state.automationToggleInFlight[key]) return;
  state.automationToggleInFlight[key] = true;
  renderInspector();
  try {
    const res = await apiPost(
      `/api/automations/${encodeURIComponent(serial)}/${encodeURIComponent(scriptId)}`,
      { enabled: Boolean(nextEnabled) }
    );
    if (res?.snapshot && typeof res.snapshot === 'object') {
      applyAutomationSnapshot(res.snapshot);
    }
    showToast(`Automation ${nextEnabled ? 'ON' : 'OFF'}: ${scriptId}`, nextEnabled ? 'pass' : 'info');
    renderGrid();
    if (els.watchersModal?.open) {
      renderWatchersModal();
    }
  } catch (err) {
    showToast(`Automation 切替失敗: ${err.message}`, 'fail');
  } finally {
    delete state.automationToggleInFlight[key];
    renderInspector();
  }
}

function computeInspectorSignature(dev, inspect, job) {
  return JSON.stringify([
    dev.serial,
    dev.name,
    dev.os,
    dev.browser,
    dev.viewport,
    dev.width || 0,
    dev.height || 0,
    dev.status,
    dev.console_errors || 0,
    dev.qa_issues || [],
    dev.lock_state || null,
    dev.usb_port,
    dev.adb_reverse,
    dev.shizuku_status,
    dev.thermal_headroom,
    dev.battery_pct,
    dev.charging_cutoff_80,
    dev.connection_type || null,
    dev.wifi_target || null,
    dev.capabilities || [],
    state.highlightedIssueId,
    Boolean(state.reverifyInFlight[dev.serial]),
    Boolean(state.inspectInFlight[dev.serial]) && !inspect,
    state.consoleFilter,
    state.streamTransport,
    state.openAccordions,
    state.automations,
    state.automationToggleInFlight,
    state.inspectorActionHistoryLoadedSerial,
    state.inspectorActionHistoryItems.length,
    state.inspectorActionHistoryItems.filter((item) => item?.ok === false).length,
    state.dogfoodLoadedOnce,
    state.dogfoodStatus?.state || 'idle',
    state.dogfoodStatus?.recent_bundles?.length || 0,
    job ? [job?.job_id ?? job?.id, job.status, job.layer, job.progress, job.logs] : null,
    inspect
      ? [inspect.url, inspect.cached, inspect.console_logs, inspect.network_logs]
      : null,
  ]);
}

function renderInspector() {
  const dev = getSelectedDevice();
  if (!dev) {
    const emptyInspectorSig = `__empty__:${state.fleetStatus}:${state.fleetError || ''}`;
    if (state.renderCache.inspectorSig !== emptyInspectorSig) {
      state.renderCache.inspectorSig = emptyInspectorSig;
      els.inspectorDeviceTitle.textContent =
        state.fleetStatus === 'error'
          ? '接続エラー'
          : state.fleetStatus === 'loading'
            ? '読み込み中...'
            : 'No devices';
      els.inspectorDeviceMeta.textContent =
        state.fleetStatus === 'error'
          ? formatFleetErrorMessage(state.fleetError)
          : '0台接続';
      els.inspectorBody.innerHTML = buildFleetEmptyStateHtml({
        surface: 'inspector',
        compact: true,
      });
    }
    return;
  }

  const inspect = state.inspections[dev.serial];
  const job = state.jobs.find((j) => j.serial === dev.serial);
  const shotUrl = getPreviewSrc(dev.serial);
  const nextInspectorSig = computeInspectorSignature(dev, inspect, job);

  if (
    state.renderCache.inspectorSig === nextInspectorSig &&
    els.inspectorBody.childElementCount > 0
  ) {
    const touchImg = document.getElementById('touchStageImg');
    if (touchImg && shotUrl && touchImg.src !== shotUrl) {
      touchImg.src = shotUrl;
    }
    if (state.openAccordions['live-touch'] && !shotUrl) {
      loadPreviewFrame(dev.serial);
    }
    return;
  }
  state.renderCache.inspectorSig = nextInspectorSig;

  let activeInspectorSelector = null;
  if (
    els.inspectorBody &&
    document.activeElement instanceof HTMLElement &&
    els.inspectorBody.contains(document.activeElement)
  ) {
    const active = document.activeElement;
    if (active.id) {
      activeInspectorSelector = `#${CSS.escape(active.id)}`;
    } else if (active.matches('[data-accordion-toggle]')) {
      activeInspectorSelector = `[data-accordion-toggle="${CSS.escape(active.getAttribute('data-accordion-toggle') || '')}"]`;
    } else if (active.matches('.issue-item[data-issue-id]')) {
      activeInspectorSelector = `.issue-item[data-issue-id="${CSS.escape(active.getAttribute('data-issue-id') || '')}"]`;
    } else if (active.matches('[data-console-filter]')) {
      activeInspectorSelector = `[data-console-filter="${CSS.escape(active.getAttribute('data-console-filter') || '')}"]`;
    } else if (active.matches('[data-stream]')) {
      activeInspectorSelector = `[data-stream="${CSS.escape(active.getAttribute('data-stream') || '')}"]`;
    }
  }

  const prevScrollTop = els.inspectorBody.scrollTop;

  if (els.inspectorDeviceTitle.textContent !== dev.name) {
    els.inspectorDeviceTitle.textContent = dev.name;
  }
  const nextMeta = `${dev.serial} · ${dev.os} · ${dev.browser} · ${dev.viewport}`;
  if (els.inspectorDeviceMeta.textContent !== nextMeta) {
    els.inspectorDeviceMeta.textContent = nextMeta;
  }

  // 1. Visual QA accordion
  const issues = dev.qa_issues || [];
  const isReverifying = Boolean(state.reverifyInFlight[dev.serial]);
  const hasQaError = issues.some((i) => i.severity === 'error');
  const visualQaBadge =
    issues.length === 0
      ? '<span class="status-dot mono status-pass">PASS</span>'
      : `<span class="status-dot mono ${hasQaError ? 'status-fail' : 'status-warn'}">${issues.length} ${issues.length === 1 ? 'issue' : 'issues'}</span>`;

  const issueCountText = issues.length
    ? `${issues.length} issue${issues.length === 1 ? '' : 's'} detected · Click row to highlight`
    : '0 issues detected';

  const issueListHtml = issues.length
    ? `<div class="issue-list">
        ${issues
          .map((i) => {
            const isSelected = state.highlightedIssueId === i.id;
            return `
        <div class="issue-item${isSelected ? ' is-selected' : ''}" data-issue-id="${escapeHtml(i.id)}" role="button" tabindex="0" aria-pressed="${isSelected}">
          <div class="issue-item__body">
            <div class="issue-item__title">
              <strong class="mono">${escapeHtml(i.label)}</strong>
              <span>${escapeHtml(i.title)}</span>
            </div>
            <div class="device-sub mono issue-item__sub">selector: ${escapeHtml(i.selector)} · fix: ${escapeHtml(i.suggestion)}</div>
          </div>
          <div class="issue-item__meta">
            ${isSelected ? '<span class="issue-focus-pill mono">Focused</span>' : ''}
            <span class="status-dot mono ${i.severity === 'error' ? 'status-fail' : 'status-warn'}">conf ${i.confidence.toFixed(2)}</span>
          </div>
        </div>`;
          })
          .join('')}
      </div>`
    : '<div class="device-sub">Visual QA: 崩れ・safe-area干渉は検知されていません。</div>';

  const visualQaContent = `
    <div class="inspector-toolbar">
      <span class="device-sub mono">${escapeHtml(issueCountText)}</span>
      <div class="inspector-toolbar__actions">
        <button type="button" class="btn btn-secondary btn-sm" id="btnReverifyDevice" ${isReverifying ? 'disabled' : ''}>${isReverifying ? '再検証中...' : '修正を再検証'}</button>
        <button type="button" class="btn btn-accent btn-sm" id="btnVisualQaAudit" title="この端末の監査バンドル出力">この端末を監査バンドル化</button>
      </div>
    </div>
    ${issueListHtml}
  `;

  // 2. Fleet Job accordion
  const jobStatus = job?.status || 'idle';
  const jobBadgeCls =
    jobStatus === 'running' || jobStatus === 'queued'
      ? 'status-dot mono status-info'
      : jobStatus === 'completed'
        ? 'status-dot mono status-pass'
        : jobStatus === 'failed' || jobStatus === 'hitl_required'
          ? 'status-dot mono status-fail'
          : 'accordion-badge mono';
  const fleetJobBadge = `<span class="${jobBadgeCls}">${escapeHtml(jobStatus)}</span>`;
  const jobId = job?.job_id ?? job?.id;
  const canCancelJob = Boolean(
    jobId && (job?.status === 'running' || job?.status === 'queued')
  );
  const jobLogs = job?.logs || ['No active Fleet Dispatch job on this device.'];
  const fleetJobContent = `
    <div class="inspector-toolbar">
      <span class="device-sub mono">Status: ${escapeHtml(jobStatus)} · Layer: ${escapeHtml(job?.layer || 'deterministic')}</span>
      ${canCancelJob ? '<div class="inspector-toolbar__actions"><button type="button" class="btn btn-danger btn-sm" id="btnCancelJob">ジョブ停止</button></div>' : ''}
    </div>
    <div class="fleet-summary-table">
      <div class="fleet-summary-row">
        <span class="fleet-summary-row__key">Job ID</span>
        <span class="fleet-summary-row__val mono">${escapeHtml(jobId || '—')}</span>
      </div>
      <div class="fleet-summary-row">
        <span class="fleet-summary-row__key">Status</span>
        <span class="fleet-summary-row__val mono">${escapeHtml(jobStatus)}</span>
      </div>
      <div class="fleet-summary-row">
        <span class="fleet-summary-row__key">Layer</span>
        <span class="fleet-summary-row__val mono">${escapeHtml(job?.layer || 'deterministic')}</span>
      </div>
      <div class="fleet-summary-row">
        <span class="fleet-summary-row__key">Session Lock</span>
        <span class="fleet-summary-row__val mono">${dev.lock_state?.locked ? escapeHtml(dev.lock_state.holder_op) : 'idle'}</span>
      </div>
    </div>
    ${jobLogs.map((l) => `<div class="log-row mono">${escapeHtml(l)}</div>`).join('')}
  `;

  // 3. Console & Net accordion
  const cLogs = inspect?.console_logs || [];
  const nLogs = inspect?.network_logs || [];
  const isLoading = Boolean(state.inspectInFlight[dev.serial]) && !inspect;
  const cErrCount = inspect ? cLogs.filter((c) => c.level === 'error').length : dev.console_errors || 0;
  const nErrCount = nLogs.filter((n) => n.status >= 400).length;
  const totalErrCount = cErrCount + nErrCount;
  const consoleNetBadge =
    totalErrCount > 0
      ? `<span class="status-dot mono status-fail">${totalErrCount} err</span>`
      : `<span class="accordion-badge mono">0 err</span>`;

  const errorsOnly = state.consoleFilter === 'errors';
  const filteredConsole = errorsOnly ? cLogs.filter((c) => c.level === 'error') : cLogs;
  const filteredNetwork = errorsOnly ? nLogs.filter((n) => n.status >= 400) : nLogs;

  const consoleSeverityCls = (level) => {
    if (level === 'error') return ' is-error';
    if (level === 'warn') return ' is-warn';
    return '';
  };

  const networkSeverityCls = (status) => {
    if (status >= 400) return ' is-error';
    if (status >= 300) return ' is-warn';
    if (status >= 200) return ' is-ok';
    return '';
  };

  const consoleRowsHtml = isLoading
    ? '<div class="device-sub mono">Loading console logs...</div>'
    : filteredConsole.length
      ? filteredConsole
          .map(
            (c) => `
          <div class="log-row mono${consoleSeverityCls(c.level)}" data-log-level="${escapeHtml(c.level)}">
            <span class="log-row__main">[${escapeHtml(c.level)}] ${escapeHtml(c.message)}</span>
            <span class="log-row__meta">${escapeHtml(c.source)}</span>
          </div>`
          )
          .join('')
      : `<div class="device-sub mono">${errorsOnly ? 'No console errors.' : 'No console logs.'}</div>`;

  const networkRowsHtml = isLoading
    ? '<div class="device-sub mono">Loading network requests...</div>'
    : filteredNetwork.length
      ? filteredNetwork
          .map(
            (n) => `
          <div class="log-row mono${networkSeverityCls(n.status)}" data-http-status="${n.status}">
            <span class="log-row__main">${escapeHtml(n.method)} ${escapeHtml(n.url)}</span>
            <span class="log-row__meta log-row__status">HTTP ${n.status} (${n.duration_ms}ms)</span>
          </div>`
          )
          .join('')
      : `<div class="device-sub mono">${errorsOnly ? 'No failed network requests (4xx/5xx).' : 'No network requests.'}</div>`;

  const consoleNetContent = `
    <div class="inspector-toolbar">
      <div class="kv-row">
        <span class="device-sub mono">Console: ${filteredConsole.length}/${cLogs.length} (${cErrCount} err)</span>
        <span class="device-sub mono">Network: ${filteredNetwork.length}/${nLogs.length} (${nErrCount} err)</span>
      </div>
      <div class="seg-group" role="group" aria-label="Console and network filter">
        <button type="button" class="seg-btn${!errorsOnly ? ' is-active' : ''}" data-console-filter="all" aria-pressed="${!errorsOnly}">All</button>
        <button type="button" class="seg-btn${errorsOnly ? ' is-active' : ''}" data-console-filter="errors" aria-pressed="${errorsOnly}">Errors only</button>
      </div>
    </div>
    <div class="console-net-grid">
      <div class="console-net-col" data-col="console">
        <div class="console-net-col__head mono">
          <span>Console Logs</span>
          <span class="device-sub">${filteredConsole.length}</span>
        </div>
        ${consoleRowsHtml}
      </div>
      <div class="console-net-col" data-col="network">
        <div class="console-net-col__head mono">
          <span>Network Requests</span>
          <span class="device-sub">${filteredNetwork.length}</span>
        </div>
        ${networkRowsHtml}
      </div>
    </div>
  `;

  // 4. Live Touch accordion
  const liveTouchBadge = `<span class="accordion-badge mono">${state.streamTransport === 'webrtc' ? 'WebRTC' : 'WS'}</span>`;
  const liveTouchOrientation = getDeviceDefaultOrientation(dev);
  const liveTouchContent = `
    <div class="touch-stage" data-orientation="${liveTouchOrientation}">
      <img id="touchStageImg" class="touch-canvas-img" data-preview-serial="${escapeHtml(dev.serial)}" ${shotUrl ? `src="${shotUrl}"` : ''} alt="${escapeHtml(dev.name)} touch screen" />
      <div class="touch-stage__controls">
        <div class="seg-group" role="group" aria-label="Stream transport">
          <button type="button" class="seg-btn ${state.streamTransport === 'webcodecs' ? 'is-active' : ''}" data-stream="webcodecs" aria-pressed="${state.streamTransport === 'webcodecs'}">WebCodecs (WS)</button>
          <button type="button" class="seg-btn ${state.streamTransport === 'webrtc' ? 'is-active' : ''}" data-stream="webrtc" aria-pressed="${state.streamTransport === 'webrtc'}">WebRTC (外部HITL)</button>
        </div>
        <div class="kv-row">
          <button type="button" class="btn btn-info btn-sm" id="btnOpenFullscreenTouch">全画面で操作</button>
          <button type="button" class="btn btn-secondary btn-sm" id="btnRefreshTouchShot">プレビュー更新</button>
          <button type="button" class="btn btn-secondary btn-sm" id="btnTestSoftKbd">ソフトキーボード表示テスト</button>
          <button
            type="button"
            class="btn btn-secondary btn-sm notify-trigger-btn"
            id="btnOpenNotifications"
            aria-haspopup="dialog"
            aria-controls="notifyModal"
          >Notifications</button>
        </div>
        <div class="device-sub mono" id="touchHint">端末画面をクリックすると実機座標へタップを送信します。</div>
      </div>
    </div>
  `;

  // 5. Hardware accordion
  const hardwareBadge = `<span class="accordion-badge mono">${dev.battery_pct}%</span>`;
  const isAndroidHardware = !isIosDevice(dev);
  const hasWifiTarget = Boolean(dev.wifi_target || dev.connection_type === 'wifi');
  const connectionLabel =
    dev.connection_type === 'wifi'
      ? `Wi-Fi${dev.wifi_target ? ` (${dev.wifi_target})` : ''}`
      : dev.wifi_target
        ? `USB (${dev.wifi_target})`
        : dev.connection_type === 'usb'
          ? 'USB'
          : 'USB';
  const wifiMetricCellHtml = isAndroidHardware
    ? `<div class="metric-cell metric-cell--full"><span class="metric-label">Connection</span><span class="metric-value mono">${escapeHtml(connectionLabel)}</span></div>`
    : '';
  const wifiActionBtnHtml = isAndroidHardware
    ? hasWifiTarget
      ? `<button type="button" class="btn btn-secondary btn-sm" id="btnDisableWifiAdb">Wi-Fi解除</button>`
      : `<button type="button" class="btn btn-info btn-sm" id="btnEnableWifiAdb">Wi-Fi化</button>`
    : '';
  const hardwareContent = `
    <div class="hardware-kv-grid">
      <div class="metric-cell"><span class="metric-label">USB Port</span><span class="metric-value mono">${escapeHtml(dev.usb_port)}</span></div>
      <div class="metric-cell"><span class="metric-label">adb reverse</span><span class="metric-value mono">${escapeHtml(dev.adb_reverse)}</span></div>
      <div class="metric-cell"><span class="metric-label">Shizuku</span><span class="metric-value mono">${escapeHtml(dev.shizuku_status)}</span></div>
      <div class="metric-cell"><span class="metric-label">Thermal headroom</span><span class="metric-value mono">${dev.thermal_headroom.toFixed(2)}</span></div>
      ${wifiMetricCellHtml}
      <div class="metric-cell metric-cell--full"><span class="metric-label">Battery</span><span class="metric-value mono">${dev.battery_pct}% (80% Cutoff: ${dev.charging_cutoff_80 ? 'ON' : 'OFF'})</span></div>
    </div>
    <div class="kv-row">
      ${wifiActionBtnHtml}
      <button type="button" class="btn btn-secondary btn-sm" id="btnToggleCharge80">80%充電カットオフ切替</button>
      <button type="button" class="btn btn-danger btn-sm" id="btnVbusCycle">VBUS 3秒リセット</button>
    </div>
  `;

  const automationScripts = Array.isArray(state.automations?.scripts)
    ? state.automations.scripts
    : [];
  const devAutomations = state.automations?.devices?.[dev.serial] || {};
  const enabledAutomationCount = automationScripts.filter((s) => devAutomations[s.id]?.enabled).length;
  const automationBadge =
    enabledAutomationCount > 0
      ? `<span class="badge-chip is-pass">${enabledAutomationCount} ON</span>`
      : '<span class="badge-chip">OFF</span>';
  const devWatchers = getWatchersForSerial(dev.serial);
  const devSkip = getRecentSkipForSerial(dev.serial);
  const totalActiveWatchers =
    typeof state.automations?.active_watcher_count === 'number'
      ? state.automations.active_watcher_count
      : Array.isArray(state.automations?.watchers)
        ? state.automations.watchers.length
        : 0;
  const watcherSummaryParts = [`この端末: ${devWatchers.length}件`];
  if (devSkip) watcherSummaryParts.push(`スキップ: ${devSkip.reason}`);
  const watchersBarHtml = `
    <div class="automation-watchers-bar">
      <span class="device-sub mono automation-watchers-bar__summary">${escapeHtml(watcherSummaryParts.join(' · '))}</span>
      <button
        type="button"
        class="btn btn-secondary btn-sm"
        id="btnOpenWatchersModal"
        aria-haspopup="dialog"
        aria-controls="watchersModal"
      >Watchers &amp; Events (${totalActiveWatchers})</button>
    </div>`;
  const automationContent = `${watchersBarHtml}${
    automationScripts.length
      ? `<div class="automation-list">${automationScripts
          .map((script) => {
            const entry = devAutomations[script.id] || {};
            const enabled = Boolean(entry.enabled);
            const busy = Boolean(state.automationToggleInFlight[`${dev.serial}\0${script.id}`]);
            const metaParts = [
              `${Math.round(Number(script.interval_sec) || 60)}s周期`,
              `実行: ${formatAutomationTimestamp(entry.last_run_at)}`,
            ];
            if (entry.last_action) metaParts.push(entry.last_action);
            const metricHtml = entry.metric_text
              ? `<span class="badge-chip is-info mono">${escapeHtml(entry.metric_text)}</span>`
              : '';
            const errorHtml = entry.last_error
              ? `<div class="automation-item__err mono">${escapeHtml(entry.last_error)}</div>`
              : '';
            return `
            <div class="automation-item" data-automation-script="${escapeHtml(script.id)}">
              <div class="automation-item__head">
                <div class="automation-item__title-wrap">
                  <div class="automation-item__title">${escapeHtml(script.name || script.id)}</div>
                  ${metricHtml}
                </div>
                <button
                  type="button"
                  class="btn btn-sm automation-item__toggle${enabled ? ' btn-info' : ' btn-secondary'}"
                  data-automation-toggle="${escapeHtml(script.id)}"
                  data-automation-serial="${escapeHtml(dev.serial)}"
                  data-automation-enabled="${enabled ? 'true' : 'false'}"
                  aria-pressed="${enabled ? 'true' : 'false'}"
                  ${busy ? 'disabled' : ''}
                >${enabled ? 'ON' : 'OFF'}</button>
              </div>
              <div class="device-sub mono automation-item__meta">${escapeHtml(metaParts.join(' · '))}</div>
              ${errorHtml}
            </div>`;
          })
          .join('')}</div>`
      : '<div class="device-sub">登録されている Automation スクリプトはありません。</div>'
  }`;

  const actionHistoryErrCount = state.inspectorActionHistoryItems.filter(
    (item) => item?.ok === false
  ).length;
  const actionHistoryCount = state.inspectorActionHistoryItems.length;
  const actionHistoryBadge =
    actionHistoryErrCount > 0
      ? `<span class="badge-chip is-fail">${actionHistoryErrCount} ERR</span>`
      : actionHistoryCount > 0
        ? `<span class="badge-chip mono">${actionHistoryCount}件</span>`
        : '<span class="badge-chip mono">最新5</span>';
  const actionHistoryContent = `
    <div class="inspector-history-bar">
      <span class="inspector-history-bar__meta mono" id="inspectorActionHistoryMeta">最新 5 件</span>
      <div class="inspector-history-bar__actions">
        <button
          type="button"
          class="btn btn-secondary btn-sm"
          id="btnInspectorActionHistoryRefresh"
        >更新</button>
        <button
          type="button"
          class="btn btn-secondary btn-sm"
          id="btnInspectorOpenActionHistoryModal"
          aria-haspopup="dialog"
          aria-controls="watchersModal"
        >全履歴・詳細を開く</button>
      </div>
    </div>
    <div id="inspectorActionHistoryList" class="inspector-history-list"></div>
  `;

  const dogfoodState = String(state.dogfoodStatus?.state || 'idle');
  const dogfoodBadge =
    dogfoodState === 'recording'
      ? '<span class="badge-chip is-recording mono">REC</span>'
      : dogfoodState === 'stale'
        ? '<span class="badge-chip is-warn mono">STALE</span>'
        : '<span class="badge-chip mono">IDLE</span>';
  const dogfoodContent = `
    <div class="inspector-dogfood-bar">
      <div class="inspector-dogfood-bar__left">
        <span class="badge-chip mono" id="inspectorDogfoodStateBadge">${dogfoodState.toUpperCase()}</span>
        <span class="inspector-dogfood-bar__meta mono" id="inspectorDogfoodMeta">Read-Only</span>
      </div>
      <button type="button" class="btn btn-secondary btn-sm" id="btnInspectorDogfoodRefresh">更新</button>
    </div>
    <div id="inspectorDogfoodActiveWrap"></div>
    <div id="inspectorDogfoodList" class="inspector-dogfood-list"></div>
  `;

  els.inspectorBody.innerHTML = [
    renderAccordionSection({
      key: 'visual-qa',
      title: 'Visual QA',
      badgeHtml: visualQaBadge,
      contentHtml: visualQaContent,
    }),
    renderAccordionSection({
      key: 'fleet-job',
      title: 'Fleet Job',
      badgeHtml: fleetJobBadge,
      contentHtml: fleetJobContent,
    }),
    renderAccordionSection({
      key: 'console-net',
      title: 'Console & Net',
      badgeHtml: consoleNetBadge,
      contentHtml: consoleNetContent,
    }),
    renderAccordionSection({
      key: 'live-touch',
      title: 'Live Touch',
      badgeHtml: liveTouchBadge,
      contentHtml: liveTouchContent,
    }),
    renderAccordionSection({
      key: 'hardware',
      title: 'Hardware',
      badgeHtml: hardwareBadge,
      contentHtml: hardwareContent,
    }),
    renderAccordionSection({
      key: 'automation',
      title: 'Automation',
      badgeHtml: automationBadge,
      contentHtml: automationContent,
    }),
    renderAccordionSection({
      key: 'action-history',
      title: 'Action History',
      badgeHtml: actionHistoryBadge,
      contentHtml: actionHistoryContent,
    }),
    renderAccordionSection({
      key: 'dogfooding',
      title: 'Dogfooding',
      badgeHtml: dogfoodBadge,
      contentHtml: dogfoodContent,
    }),
  ].join('');

  renderInspectorActionHistoryPanel();
  if (
    state.openAccordions['action-history'] &&
    !state.drawerCollapsed &&
    state.inspectorActionHistoryLoadedSerial !== (dev.serial || '') &&
    !state.inspectorActionHistoryLoading
  ) {
    void fetchInspectorActionHistory({ force: true });
  }
  renderInspectorDogfoodPanel();
  if (
    state.openAccordions.dogfooding &&
    !state.drawerCollapsed &&
    !state.dogfoodLoadedOnce &&
    !state.dogfoodLoading
  ) {
    void fetchDogfoodStatus({ force: true });
  }

  els.inspectorBody.scrollTop = prevScrollTop;

  if (activeInspectorSelector) {
    const restored = els.inspectorBody.querySelector(activeInspectorSelector);
    if (restored instanceof HTMLElement && !restored.hasAttribute('disabled')) {
      restored.focus({ preventScroll: true });
    }
  }

  // Accordion disclosure toggles (multi-open supported)
  for (const toggleBtn of els.inspectorBody.querySelectorAll('[data-accordion-toggle]')) {
    toggleBtn.addEventListener('click', () => {
      const key = toggleBtn.getAttribute('data-accordion-toggle');
      if (!key) return;
      const nextOpen = !state.openAccordions[key];
      state.openAccordions[key] = nextOpen;
      if (nextOpen) {
        setActiveInspectorTab(key);
      }
      renderInspector();
      if (nextOpen && key === 'console-net' && state.selectedSerial) {
        ensureInspection(state.selectedSerial);
      }
      if (nextOpen && key === 'automation') {
        void fetchAutomations({ force: true });
      }
    });
  }

  document.getElementById('btnInspectorActionHistoryRefresh')?.addEventListener('click', () => {
    void fetchInspectorActionHistory({ force: true });
  });

  document.getElementById('btnInspectorDogfoodRefresh')?.addEventListener('click', () => {
    void fetchDogfoodStatus({ force: true });
  });

  document.getElementById('btnInspectorOpenActionHistoryModal')?.addEventListener('click', (e) => {
    void openWatchersModal({
      serial: state.selectedSerial || '',
      tab: 'action_history',
      returnFocusEl: e.currentTarget,
    });
  });

  for (const autoBtn of els.inspectorBody.querySelectorAll('[data-automation-toggle]')) {
    autoBtn.addEventListener('click', () => {
      const scriptId = autoBtn.getAttribute('data-automation-toggle') || '';
      const serial = autoBtn.getAttribute('data-automation-serial') || dev.serial;
      const currentlyEnabled = autoBtn.getAttribute('data-automation-enabled') === 'true';
      void toggleAutomationScript(serial, scriptId, !currentlyEnabled);
    });
  }

  document.getElementById('btnOpenWatchersModal')?.addEventListener('click', (e) => {
    void openWatchersModal({ returnFocusEl: e.currentTarget });
  });

  // Visual QA bindings
  document.getElementById('btnReverifyDevice')?.addEventListener('click', () => {
    reverifyDevice(getSelectedDevice() || dev);
  });

  document.getElementById('btnVisualQaAudit')?.addEventListener('click', (e) => {
    const currentDev = getSelectedDevice() || dev;
    generateAndShowAuditModal([currentDev.serial], {
      triggerEl: e.currentTarget instanceof HTMLElement ? e.currentTarget : null,
    });
  });

  for (const row of els.inspectorBody.querySelectorAll('.issue-item[data-issue-id]')) {
    const toggleHighlight = (restoreFocus = false) => {
      const issueId = row.getAttribute('data-issue-id');
      state.highlightedIssueId = state.highlightedIssueId === issueId ? null : issueId;
      renderAll();
      if (restoreFocus && issueId) {
        const updated = els.inspectorBody.querySelector(
          `.issue-item[data-issue-id="${CSS.escape(issueId)}"]`
        );
        updated?.focus();
      }
    };
    row.addEventListener('click', () => toggleHighlight(false));
    row.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        toggleHighlight(true);
      }
    });
  }

  // Fleet Job bindings
  document.getElementById('btnCancelJob')?.addEventListener('click', async () => {
    try {
      await apiPost(`/api/fleet/jobs/${encodeURIComponent(dev.serial)}/cancel`);
      showToast(`${dev.name} のジョブを停止しました`, 'warn');
      await scheduleRefresh();
    } catch (err) {
      showToast(`${dev.name} のジョブ停止に失敗しました: ${err?.message || String(err)}`, 'fail');
    }
  });

  // Console & Net bindings
  for (const btn of els.inspectorBody.querySelectorAll('[data-console-filter]')) {
    btn.addEventListener('click', () => {
      state.consoleFilter = btn.getAttribute('data-console-filter') || 'all';
      renderInspector();
    });
  }

  // Live Touch bindings
  if (state.openAccordions['live-touch'] && !shotUrl) {
    loadPreviewFrame(dev.serial);
  }

  const touchStageImgEl = document.getElementById('touchStageImg');
  const syncTouchStageOrientation = () => {
    const stageEl = touchStageImgEl?.closest('.touch-stage');
    if (
      !stageEl ||
      !(touchStageImgEl instanceof HTMLImageElement) ||
      touchStageImgEl.naturalWidth <= 0 ||
      touchStageImgEl.naturalHeight <= 0
    ) {
      return;
    }
    stageEl.dataset.orientation =
      touchStageImgEl.naturalWidth > touchStageImgEl.naturalHeight ? 'landscape' : 'portrait';
  };
  touchStageImgEl?.addEventListener('load', syncTouchStageOrientation);
  if (touchStageImgEl instanceof HTMLImageElement && touchStageImgEl.complete) {
    syncTouchStageOrientation();
  }

  touchStageImgEl?.addEventListener('click', async (e) => {
    const rect = e.target.getBoundingClientRect();
    const xPct = ((e.clientX - rect.left) / rect.width) * 100;
    const yPct = ((e.clientY - rect.top) / rect.height) * 100;
    const res = await apiPost(`/api/devices/${encodeURIComponent(dev.serial)}/touch`, {
      x_pct: Number(xPct.toFixed(1)),
      y_pct: Number(yPct.toFixed(1)),
    });
    showToast(`Tap sent to ${dev.name}: (${res.x}, ${res.y})`, 'info');
    await refreshDevicePreview(dev.serial);
  });

  document.getElementById('btnOpenFullscreenTouch')?.addEventListener('click', () => {
    openLiveTouchModal(getSelectedDevice() || dev);
  });

  document.getElementById('btnOpenNotifications')?.addEventListener('click', () => {
    openNotifyModal((getSelectedDevice() || dev)?.serial);
  });

  document.getElementById('btnRefreshTouchShot')?.addEventListener('click', (e) => {
    const btn = e.currentTarget instanceof HTMLButtonElement ? e.currentTarget : null;
    void refreshDevicePreview(dev.serial, {
      buttonEl: btn,
      showFeedback: true,
      deviceName: dev.name,
    });
  });

  for (const b of els.inspectorBody.querySelectorAll('[data-stream]')) {
    b.addEventListener('click', () => {
      state.streamTransport = b.getAttribute('data-stream');
      renderInspector();
    });
  }

  document.getElementById('btnTestSoftKbd')?.addEventListener('click', async () => {
    try {
      const res = await apiPost(`/api/devices/${encodeURIComponent(dev.serial)}/soft-keyboard`, {});
      const visible = Boolean(res.soft_keyboard_visible);
      showToast(
        `${dev.name}: ソフトキーボード ${visible ? '表示 (100dvh 検証)' : '非表示'}`,
        'info'
      );
      await refreshDevicePreview(dev.serial);
    } catch (err) {
      showToast(`ソフトキーボード切替に失敗: ${err.message}`, 'warn');
    }
  });

  // Hardware bindings
  document.getElementById('btnEnableWifiAdb')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget instanceof HTMLButtonElement ? e.currentTarget : null;
    if (btn) {
      btn.disabled = true;
    }
    try {
      const res = await apiPost(
        `/api/devices/${encodeURIComponent(dev.serial)}/wifi/enable`,
        {}
      );
      showToast(`${dev.name}: Wi-Fi化完了 (${res.target || ''})`, 'pass');
      await scheduleRefresh({ immediate: true });
    } catch (err) {
      showToast(`Wi-Fi化に失敗しました: ${err.message}`, 'fail');
    } finally {
      if (btn) {
        btn.disabled = false;
      }
    }
  });

  document.getElementById('btnDisableWifiAdb')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget instanceof HTMLButtonElement ? e.currentTarget : null;
    if (btn) {
      btn.disabled = true;
    }
    try {
      const res = await apiPost(
        `/api/devices/${encodeURIComponent(dev.serial)}/wifi/disable`,
        {}
      );
      const removed = Array.isArray(res.removed_targets) ? res.removed_targets.join(', ') : '';
      showToast(`${dev.name}: Wi-Fi解除完了${removed ? ` (${removed})` : ''}`, 'info');
      await scheduleRefresh({ immediate: true });
    } catch (err) {
      showToast(`Wi-Fi解除に失敗しました: ${err.message}`, 'fail');
    } finally {
      if (btn) {
        btn.disabled = false;
      }
    }
  });

  document.getElementById('btnToggleCharge80')?.addEventListener('click', async () => {
    try {
      const res = await apiPost(`/api/hardware/${encodeURIComponent(dev.serial)}/charge-limit`, {
        enabled: !dev.charging_cutoff_80,
      });
      showToast(`80%充電カットオフ: ${res.charging_cutoff_80 ? 'ON' : 'OFF'}`, 'pass');
      await scheduleRefresh();
    } catch (err) {
      showToast(`Hardware write blocked: ${err.message}`, 'fail');
    }
  });

  document.getElementById('btnVbusCycle')?.addEventListener('click', async () => {
    try {
      const res = await apiPost(`/api/hardware/${encodeURIComponent(dev.serial)}/vbus-cycle`, {
        delay_sec: 3,
      });
      showToast(`VBUS 3秒リセット完了 (${res.usb_port})`, 'warn');
      await scheduleRefresh();
    } catch (err) {
      showToast(`VBUS reset blocked: ${err.message}`, 'fail');
    }
  });
}

function renderAuditFilterChip() {
  if (!els.auditFilterChip || !els.auditFilterChipLabel) return;
  const activeSerials = Array.isArray(state.auditSerials) ? state.auditSerials.filter(Boolean) : [];
  if (activeSerials.length > 0) {
    const names = activeSerials.map((serial) => {
      const dev = state.devices.find((d) => d.serial === serial);
      return dev ? dev.name.replace(/\s*\(Mock\)\s*$/, '') : serial;
    });
    els.auditFilterChip.hidden = false;
    els.auditFilterChipLabel.textContent = `比較フィルタ (${activeSerials.length}台): ${names.join(', ')}`;
    els.auditFilterChip.title = `対象端末: ${names.join(', ')} (クリックで解除)`;
  } else {
    els.auditFilterChip.hidden = true;
    els.auditFilterChip.removeAttribute('title');
  }
}

function syncAuditScopeButtons(scope) {
  const normalized = scope === 'all' ? 'all' : 'issues';
  state.auditScope = normalized;
  syncToggleGroupButtons('[data-scope]', (b) => b.getAttribute('data-scope') === normalized);
}

function syncAuditSheetButtons(sheetMode) {
  const normalized = sheetMode === 'per_device' ? 'per_device' : 'single';
  state.auditSheetMode = normalized;
  syncToggleGroupButtons('[data-sheet]', (b) => b.getAttribute('data-sheet') === normalized);
}

function abortAuditDiff({ bumpSeq = true } = {}) {
  const controller = state.auditDiffAbortController;
  state.auditDiffAbortController = null;
  if (controller && !controller.signal.aborted) {
    controller.abort();
  }
  if (bumpSeq) {
    state.auditDiffSeq += 1;
  }
  state.auditDiffLoading = false;
}

function abortAuditHistoryLoad({ bumpSeq = true } = {}) {
  const controller = state.auditHistoryAbortController;
  state.auditHistoryAbortController = null;
  if (controller && !controller.signal.aborted) {
    controller.abort();
  }
  if (bumpSeq) {
    state.auditHistorySeq += 1;
  }
}

function clearAuditDiffState() {
  abortAuditDiff({ bumpSeq: true });
  state.auditBaselineId = '';
  state.auditDiff = null;
  state.auditDiffLoading = false;
  state.auditDiffError = null;
  if (els.auditBaselineSelect) {
    els.auditBaselineSelect.value = '';
  }
}

function populateAuditBaselineOptions(targetBundleId) {
  if (!els.auditBaselineSelect) return;
  const candidates = state.auditHistory.filter(
    (item) => item.bundle_id && item.bundle_id !== targetBundleId
  );
  const currentStillValid =
    Boolean(state.auditBaselineId) &&
    candidates.some((item) => item.bundle_id === state.auditBaselineId);
  let invalidated = false;
  if (!currentStillValid && state.auditBaselineId) {
    abortAuditDiff({ bumpSeq: true });
    state.auditBaselineId = '';
    state.auditDiff = null;
    state.auditDiffLoading = false;
    state.auditDiffError = null;
    invalidated = true;
  }
  const optionsHtml = [
    `<option value=""${!state.auditBaselineId ? ' selected' : ''}>比較なし</option>`,
    ...candidates.map((item) => {
      const label = `${item.bundle_id} · ${item.route || '/'} · ${item.deviceCount ?? 0}台`;
      const selected = item.bundle_id === state.auditBaselineId ? ' selected' : '';
      return `<option value="${escapeHtml(item.bundle_id)}"${selected}>${escapeHtml(label)}</option>`;
    }),
  ].join('');
  els.auditBaselineSelect.innerHTML = optionsHtml;
  if (invalidated && state.lastBundle) {
    renderAuditModalBody();
  }
}

async function loadAuditDiff(baselineId, targetId) {
  if (!baselineId || !targetId || baselineId === targetId) {
    clearAuditDiffState();
    renderAuditModalBody();
    return;
  }
  abortAuditDiff({ bumpSeq: false });
  const seq = ++state.auditDiffSeq;
  const controller = new AbortController();
  state.auditDiffAbortController = controller;
  state.auditBaselineId = baselineId;
  state.auditDiff = null;
  state.auditDiffLoading = true;
  state.auditDiffError = null;
  renderAuditModalBody();
  try {
    const query = new URLSearchParams({ baseline: baselineId, target: targetId }).toString();
    const diff = await apiGet(`/api/audit-bundles/diff?${query}`, { signal: controller.signal });
    if (seq !== state.auditDiffSeq || !els.auditModal?.open) return;
    state.auditDiff = diff;
    state.auditDiffLoading = false;
    state.auditDiffError = null;
    renderAuditModalBody();
  } catch (err) {
    if (
      crossViewCoordinator.isAbortError(err) ||
      controller.signal.aborted ||
      seq !== state.auditDiffSeq
    ) {
      return;
    }
    state.auditDiff = null;
    state.auditDiffLoading = false;
    state.auditDiffError = err.message || '差分の取得に失敗しました';
    renderAuditModalBody();
    showToast(`差分比較に失敗しました: ${state.auditDiffError}`, 'fail');
  } finally {
    if (state.auditDiffAbortController === controller) {
      state.auditDiffAbortController = null;
    }
  }
}

async function refreshAuditHistory(selectedBundleId = null) {
  if (!els.auditHistorySelect) return;
  try {
    const items = await apiGet('/api/audit-bundles');
    state.auditHistory = Array.isArray(items) ? items : [];
    if (els.btnAuditReloadLatest) {
      els.btnAuditReloadLatest.disabled = state.auditHistory.length === 0;
    }
    if (!state.auditHistory.length) {
      els.auditHistorySelect.innerHTML = '<option value="">履歴なし</option>';
      populateAuditBaselineOptions('');
      return;
    }
    const targetId = selectedBundleId || state.lastBundle?.bundle_id || state.auditHistory[0].bundle_id;
    els.auditHistorySelect.innerHTML = state.auditHistory
      .map((item) => {
        const label = `${item.bundle_id} · ${item.route || '/'} · ${item.deviceCount ?? 0}台`;
        const selected = item.bundle_id === targetId ? ' selected' : '';
        return `<option value="${escapeHtml(item.bundle_id)}"${selected}>${escapeHtml(label)}</option>`;
      })
      .join('');
    populateAuditBaselineOptions(targetId);
  } catch {
    // Keep existing options if history fetch fails transiently
  }
}

function resolveAuditBundleMetadata(bundleId, auditJson, fallbacks = {}) {
  const historyRecord =
    state.auditHistory.find((item) => item.bundle_id === bundleId) || null;
  const scope =
    auditJson?.scope === 'all' || auditJson?.scope === 'issues'
      ? auditJson.scope
      : historyRecord?.scope === 'all' || historyRecord?.scope === 'issues'
        ? historyRecord.scope
        : fallbacks.scope;
  const sheetMode =
    auditJson?.sheetMode === 'per_device' || auditJson?.sheetMode === 'single'
      ? auditJson.sheetMode
      : historyRecord?.sheetMode === 'per_device' || historyRecord?.sheetMode === 'single'
        ? historyRecord.sheetMode
        : fallbacks.sheetMode;
  const rawSerials = Array.isArray(auditJson?.serials)
    ? auditJson.serials
    : auditJson && Object.prototype.hasOwnProperty.call(auditJson, 'serials')
      ? null
      : Array.isArray(historyRecord?.serials)
        ? historyRecord.serials
        : fallbacks.serials;
  const filteredSerials = Array.isArray(rawSerials) ? rawSerials.filter(Boolean) : [];
  const serials = filteredSerials.length ? [...new Set(filteredSerials)] : null;
  return { historyRecord, scope, sheetMode, serials };
}

async function loadAuditBundleFromHistory(bundleId) {
  if (!bundleId) return;
  abortAuditGeneration({ bumpSeq: true });
  abortAuditHistoryLoad({ bumpSeq: false });
  abortAuditDiff({ bumpSeq: true });
  const historySeq = ++state.auditHistorySeq;
  const historyController = new AbortController();
  state.auditHistoryAbortController = historyController;
  const baselineId =
    state.auditBaselineId &&
    state.auditBaselineId !== bundleId &&
    (!state.auditHistory.length ||
      state.auditHistory.some((item) => item.bundle_id === state.auditBaselineId))
      ? state.auditBaselineId
      : '';
  const diffSeq = baselineId ? ++state.auditDiffSeq : state.auditDiffSeq;
  const diffController = baselineId ? new AbortController() : null;
  if (diffController) {
    state.auditDiffAbortController = diffController;
  }
  let diffSettled = false;
  let settledDiffOutcome = null;
  const diffPromise = baselineId
    ? apiGet(
        `/api/audit-bundles/diff?${new URLSearchParams({
          baseline: baselineId,
          target: bundleId,
        }).toString()}`,
        { signal: diffController.signal }
      ).then(
        (diff) => {
          diffSettled = true;
          settledDiffOutcome = { ok: true, diff };
          return settledDiffOutcome;
        },
        (err) => {
          diffSettled = true;
          settledDiffOutcome = { ok: false, err };
          return settledDiffOutcome;
        }
      )
    : null;
  try {
    const base = `/api/audit-bundle/${encodeURIComponent(bundleId)}/file`;
    const [jsonRes, mdRes] = await Promise.all([
      fetch(`${base}/audit-bundle.json`, { signal: historyController.signal }),
      fetch(`${base}/fix-plan.md`, { signal: historyController.signal }),
    ]);
    if (historySeq !== state.auditHistorySeq || !els.auditModal?.open) return;
    if (!jsonRes.ok || !mdRes.ok) {
      throw new Error(`HTTP ${!jsonRes.ok ? jsonRes.status : mdRes.status}`);
    }
    const [auditJson, fixPlanMd] = await Promise.all([jsonRes.json(), mdRes.text()]);
    if (historySeq !== state.auditHistorySeq || !els.auditModal?.open) return;
    const {
      historyRecord,
      scope: resolvedScope,
      sheetMode: resolvedSheetMode,
      serials: resolvedSerials,
    } = resolveAuditBundleMetadata(bundleId, auditJson, {
      scope: 'issues',
      sheetMode: 'single',
      serials: null,
    });

    state.lastBundle = {
      bundle_id: bundleId,
      contact_sheet_files: Array.isArray(auditJson.contactSheetFiles)
        ? auditJson.contactSheetFiles
        : [],
      archive_filename: historyRecord?.archiveFilename || `audit-bundle-${bundleId}.zip`,
      fix_plan_md: fixPlanMd,
      audit_json: auditJson,
    };
    syncAuditScopeButtons(resolvedScope);
    syncAuditSheetButtons(resolvedSheetMode);
    state.auditSerials = resolvedSerials;
    populateAuditBaselineOptions(bundleId);
    if (diffPromise && diffSeq === state.auditDiffSeq && state.auditBaselineId === baselineId) {
      if (!diffSettled) {
        state.auditDiff = null;
        state.auditDiffLoading = true;
        state.auditDiffError = null;
        renderAuditModalBody();
      }
      const diffOutcome = diffSettled ? settledDiffOutcome : await diffPromise;
      if (historySeq !== state.auditHistorySeq || !els.auditModal?.open) return;
      if (diffSeq === state.auditDiffSeq && state.auditBaselineId === baselineId) {
        state.auditDiffLoading = false;
        if (diffOutcome.ok) {
          state.auditDiff = diffOutcome.diff;
          state.auditDiffError = null;
          renderAuditModalBody();
        } else if (
          !crossViewCoordinator.isAbortError(diffOutcome.err) &&
          !diffController?.signal.aborted
        ) {
          state.auditDiff = null;
          state.auditDiffError = diffOutcome.err?.message || '差分の取得に失敗しました';
          renderAuditModalBody();
          showToast(`差分比較に失敗しました: ${state.auditDiffError}`, 'fail');
        }
      }
    } else if (!baselineId) {
      abortAuditDiff({ bumpSeq: true });
      state.auditDiff = null;
      state.auditDiffLoading = false;
      state.auditDiffError = null;
      renderAuditModalBody();
    } else if (
      state.auditBaselineId &&
      state.auditBaselineId !== bundleId &&
      diffSeq === state.auditDiffSeq
    ) {
      await loadAuditDiff(state.auditBaselineId, bundleId);
      if (historySeq !== state.auditHistorySeq || !els.auditModal?.open) return;
    } else {
      renderAuditModalBody();
    }
    if (historySeq !== state.auditHistorySeq || !els.auditModal?.open) return;
    showToast(`過去の監査バンドル (${bundleId}) を読み込みました`, 'info');
  } catch (err) {
    if (diffPromise && diffSeq === state.auditDiffSeq) {
      abortAuditDiff({ bumpSeq: true });
    }
    if (
      crossViewCoordinator.isAbortError(err) ||
      historyController.signal.aborted ||
      historySeq !== state.auditHistorySeq ||
      !els.auditModal?.open
    ) {
      return;
    }
    showToast(`履歴バンドル読み込み失敗: ${err.message}`, 'fail');
  } finally {
    if (state.auditHistoryAbortController === historyController) {
      state.auditHistoryAbortController = null;
    }
    if (diffController && state.auditDiffAbortController === diffController) {
      state.auditDiffAbortController = null;
    }
  }
}

async function copyTextToClipboard(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // Fallback below when clipboard permission is restricted
    }
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  const ok = document.execCommand('copy');
  ta.remove();
  if (!ok) {
    throw new Error('Clipboard write failed');
  }
}

function formatAuditTimestamp(rawIso) {
  if (!rawIso) return '—';
  const dt = new Date(rawIso);
  if (Number.isNaN(dt.getTime())) return String(rawIso);
  const pad = (n) => String(n).padStart(2, '0');
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}:${pad(dt.getSeconds())}`;
}

function classifyAuditEntry(entry) {
  const qaList = Array.isArray(entry?.qaIssues) ? entry.qaIssues : [];
  const consoleList = Array.isArray(entry?.consoleErrors) ? entry.consoleErrors : [];
  const netList = Array.isArray(entry?.failedRequests) ? entry.failedRequests : [];
  const blackScreen = entry?.blackScreenDetected === true;
  const rawScroll = Number(entry?.scrollPercent);
  const scrollPercent =
    Number.isFinite(rawScroll) && rawScroll > 0 ? Math.min(100, Math.round(rawScroll)) : 0;
  const softKeyboardVisible = entry?.softKeyboardVisible === true;
  const totalErr = consoleList.length + netList.length;
  const rawStatus = typeof entry?.status === 'string' ? entry.status.toUpperCase() : '';
  const status =
    rawStatus === 'ERR' || rawStatus === 'QA' || rawStatus === 'PASS'
      ? rawStatus
      : blackScreen || totalErr > 0
        ? 'ERR'
        : qaList.length > 0
          ? 'QA'
          : 'PASS';
  const cls = status === 'ERR' ? 'status-fail' : status === 'QA' ? 'status-warn' : 'status-pass';
  return {
    status,
    cls,
    qaCount: qaList.length,
    consoleErr: consoleList.length,
    netErr: netList.length,
    totalErr,
    blackScreen,
    scrollPercent,
    softKeyboardVisible,
  };
}

const COMPACT_AUDIT_MODAL_MEDIA = '(max-width: 1024px)';

function isCompactAuditViewport() {
  return Boolean(window.matchMedia?.(COMPACT_AUDIT_MODAL_MEDIA)?.matches);
}

function setAuditOptionsExpanded(expanded) {
  if (!els.auditModal || !els.btnToggleAuditOptions) return;
  const isExpanded = Boolean(expanded);
  els.auditModal.classList.toggle('is-audit-options-expanded', isExpanded);
  els.btnToggleAuditOptions.setAttribute('aria-expanded', String(isExpanded));
}

function setAuditDevicesExpanded(expanded) {
  if (!els.auditDeviceStrip || !els.btnToggleAuditDevices) return;
  const isExpanded = Boolean(expanded);
  els.auditDeviceStrip.hidden = !isExpanded;
  els.btnToggleAuditDevices.setAttribute('aria-expanded', String(isExpanded));
}

function isAuditMoreExportsOpen() {
  return Boolean(els.auditMoreExports?.classList.contains('is-open'));
}

function getAuditMoreExportsFocusableElements() {
  const menu = els.auditMoreExportsMenu;
  if (!(menu instanceof HTMLElement) || !isAuditMoreExportsOpen()) return [];
  return getVisibleFocusableElements(menu);
}

function trapAuditMoreExportsTab(event) {
  trapScopedTab(event, getAuditMoreExportsFocusableElements(), {
    boundaryOnly: false,
    preventScroll: true,
  });
}

function handleAuditMoreExportsArrowNavigation(event) {
  const focusables = getAuditMoreExportsFocusableElements();
  if (focusables.length === 0) return;
  event.preventDefault();
  const activeIndex = focusables.indexOf(document.activeElement);
  let nextIndex = 0;
  if (event.key === 'ArrowDown') {
    nextIndex = activeIndex === -1 ? 0 : (activeIndex + 1) % focusables.length;
  } else if (event.key === 'ArrowUp') {
    nextIndex =
      activeIndex === -1
        ? focusables.length - 1
        : (activeIndex - 1 + focusables.length) % focusables.length;
  } else if (event.key === 'Home') {
    nextIndex = 0;
  } else if (event.key === 'End') {
    nextIndex = focusables.length - 1;
  }
  focusables[nextIndex].focus({ preventScroll: true });
}

function setAuditMoreExportsOpen(open, { focusFirst = false, restoreFocus = false } = {}) {
  if (!els.auditMoreExports || !els.btnAuditMoreExports) return;
  const shouldOpen = Boolean(open) && isCompactAuditViewport();
  els.auditMoreExports.classList.toggle('is-open', shouldOpen);
  els.btnAuditMoreExports.setAttribute('aria-expanded', String(shouldOpen));
  if (shouldOpen && focusFirst) {
    const firstItem = getAuditMoreExportsFocusableElements()[0];
    if (firstItem instanceof HTMLElement) {
      firstItem.focus({ preventScroll: true });
    }
  } else if (!shouldOpen && restoreFocus && isElementVisibleForFocus(els.btnAuditMoreExports)) {
    els.btnAuditMoreExports.focus({ preventScroll: true });
  }
}

function renderAuditOverview(bundle) {
  if (!els.auditSummaryBar || !els.auditDeviceStrip) return;
  const auditJson = bundle?.audit_json || {};
  const devices = Array.isArray(auditJson.devices) ? auditJson.devices : [];
  if (els.auditDevicesToggleLabel) {
    els.auditDevicesToggleLabel.textContent = `端末一覧 (${devices.length}台)`;
  }
  const targetUrl = auditJson.targetUrl || els.targetUrlInput?.value.trim() || '—';
  const timestamp = formatAuditTimestamp(auditJson.generatedAt);

  let passCount = 0;
  let qaCount = 0;
  let errCount = 0;
  const classified = devices.map((entry) => {
    const info = classifyAuditEntry(entry);
    if (info.status === 'ERR') errCount += 1;
    else if (info.status === 'QA') qaCount += 1;
    else passCount += 1;
    return { entry, info };
  });

  const activeDiff =
    state.auditBaselineId &&
    state.auditDiff &&
    state.auditDiff.target?.bundle_id === bundle?.bundle_id &&
    state.auditDiff.baseline?.bundle_id === state.auditBaselineId
      ? state.auditDiff
      : null;
  const deltaSummaryHtml = activeDiff
    ? `
      <div class="audit-delta-summary mono" id="auditDeltaSummary" data-audit-delta-summary>
        <span class="delta-resolved">解消 ${activeDiff.summary?.resolvedCount ?? 0}</span>
        <span class="delta-sep" aria-hidden="true">·</span>
        <span class="delta-regressed">回帰 ${activeDiff.summary?.regressedCount ?? 0}</span>
        <span class="delta-sep" aria-hidden="true">·</span>
        <span class="delta-persisting">継続 ${activeDiff.summary?.persistingCount ?? 0}</span>
      </div>`
    : '';

  els.auditSummaryBar.innerHTML = `
    <div class="audit-summary-bar__meta mono">
      <span class="audit-summary-bar__url" title="${escapeHtml(targetUrl)}">${escapeHtml(targetUrl)}</span>
      <span class="audit-summary-bar__time" data-audit-timestamp>${escapeHtml(timestamp)}</span>
      <span class="audit-summary-bar__count" data-audit-device-count>${devices.length}台</span>
    </div>
    <div class="audit-summary-bar__badges">
      <div class="summary-strip mono" id="auditSummaryBadges">
        <span class="sum-pass">PASS ${passCount}</span>
        <span class="sum-warn">QA ${qaCount}</span>
        <span class="sum-fail">ERR ${errCount}</span>
      </div>
      ${deltaSummaryHtml}
    </div>
  `;

  if (!classified.length) {
    els.auditDeviceStrip.innerHTML =
      '<div class="device-sub mono">含まれる端末データがありません。</div>';
    return;
  }

  els.auditDeviceStrip.innerHTML = classified
    .map(({ entry, info }) => {
      const serial = String(entry?.serial || '');
      const liveDev = state.devices.find((d) => d.serial === serial) || null;
      const thumbUrl = serial ? getPreviewSrc(serial) : '';
      const isTablet =
        entry?.formFactor === 'tablet' ||
        liveDev?.form_factor === 'tablet' ||
        /ipad|tablet/i.test(String(entry?.device || entry?.os || ''));
      const caps = Array.isArray(entry?.capabilities)
        ? entry.capabilities
        : Array.isArray(liveDev?.capabilities)
          ? liveDev.capabilities
          : [];
      const limitedCap =
        caps.length > 0 && !caps.includes('live_touch')
          ? `<span class="audit-cap-tag mono">${escapeHtml(caps.join(','))}</span>`
          : '';
      const statusTags = [];
      if (info.blackScreen) {
        statusTags.push(
          '<span class="audit-hitl-tag mono" title="FLAG_SECURE black screen detected">HITL</span>'
        );
      }
      if (info.scrollPercent > 0) {
        statusTags.push(`<span class="audit-vp-tag mono">Scroll ${info.scrollPercent}%</span>`);
      }
      if (info.softKeyboardVisible) {
        statusTags.push('<span class="audit-vp-tag mono" title="Soft keyboard open">KBD</span>');
      }
      if (limitedCap) {
        statusTags.push(limitedCap);
      }
      const tagsRow = statusTags.length
        ? `<div class="audit-device-chip__tags mono">${statusTags.join('')}</div>`
        : '';
      const lcpText =
        typeof entry?.lcpSec === 'number' && Number.isFinite(entry.lcpSec)
          ? `${entry.lcpSec.toFixed(1)}s`
          : '—';
      const osMeta = [entry?.os, entry?.viewport].filter(Boolean).join(' · ') || '—';
      const fallbackTag = /ios|ipad/i.test(String(entry?.os || '')) ? 'iOS' : 'DEV';

      return `
        <div class="audit-device-chip" data-audit-serial="${escapeHtml(serial)}">
          <div class="audit-device-chip__thumb${isTablet ? ' is-landscape' : ''}">
            ${thumbUrl ? `<img src="${thumbUrl}" alt="${escapeHtml(entry?.device || serial)}" />` : `<span class="mono">${escapeHtml(fallbackTag)}</span>`}
          </div>
          <div class="audit-device-chip__info">
            <div class="audit-device-chip__head">
              <span class="audit-device-chip__name" title="${escapeHtml(entry?.device || serial)}">${escapeHtml(entry?.device || serial || 'Unknown')}</span>
              <span class="status-dot mono ${info.cls}">${info.status}</span>
            </div>
            <div class="audit-device-chip__sub mono">${escapeHtml(osMeta)}</div>
            <div class="audit-device-chip__metrics mono">
              <span>QA ${info.qaCount}</span>
              <span>ERR ${info.totalErr}</span>
              <span>LCP ${escapeHtml(lcpText)}</span>
            </div>
            ${tagsRow}
          </div>
        </div>`;
    })
    .join('');
}

function syncToggleGroupButtons(selector, activeTarget) {
  const isPredicate = typeof activeTarget === 'function';
  for (const b of document.querySelectorAll(selector)) {
    const active = Boolean(isPredicate ? activeTarget(b) : b === activeTarget);
    b.classList.toggle('is-active', active);
    b.setAttribute('aria-pressed', String(active));
  }
}

function syncTablistState(tablist, activeTab = null) {
  if (!tablist) return;
  const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
  if (!tabs.length) return;
  const selectedTab =
    (activeTab && tabs.includes(activeTab) ? activeTab : null) ||
    tabs.find((tab) => tab.getAttribute('aria-selected') === 'true' || tab.classList.contains('is-active')) ||
    tabs[0];
  for (const tab of tabs) {
    const active = tab === selectedTab;
    tab.classList.toggle('is-active', active);
    tab.setAttribute('aria-selected', String(active));
    tab.setAttribute('tabindex', active ? '0' : '-1');
  }
  const panelId = selectedTab.getAttribute('aria-controls');
  if (panelId && selectedTab.id) {
    const panel = document.getElementById(panelId);
    if (panel) {
      panel.setAttribute('aria-labelledby', selectedTab.id);
    }
  }
}

function formatLcpDeltaDisplay(delta) {
  if (typeof delta !== 'number' || !Number.isFinite(delta)) {
    return { text: '—', cls: '' };
  }
  if (Math.abs(delta) < 0.005) {
    return { text: '0.0s', cls: '' };
  }
  if (delta > 0) {
    return { text: `+${delta.toFixed(1)}s`, cls: ' is-slower' };
  }
  return { text: `${delta.toFixed(1)}s`, cls: ' is-faster' };
}

function renderAuditDiffTab(bundle) {
  if (!state.auditBaselineId) {
    return '<div class="audit-diff-empty">ヘッダーの「比較基準」から過去のバンドルを選択すると、端末ごとの解消・回帰・継続と LCP 差分を表示します。</div>';
  }
  if (state.auditDiffLoading) {
    return '<div class="audit-diff-empty mono">差分を計算しています...</div>';
  }
  if (state.auditDiffError) {
    return `<div class="audit-diff-empty">差分を取得できませんでした: ${escapeHtml(state.auditDiffError)}</div>`;
  }
  const diff = state.auditDiff;
  if (
    !diff ||
    diff.target?.bundle_id !== bundle?.bundle_id ||
    diff.baseline?.bundle_id !== state.auditBaselineId
  ) {
    return '<div class="audit-diff-empty">比較基準を選択して差分を表示してください。</div>';
  }

  const statusRank = { PASS: 0, QA: 1, ERR: 2 };
  const sharedDevices = Array.isArray(diff.devices) ? diff.devices : [];
  const addedDevices = Array.isArray(diff.addedDevices) ? diff.addedDevices : [];
  const removedDevices = Array.isArray(diff.removedDevices) ? diff.removedDevices : [];

  const sharedRowsHtml = sharedDevices
    .map((dev) => {
      const baseStatus = dev.baselineStatus || 'PASS';
      const targetStatus = dev.targetStatus || 'PASS';
      const regressed = Array.isArray(dev.regressed) ? dev.regressed : [];
      const resolved = Array.isArray(dev.resolved) ? dev.resolved : [];
      const persisting = Array.isArray(dev.persisting) ? dev.persisting : [];
      const worsened =
        (statusRank[targetStatus] ?? 0) > (statusRank[baseStatus] ?? 0) || regressed.length > 0;
      const improved =
        !worsened &&
        ((statusRank[targetStatus] ?? 0) < (statusRank[baseStatus] ?? 0) || resolved.length > 0);
      const rowCls = worsened ? ' is-regressed' : improved ? ' is-improved' : '';
      const pillCls = worsened ? ' is-regressed' : improved ? ' is-improved' : '';
      const lcpInfo = formatLcpDeltaDisplay(dev.lcpDeltaSec);
      const hasIssues = regressed.length > 0 || resolved.length > 0 || persisting.length > 0;

      const issueLines = [
        ...regressed.map(
          (item) => `
          <div class="audit-diff-issue">
            <span class="audit-diff-badge is-regressed">回帰</span>
            <span class="audit-diff-issue__text mono">${escapeHtml(item.summary || '')}</span>
          </div>`
        ),
        ...resolved.map(
          (item) => `
          <div class="audit-diff-issue">
            <span class="audit-diff-badge is-resolved">解消</span>
            <span class="audit-diff-issue__text">${escapeHtml(item.summary || '')}</span>
          </div>`
        ),
        ...persisting.map(
          (item) => `
          <div class="audit-diff-issue">
            <span class="audit-diff-badge is-persisting">継続</span>
            <span class="audit-diff-issue__text">${escapeHtml(item.summary || '')}</span>
          </div>`
        ),
      ].join('');

      return `
        <div class="audit-diff-row${rowCls}" data-diff-serial="${escapeHtml(dev.serial || '')}">
          <div class="audit-diff-row__main">
            <div class="audit-diff-row__head">
              <span class="audit-diff-row__device">${escapeHtml(dev.device || dev.serial || 'Unknown')}</span>
              <span class="audit-diff-transition mono${pillCls}">${escapeHtml(baseStatus)} → ${escapeHtml(targetStatus)}</span>
              ${!hasIssues ? '<span class="audit-diff-row__unchanged">変更なし</span>' : ''}
            </div>
            ${hasIssues ? `<div class="audit-diff-issues">${issueLines}</div>` : ''}
          </div>
          <div class="audit-diff-row__metrics">
            <span class="audit-diff-metric-label">LCP</span>
            <span class="audit-diff-lcp mono${lcpInfo.cls}">${escapeHtml(lcpInfo.text)}</span>
          </div>
        </div>`;
    })
    .join('');

  const addedRowsHtml = addedDevices
    .map(
      (dev) => `
      <div class="audit-diff-row" data-diff-added="${escapeHtml(dev.serial || '')}">
        <div class="audit-diff-row__main">
          <div class="audit-diff-row__head">
            <span class="audit-diff-row__device">${escapeHtml(dev.device || dev.serial || 'Unknown')}</span>
            <span class="audit-diff-transition mono is-added">追加 (${escapeHtml(dev.status || 'PASS')})</span>
            <span class="audit-diff-row__unchanged">比較基準に未接続</span>
          </div>
        </div>
        <div class="audit-diff-row__metrics">
          <span class="audit-diff-metric-label">LCP</span>
          <span class="audit-diff-lcp mono">—</span>
        </div>
      </div>`
    )
    .join('');

  const removedRowsHtml = removedDevices
    .map(
      (dev) => `
      <div class="audit-diff-row" data-diff-removed="${escapeHtml(dev.serial || '')}">
        <div class="audit-diff-row__main">
          <div class="audit-diff-row__head">
            <span class="audit-diff-row__device">${escapeHtml(dev.device || dev.serial || 'Unknown')}</span>
            <span class="audit-diff-transition mono">除外 (${escapeHtml(dev.status || 'PASS')})</span>
            <span class="audit-diff-row__unchanged">対象バンドルに未接続</span>
          </div>
        </div>
        <div class="audit-diff-row__metrics">
          <span class="audit-diff-metric-label">LCP</span>
          <span class="audit-diff-lcp mono">—</span>
        </div>
      </div>`
    )
    .join('');

  const rowsHtml =
    sharedRowsHtml + addedRowsHtml + removedRowsHtml ||
    '<div class="audit-diff-empty">比較対象の端末データがありません。</div>';

  return `
    <section class="audit-diff-panel" id="auditDiffPanel" aria-label="回帰差分比較">
      <div class="audit-diff-panel__head">
        <div class="audit-diff-panel__title">
          <span class="audit-diff-panel__label">差分比較:</span>
          <span class="audit-diff-panel__ids mono">${escapeHtml(diff.baseline?.bundle_id || '')} → ${escapeHtml(diff.target?.bundle_id || '')}</span>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" id="btnCopyDiffMd">差分Markdownコピー</button>
      </div>
      <div class="audit-diff-list">
        ${rowsHtml}
      </div>
    </section>
  `;
}

function renderAuditModalBody() {
  const activePreviewTab = document.querySelector(
    `[role="tablist"][aria-label="Audit preview tab"] [data-preview="${CSS.escape(state.auditPreviewTab)}"]`
  );
  if (activePreviewTab) {
    syncTablistState(activePreviewTab.closest('[role="tablist"]'), activePreviewTab);
  }

  const b = state.lastBundle;
  if (!b) return;

  renderAuditFilterChip();
  renderAuditOverview(b);

  const files = Array.isArray(b.contact_sheet_files) ? b.contact_sheet_files : [];
  syncAuditExportActionsState();
  if (els.btnDownloadPng) {
    if (files[0]) {
      els.btnDownloadPng.href = `/api/audit-bundle/${encodeURIComponent(b.bundle_id)}/file/${encodeURIComponent(files[0])}`;
      els.btnDownloadPng.download = files[0];
      els.btnDownloadPng.classList.remove('is-disabled');
      els.btnDownloadPng.removeAttribute('aria-disabled');
      els.btnDownloadPng.removeAttribute('tabindex');
    } else {
      els.btnDownloadPng.removeAttribute('href');
      els.btnDownloadPng.removeAttribute('download');
      els.btnDownloadPng.classList.add('is-disabled');
      els.btnDownloadPng.setAttribute('aria-disabled', 'true');
      els.btnDownloadPng.setAttribute('tabindex', '-1');
    }
  }

  if (state.auditPreviewTab === 'sheet') {
    if (!files.length) {
      els.auditModalBody.innerHTML = '<div class="device-sub">No contact sheet image generated.</div>';
    } else if (files.length > 1 || b.audit_json?.sheetMode === 'per_device') {
      els.auditModalBody.innerHTML = files
        .map((f) => {
          const src = `/api/audit-bundle/${encodeURIComponent(b.bundle_id)}/file/${encodeURIComponent(f)}`;
          return `
            <div class="audit-sheet-card">
              <div class="audit-sheet-card__head">
                <span class="audit-sheet-card__name mono">${escapeHtml(f)}</span>
                <a class="btn btn-secondary btn-sm audit-sheet-download" download="${escapeHtml(f)}" href="${src}">PNG保存</a>
              </div>
              <img class="audit-sheet-img" src="${src}" alt="Audit contact sheet ${escapeHtml(f)}" />
            </div>`;
        })
        .join('');
    } else {
      const src = `/api/audit-bundle/${encodeURIComponent(b.bundle_id)}/file/${encodeURIComponent(files[0])}`;
      els.auditModalBody.innerHTML = `<img class="audit-sheet-img" src="${src}" alt="Audit contact sheet ${escapeHtml(files[0])}" />`;
    }
  } else if (state.auditPreviewTab === 'md') {
    els.auditModalBody.innerHTML = `<pre class="mono">${escapeHtml(b.fix_plan_md || '')}</pre>`;
  } else if (state.auditPreviewTab === 'diff') {
    els.auditModalBody.innerHTML = renderAuditDiffTab(b);
    document.getElementById('btnCopyDiffMd')?.addEventListener('click', async () => {
      const md = state.auditDiff?.diff_md || '';
      if (!md) return;
      try {
        await copyTextToClipboard(md);
        showToast('差分 Markdown をクリップボードへコピーしました', 'pass');
      } catch (err) {
        showToast(`コピー失敗: ${err.message}`, 'fail');
      }
    });
  } else {
    els.auditModalBody.innerHTML = `<pre class="mono">${escapeHtml(JSON.stringify(b.audit_json || {}, null, 2))}</pre>`;
  }
}

function syncAuditExportActionsState() {
  const busy = Boolean(state.auditGenerationInFlight);
  const b = state.lastBundle;
  const historyRecord = b
    ? state.auditHistory.find((item) => item.bundle_id === b.bundle_id) || null
    : null;
  const archiveUnavailable = !b || (historyRecord && historyRecord.hasArchive === false);

  if (els.btnDownloadZip) {
    if (busy || archiveUnavailable) {
      if (archiveUnavailable) {
        els.btnDownloadZip.removeAttribute('href');
        els.btnDownloadZip.removeAttribute('download');
      }
      els.btnDownloadZip.classList.add('is-disabled');
      els.btnDownloadZip.setAttribute('aria-disabled', 'true');
      els.btnDownloadZip.setAttribute('tabindex', '-1');
    } else {
      const archiveName = b.archive_filename || `audit-bundle-${b.bundle_id}.zip`;
      els.btnDownloadZip.href = `/api/audit-bundle/${encodeURIComponent(b.bundle_id)}/archive`;
      els.btnDownloadZip.download = archiveName;
      els.btnDownloadZip.classList.remove('is-disabled');
      els.btnDownloadZip.removeAttribute('aria-disabled');
      els.btnDownloadZip.removeAttribute('tabindex');
    }
  }
  if (els.btnCopyMd) {
    els.btnCopyMd.disabled = busy || !b;
  }
  if (els.btnAuditMoreExports) {
    if (busy) {
      setAuditMoreExportsOpen(false);
    }
    els.btnAuditMoreExports.disabled = busy || !b;
  }
}

function setAuditModalBusy(busy) {
  const modalBusy = Boolean(busy && els.auditModal?.open);
  if (els.auditModal) {
    els.auditModal.classList.toggle('is-loading', modalBusy);
    if (modalBusy) {
      els.auditModal.setAttribute('aria-busy', 'true');
    } else {
      els.auditModal.removeAttribute('aria-busy');
    }
  }
  if (els.auditModalBody) {
    els.auditModalBody.classList.toggle('is-loading', modalBusy);
    if (modalBusy) {
      els.auditModalBody.setAttribute('aria-busy', 'true');
    } else {
      els.auditModalBody.removeAttribute('aria-busy');
    }
  }
  if (els.auditModalStatusBanner) {
    els.auditModalStatusBanner.hidden = !modalBusy;
  }
  syncAuditExportActionsState();
}

function abortAuditGeneration({ bumpSeq = true } = {}) {
  const controller = state.auditGenerationAbortController;
  state.auditGenerationAbortController = null;
  if (controller && !controller.signal.aborted) {
    controller.abort();
  }
  if (bumpSeq) {
    state.auditGenerationSeq += 1;
  }
  if (state.auditGenerationTriggerEl) {
    setButtonBusy(state.auditGenerationTriggerEl, false);
    state.auditGenerationTriggerEl = null;
  }
  state.auditGenerationInFlight = false;
  setAuditModalBusy(false);
}

async function generateAndShowAuditModal(serials = state.auditSerials, { triggerEl = null } = {}) {
  const pendingReturnFocus = !els.auditModal?.open ? captureFocusTarget() : null;
  abortAuditGeneration({ bumpSeq: false });
  abortAuditHistoryLoad({ bumpSeq: true });
  abortAuditDiff({ bumpSeq: true });
  const seq = ++state.auditGenerationSeq;
  const controller = new AbortController();
  state.auditGenerationAbortController = controller;
  const activeTriggerEl = triggerEl instanceof HTMLElement ? triggerEl : null;
  state.auditGenerationTriggerEl = activeTriggerEl;
  if (activeTriggerEl) {
    setButtonBusy(activeTriggerEl, true);
  }
  state.auditGenerationInFlight = true;
  if (els.auditModal?.open) {
    setAuditModalBusy(true);
  }
  stopLiveMonitor();
  try {
    const normalizedSerials =
      Array.isArray(serials) && serials.filter(Boolean).length
        ? [...new Set(serials.filter(Boolean))]
        : null;
    state.auditSerials = normalizedSerials;
    renderAuditFilterChip();

    const url = els.targetUrlInput.value.trim();
    const bundle = await apiPost(
      '/api/audit-bundle',
      {
        url,
        scope: state.auditScope,
        sheet_mode: state.auditSheetMode,
        serials: state.auditSerials,
      },
      { signal: controller.signal, timeoutMs: QA_API_POST_TIMEOUT_MS }
    );
    if (seq !== state.auditGenerationSeq) return;
    state.lastBundle = bundle;
    state.auditDiff = null;
    state.auditDiffError = null;
    const baselineId =
      state.auditBaselineId && state.auditBaselineId !== bundle.bundle_id
        ? state.auditBaselineId
        : '';
    if (!baselineId) {
      state.auditDiffSeq += 1;
      state.auditDiffLoading = false;
    }
    renderAuditModalBody();
    if (!els.auditModal.open) {
      setAuditOptionsExpanded(!isCompactAuditViewport());
      setAuditDevicesExpanded(!isCompactAuditViewport());
      setAuditMoreExportsOpen(false);
      if (els.auditModalContent) {
        els.auditModalContent.scrollTop = 0;
      }
      state.auditModalReturnFocus = pendingReturnFocus || captureFocusTarget();
      els.auditModal.showModal();
      registerOpenModal(els.auditModal);
      if (!els.auditModal.contains(document.activeElement)) {
        document.getElementById('btnCloseAuditModal')?.focus();
      }
    }
    const followUps = [refreshAuditHistory(bundle.bundle_id)];
    if (baselineId) {
      followUps.push(loadAuditDiff(baselineId, bundle.bundle_id));
    }
    void Promise.allSettled(followUps);
  } catch (err) {
    if (crossViewCoordinator.isAbortError(err) || seq !== state.auditGenerationSeq) {
      return;
    }
    showToast(`監査バンドル生成失敗: ${err.message}`, 'fail');
  } finally {
    if (state.auditGenerationAbortController === controller) {
      state.auditGenerationAbortController = null;
    }
    if (seq === state.auditGenerationSeq) {
      state.auditGenerationInFlight = false;
      if (state.auditGenerationTriggerEl) {
        setButtonBusy(state.auditGenerationTriggerEl, false);
        state.auditGenerationTriggerEl = null;
      }
      setAuditModalBusy(false);
      if (
        !isBlockingModalOpen() &&
        state.liveMonitorEnabled &&
        !document.hidden &&
        !crossViewCoordinator.isGridSuspended()
      ) {
        scheduleLiveMonitor({ immediate: true });
      }
    }
  }
}

function renderAll() {
  document.body.dataset.cockpitMode = state.mode;
  const isQa = state.mode === 'qa';
  const isFleet = state.mode === 'fleet';
  if (!isQa && state.view === 'compare') {
    state.view = 'grid';
    const gridBtn = document.querySelector('[data-view="grid"]');
    if (gridBtn) {
      syncToggleGroupButtons('[data-view]', gridBtn);
    }
  }
  syncMobileChromeUi();
  if (els.urlForm) {
    els.urlForm.hidden = !isQa;
  }
  if (els.qaBar) {
    els.qaBar.hidden = !isQa;
  }
  if (els.fleetBar) {
    els.fleetBar.hidden = !isFleet;
  }
  if (!isFleet && state.fleetUrlEditing) {
    closeFleetTargetUrlEditor({ commit: false, restoreFocus: false });
  }
  syncFleetTargetUrlUi();
  if (els.viewModeSwitcher) {
    els.viewModeSwitcher.hidden = !isQa;
  }
  const compareViewBtn = document.querySelector('[data-view="compare"]');
  if (compareViewBtn) {
    compareViewBtn.hidden = !isQa;
  }
  scheduleStickyTopOffsetSync();
  if (els.gridToolbar) {
    els.gridToolbar.hidden = state.view !== 'grid';
  }
  els.gridView.hidden = state.view !== 'grid';
  els.compareView.hidden = !isQa || state.view !== 'compare';
  renderSummary();
  if (state.view === 'grid') renderGrid();
  else renderCompare();
  renderInspector();
}

function renderLiveControls() {
  if (els.liveIntervalSelect) {
    els.liveIntervalSelect.value = String(state.liveMonitorIntervalMs);
  }
  if (!els.btnLiveMonitor) return;
  els.btnLiveMonitor.classList.toggle('is-on', state.liveMonitorEnabled);
  els.btnLiveMonitor.setAttribute('aria-pressed', String(state.liveMonitorEnabled));
  els.btnLiveMonitor.textContent = state.liveMonitorEnabled ? 'Live: ON' : 'Live: OFF';
}

function clearLiveMonitorTimer() {
  if (state.liveMonitorTimer !== null) {
    clearTimeout(state.liveMonitorTimer);
    state.liveMonitorTimer = null;
  }
}

function stopLiveMonitor() {
  clearLiveMonitorTimer();
  previewRequestPool.abortAll();
}

function isLiveModalOpen() {
  return Boolean(document.getElementById('liveTouchModal')?.open);
}

function isBlockingModalOpen() {
  return Boolean(
    els.liveTouchModal?.open ||
      els.auditModal?.open ||
      els.notifyModal?.open ||
      els.watchersModal?.open
  );
}

function formatWatcherTtlRemaining(expiresAtSec) {
  const rem = Math.max(0, Math.floor(Number(expiresAtSec || 0) - Date.now() / 1000));
  if (rem <= 0) return '期限切れ';
  const m = Math.floor(rem / 60);
  const s = rem % 60;
  return `${m}m ${s}s`;
}

function summarizeWatcherTrigger(trigger) {
  if (!trigger || typeof trigger !== 'object') return '—';
  const t = String(trigger.type || 'unknown');
  const details = [];
  if (Array.isArray(trigger.contains_any) && trigger.contains_any.length > 0) {
    details.push(`contains: ${trigger.contains_any.join('|')}`);
  }
  if (trigger.regex) details.push(`regex: ${trigger.regex}`);
  if (trigger.stagnant_sec != null) details.push(`stagnant >= ${trigger.stagnant_sec}s`);
  if (trigger.package) details.push(`pkg: ${trigger.package}`);
  return details.length > 0 ? `${t} (${details.join(', ')})` : t;
}

function formatEventClock(tsSec) {
  const num = Number(tsSec);
  if (!Number.isFinite(num) || num <= 0) return '--:--:--';
  return new Date(num * 1000).toLocaleTimeString('ja-JP', { hour12: false });
}

function syncWatchersSerialFilterOptions() {
  if (!els.watchersSerialFilter) return;
  const current = state.watchersFilterSerial || '';
  const options = ['<option value="">All devices</option>'];
  const seen = new Set();
  for (const dev of state.devices) {
    if (!dev?.serial || seen.has(dev.serial)) continue;
    seen.add(dev.serial);
    const label = dev.name ? `${dev.name} (${dev.serial})` : dev.serial;
    options.push(
      `<option value="${escapeHtml(dev.serial)}"${dev.serial === current ? ' selected' : ''}>${escapeHtml(label)}</option>`
    );
  }
  if (current && !seen.has(current)) {
    options.push(
      `<option value="${escapeHtml(current)}" selected>${escapeHtml(current)}</option>`
    );
  }
  els.watchersSerialFilter.innerHTML = options.join('');
  els.watchersSerialFilter.value = current;
  if (els.btnWatchersDisarmDevice) {
    els.btnWatchersDisarmDevice.disabled = !current;
  }
}

function renderWatchersModal() {
  if (!els.watchersModal) return;
  syncWatchersSerialFilterOptions();
  const isHistoryTab = state.watchersActiveTab === 'action_history';
  const activeTabEl = isHistoryTab ? els.tabActionHistory : els.tabWatcherEvents;
  const tablist = activeTabEl?.closest('[role="tablist"]');
  if (tablist) {
    syncTablistState(tablist, activeTabEl);
  }
  if (els.btnWatchersDisarmDevice) {
    els.btnWatchersDisarmDevice.hidden = isHistoryTab;
  }
  if (els.watchersTabPanelEvents) {
    els.watchersTabPanelEvents.hidden = isHistoryTab;
  }
  if (els.watchersTabPanelHistory) {
    els.watchersTabPanelHistory.hidden = !isHistoryTab;
  }
  if (isHistoryTab) {
    renderActionHistoryPanel();
  }
  const filterSerial = state.watchersFilterSerial || '';
  const allWatchers = Array.isArray(state.automations?.watchers)
    ? state.automations.watchers
    : [];
  const filteredWatchers = filterSerial
    ? allWatchers.filter((w) => Array.isArray(w?.serials) && w.serials.includes(filterSerial))
    : allWatchers;

  if (els.watchersSummaryBadge) {
    els.watchersSummaryBadge.textContent = `${allWatchers.length} active`;
  }

  if (els.watchersActiveList) {
    if (filteredWatchers.length === 0) {
      els.watchersActiveList.innerHTML =
        '<div class="notify-empty mono">アクティブなウォッチャーはありません。</div>';
    } else {
      els.watchersActiveList.innerHTML = filteredWatchers
        .map((w) => {
          const wid = String(w.watcher_id || '');
          const name = String(w.name || wid);
          const serials = Array.isArray(w.serials) ? w.serials.join(', ') : '';
          const triggerDesc = summarizeWatcherTrigger(w.trigger);
          const actionType = String(w.action?.type || 'emit_only');
          const ttlLabel = formatWatcherTtlRemaining(w.expires_at);
          const busy = Boolean(state.watchersDisarmInFlight[wid]);
          const oneShotBadge = w.one_shot
            ? '<span class="event-type-badge is-info mono">one_shot</span>'
            : '';
          return `
            <article class="watcher-card" data-watcher-id="${escapeHtml(wid)}">
              <div class="watcher-card__head">
                <div class="watcher-card__title-wrap">
                  <strong class="watcher-card__name">${escapeHtml(name)}</strong>
                  <span class="watcher-card__id mono">${escapeHtml(wid)}</span>
                  ${oneShotBadge}
                </div>
                <button
                  type="button"
                  class="btn btn-danger btn-sm watcher-disarm-btn"
                  data-disarm-watcher="${escapeHtml(wid)}"
                  ${busy ? 'disabled' : ''}
                >Disarm</button>
              </div>
              <div class="watcher-card__meta mono">
                <span>端末: ${escapeHtml(serials || '—')}</span>
                <span>残りTTL: ${escapeHtml(ttlLabel)}</span>
                <span>action: ${escapeHtml(actionType)}</span>
              </div>
              <div class="watcher-card__trigger mono">${escapeHtml(triggerDesc)}</div>
            </article>`;
        })
        .join('');
    }
  }

  if (els.watchersEventsMeta) {
    const meta = state.watchersEventsMeta;
    if (state.watchersEventsError) {
      els.watchersEventsMeta.textContent = `取得エラー: ${state.watchersEventsError}`;
    } else if (state.watchersEventsLoading) {
      els.watchersEventsMeta.textContent = '読み込み中...';
    } else if (meta) {
      const parts = [`${state.watchersEvents.length}件`, `seq:${Number(meta.latest_seq) || 0}`];
      if (meta.truncated) {
        parts.push('古いイベントはリング上限で切り詰め済み');
      }
      els.watchersEventsMeta.textContent = parts.join(' · ');
    } else {
      els.watchersEventsMeta.textContent = '';
    }
  }

  if (els.watchersEventsList) {
    if (state.watchersEventsError) {
      els.watchersEventsList.innerHTML = `<div class="notify-empty is-error">${escapeHtml(state.watchersEventsError)}</div>`;
    } else if (state.watchersEvents.length === 0) {
      els.watchersEventsList.innerHTML = state.watchersEventsLoading
        ? '<div class="notify-empty mono">イベントを読み込み中...</div>'
        : '<div class="notify-empty mono">イベント履歴はありません。</div>';
    } else {
      els.watchersEventsList.innerHTML = state.watchersEvents
        .map((ev) => {
          const seq = Number(ev?.seq) || 0;
          const evType = String(ev?.event_type || 'event');
          const badgeCls =
            evType === 'error'
              ? 'is-error'
              : evType === 'hitl_escalated'
                ? 'is-hitl'
                : evType === 'expired'
                  ? 'is-expired'
                  : evType === 'action_executed'
                    ? 'is-action'
                    : 'is-triggered';
          return `
            <div class="automation-event-row" data-event-seq="${seq}">
              <span class="automation-event-row__seq mono">#${seq}</span>
              <span class="automation-event-row__time mono">${escapeHtml(formatEventClock(ev?.timestamp))}</span>
              <span class="event-type-badge ${badgeCls} mono">${escapeHtml(evType)}</span>
              <span class="automation-event-row__source mono">${escapeHtml(String(ev?.serial || '—'))} / ${escapeHtml(String(ev?.source_id || '—'))}</span>
              <span class="automation-event-row__summary">${escapeHtml(String(ev?.summary || ''))}</span>
            </div>`;
        })
        .join('');
    }
  }
}

function abortWatchersEventsFetch() {
  const controller = state.watchersEventsAbortController;
  state.watchersEventsAbortController = null;
  if (controller && !controller.signal.aborted) {
    controller.abort();
  }
}

async function fetchAutomationEvents() {
  abortWatchersEventsFetch();
  const controller = new AbortController();
  state.watchersEventsAbortController = controller;
  const reqSeq = ++state.watchersEventsRequestSeq;
  const isActiveTab = () =>
    Boolean(els.watchersModal?.open) && state.watchersActiveTab === 'watchers';

  state.watchersEventsLoading = true;
  state.watchersEventsError = '';
  if (isActiveTab()) {
    setButtonBusy(els.btnWatchersRefresh, true);
    renderWatchersModal();
  }
  try {
    const qs = new URLSearchParams({ order: 'desc', limit: '50' });
    if (state.watchersFilterSerial) {
      qs.set('serial', state.watchersFilterSerial);
    }
    const data = await apiGet(`/api/automations/events?${qs.toString()}`, {
      signal: controller.signal,
    });
    if (reqSeq !== state.watchersEventsRequestSeq) return;
    state.watchersEvents = Array.isArray(data?.events) ? data.events : [];
    state.watchersEventsMeta = {
      latest_seq: Number(data?.latest_seq) || 0,
      truncated: Boolean(data?.truncated),
      has_more: Boolean(data?.has_more),
    };
  } catch (err) {
    if (crossViewCoordinator.isAbortError(err) || reqSeq !== state.watchersEventsRequestSeq) {
      return;
    }
    state.watchersEventsError = err?.message || 'イベント取得に失敗しました';
  } finally {
    if (state.watchersEventsAbortController === controller) {
      state.watchersEventsAbortController = null;
    }
    if (reqSeq === state.watchersEventsRequestSeq) {
      state.watchersEventsLoading = false;
      if (isActiveTab()) {
        setButtonBusy(els.btnWatchersRefresh, false);
        renderWatchersModal();
      }
    }
  }
}

async function disarmSingleWatcher(watcherId) {
  if (!watcherId || state.watchersDisarmInFlight[watcherId]) return;
  state.watchersDisarmInFlight[watcherId] = true;
  renderWatchersModal();
  try {
    const res = await apiDelete(
      `/api/automations/watchers/${encodeURIComponent(watcherId)}`
    );
    if (res?.snapshot) {
      applyAutomationSnapshot(res.snapshot);
    }
    showToast(`Watcher 解除: ${watcherId}`, 'pass');
    renderGrid();
    renderInspector();
    if (els.watchersModal?.open && state.watchersActiveTab === 'watchers') {
      await fetchAutomationEvents();
    }
  } catch (err) {
    showToast(`Watcher 解除失敗: ${err.message}`, 'fail');
  } finally {
    delete state.watchersDisarmInFlight[watcherId];
    if (els.watchersModal?.open) {
      renderWatchersModal();
    }
  }
}

async function disarmWatchersForSelectedSerial() {
  const serial = state.watchersFilterSerial || '';
  if (!serial) return;
  setButtonBusy(els.btnWatchersDisarmDevice, true);
  try {
    const res = await apiDelete(
      `/api/automations/watchers?serial=${encodeURIComponent(serial)}`
    );
    if (res?.snapshot) {
      applyAutomationSnapshot(res.snapshot);
    }
    const removedCount = Array.isArray(res?.removed) ? res.removed.length : 0;
    const detachedCount = Array.isArray(res?.detached) ? res.detached.length : 0;
    showToast(
      `${serial}: 解除 ${removedCount} / 切離し ${detachedCount}`,
      'pass'
    );
    renderGrid();
    renderInspector();
    if (els.watchersModal?.open && state.watchersActiveTab === 'watchers') {
      await fetchAutomationEvents();
    }
  } catch (err) {
    showToast(`一括解除失敗: ${err.message}`, 'fail');
  } finally {
    setButtonBusy(els.btnWatchersDisarmDevice, false);
    if (els.watchersModal?.open) {
      renderWatchersModal();
    }
  }
}

const ACTION_HISTORY_SEARCH_DEBOUNCE_MS = 200;
let actionHistoryRefreshTimer = null;
let actionHistorySearchTimer = null;

function clearActionHistoryRefreshTimer() {
  if (actionHistoryRefreshTimer !== null) {
    window.clearTimeout(actionHistoryRefreshTimer);
    actionHistoryRefreshTimer = null;
  }
}

function clearActionHistoryTimers() {
  clearActionHistoryRefreshTimer();
  if (actionHistorySearchTimer !== null) {
    window.clearTimeout(actionHistorySearchTimer);
    actionHistorySearchTimer = null;
  }
}

function abortActionHistoryFetch() {
  const controller = state.actionHistoryAbortController;
  state.actionHistoryAbortController = null;
  if (controller && !controller.signal.aborted) {
    controller.abort();
  }
}

function cancelWatchersModalFetches() {
  clearActionHistoryTimers();
  abortWatchersEventsFetch();
  abortActionHistoryFetch();
  state.watchersEventsRequestSeq += 1;
  state.actionHistoryRequestSeq += 1;
  state.watchersEventsLoading = false;
  state.actionHistoryLoading = false;
}

function resolveActionHistoryDeviceLabel(rawSerial) {
  const serial = String(rawSerial || '');
  const matchedDev = serial ? state.devices.find((d) => d.serial === serial) : null;
  return String(matchedDev?.name || serial || '—');
}

function hasClientActionHistoryFilters() {
  return (
    state.actionHistoryFilterStatus !== 'all' ||
    String(state.actionHistoryFilterQuery || '').trim().length > 0
  );
}

function hasActiveActionHistoryFilters() {
  const pendingInput = String(els.actionHistorySearchInput?.value || '').trim();
  return (
    hasClientActionHistoryFilters() ||
    Boolean(state.actionHistoryFilterCaller) ||
    pendingInput.length > 0
  );
}

function syncActionHistoryFilterControls() {
  if (els.actionHistoryFilterBar) {
    const chips = els.actionHistoryFilterBar.querySelectorAll('[data-action-history-status]');
    for (const chip of chips) {
      const value = chip.getAttribute('data-action-history-status') || 'all';
      const active = value === state.actionHistoryFilterStatus;
      chip.classList.toggle('is-active', active);
      chip.setAttribute('aria-pressed', String(active));
    }
  }
  if (
    els.actionHistoryCallerFilter &&
    els.actionHistoryCallerFilter.value !== state.actionHistoryFilterCaller
  ) {
    els.actionHistoryCallerFilter.value = state.actionHistoryFilterCaller;
  }
  if (
    els.actionHistorySearchInput &&
    actionHistorySearchTimer === null &&
    els.actionHistorySearchInput.value !== state.actionHistoryFilterQuery
  ) {
    els.actionHistorySearchInput.value = state.actionHistoryFilterQuery;
  }
  if (els.btnActionHistoryReset) {
    els.btnActionHistoryReset.disabled = !hasActiveActionHistoryFilters();
  }
}

function getFilteredActionHistoryItems() {
  const status = state.actionHistoryFilterStatus;
  const needle = String(state.actionHistoryFilterQuery || '').trim().toLowerCase();
  if (status === 'all' && !needle) {
    return state.actionHistoryItems;
  }
  return state.actionHistoryItems.filter((item) => {
    const ok = Boolean(item?.ok);
    if (status === 'ok' && !ok) return false;
    if (status === 'err' && ok) return false;
    if (!needle) return true;
    const rawSerial = String(item?.serial || '');
    const deviceLabel = resolveActionHistoryDeviceLabel(rawSerial);
    const haystack = [
      String(item?.action || ''),
      String(item?.summary || ''),
      String(item?.caller || 'cli'),
      rawSerial,
      deviceLabel,
    ];
    return haystack.some((field) => field.toLowerCase().includes(needle));
  });
}

function resetActionHistoryFilters() {
  if (actionHistorySearchTimer !== null) {
    window.clearTimeout(actionHistorySearchTimer);
    actionHistorySearchTimer = null;
  }
  const hadCaller = Boolean(state.actionHistoryFilterCaller);
  state.actionHistoryFilterStatus = 'all';
  state.actionHistoryFilterCaller = '';
  state.actionHistoryFilterQuery = '';
  if (els.actionHistorySearchInput) {
    els.actionHistorySearchInput.value = '';
  }
  if (els.actionHistoryCallerFilter) {
    els.actionHistoryCallerFilter.value = '';
  }
  syncActionHistoryFilterControls();
  if (hadCaller) {
    void fetchActionHistory();
  } else {
    renderActionHistoryPanel();
  }
}

function isInspectorActionHistoryVisible() {
  return Boolean(state.openAccordions['action-history']) && !state.drawerCollapsed;
}

function abortInspectorActionHistoryFetch() {
  const controller = state.inspectorActionHistoryAbortController;
  state.inspectorActionHistoryAbortController = null;
  if (controller && !controller.signal.aborted) {
    controller.abort();
  }
}

function formatShortActionTime(tsSec) {
  const num = Number(tsSec);
  if (!Number.isFinite(num) || num <= 0) return '--:--:--';
  const d = new Date(num * 1000);
  const pad = (v) => String(v).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function renderInspectorActionHistoryPanel() {
  const listEl = document.getElementById('inspectorActionHistoryList');
  const metaEl = document.getElementById('inspectorActionHistoryMeta');
  if (!listEl || !metaEl) return;

  const targetSerial = state.selectedSerial || '';
  const scopeLabel = targetSerial ? '選択端末' : '全端末';
  if (state.inspectorActionHistoryLoading) {
    metaEl.textContent = `${scopeLabel} · 読込中...`;
  } else if (state.inspectorActionHistoryError) {
    metaEl.textContent = `${scopeLabel} · 取得エラー`;
  } else {
    const count = state.inspectorActionHistoryItems.length;
    metaEl.textContent = `${scopeLabel} · 最新 ${count} / 5 件`;
  }

  listEl.replaceChildren();

  if (state.inspectorActionHistoryError) {
    const errDiv = document.createElement('div');
    errDiv.className = 'inspector-history-empty';
    errDiv.textContent = state.inspectorActionHistoryError;
    listEl.appendChild(errDiv);
    return;
  }

  if (!state.inspectorActionHistoryItems.length) {
    const emptyDiv = document.createElement('div');
    emptyDiv.className = 'inspector-history-empty';
    emptyDiv.textContent = state.inspectorActionHistoryLoading
      ? '操作履歴を読み込んでいます...'
      : targetSerial
        ? 'この端末の操作履歴はまだありません。'
        : '操作履歴はまだありません。';
    listEl.appendChild(emptyDiv);
    return;
  }

  for (const item of state.inspectorActionHistoryItems.slice(0, 5)) {
    const ok = Boolean(item?.ok);
    const row = document.createElement('div');
    row.className = `inspector-history-row${ok ? '' : ' is-error'}`;

    const top = document.createElement('div');
    top.className = 'inspector-history-row__top';

    const statusBadge = document.createElement('span');
    statusBadge.className = `badge-chip mono ${ok ? 'is-pass' : 'is-fail'}`;
    statusBadge.textContent = ok ? 'OK' : 'ERR';

    const callerBadge = document.createElement('span');
    callerBadge.className = 'badge-chip is-info mono';
    callerBadge.textContent = String(item?.caller || 'cli');

    const timeSpan = document.createElement('span');
    timeSpan.className = 'inspector-history-row__time mono';
    timeSpan.textContent = formatShortActionTime(item?.ts);

    const elapsedSpan = document.createElement('span');
    elapsedSpan.className = 'inspector-history-row__elapsed mono';
    elapsedSpan.textContent = `${Number(item?.elapsed_ms) || 0}ms`;

    top.appendChild(statusBadge);
    top.appendChild(callerBadge);
    top.appendChild(timeSpan);
    top.appendChild(elapsedSpan);

    const actionDiv = document.createElement('div');
    actionDiv.className = 'inspector-history-row__action mono';
    actionDiv.textContent = String(item?.action || 'unknown');

    row.appendChild(top);
    row.appendChild(actionDiv);

    const summaryText = String(item?.summary || '').trim();
    if (summaryText) {
      const summaryDiv = document.createElement('div');
      summaryDiv.className = 'inspector-history-row__summary';
      summaryDiv.textContent = summaryText;
      row.appendChild(summaryDiv);
    }

    listEl.appendChild(row);
  }
}

async function fetchInspectorActionHistory({ force = false } = {}) {
  if (!isInspectorActionHistoryVisible()) return;
  const targetSerial = state.selectedSerial || '';
  if (!force && state.inspectorActionHistoryLoadedSerial === targetSerial) return;

  abortInspectorActionHistoryFetch();
  const controller = new AbortController();
  state.inspectorActionHistoryAbortController = controller;
  const reqSeq = ++state.inspectorActionHistoryRequestSeq;

  state.inspectorActionHistoryLoading = true;
  state.inspectorActionHistoryError = '';
  renderInspectorActionHistoryPanel();

  try {
    const qs = new URLSearchParams({ order: 'desc', limit: '5' });
    if (targetSerial) {
      qs.set('serial', targetSerial);
    }
    const data = await apiGet(`/api/action-history?${qs.toString()}`, {
      signal: controller.signal,
    });
    if (reqSeq !== state.inspectorActionHistoryRequestSeq) return;
    state.inspectorActionHistoryItems = Array.isArray(data?.items)
      ? data.items.slice(0, 5)
      : [];
    state.inspectorActionHistoryMeta = {
      latest_seq: Number(data?.latest_seq) || 0,
      count: Number(data?.count) || 0,
    };
    state.inspectorActionHistoryLoadedSerial = targetSerial;
  } catch (err) {
    if (
      crossViewCoordinator.isAbortError(err) ||
      reqSeq !== state.inspectorActionHistoryRequestSeq
    ) {
      return;
    }
    state.inspectorActionHistoryError = err?.message || '操作履歴の取得に失敗しました';
  } finally {
    if (state.inspectorActionHistoryAbortController === controller) {
      state.inspectorActionHistoryAbortController = null;
    }
    if (reqSeq === state.inspectorActionHistoryRequestSeq) {
      state.inspectorActionHistoryLoading = false;
      renderInspectorActionHistoryPanel();
    }
  }
}

function isInspectorDogfoodVisible() {
  return Boolean(state.openAccordions.dogfooding) && !state.drawerCollapsed;
}

function abortDogfoodFetch() {
  const controller = state.dogfoodAbortController;
  state.dogfoodAbortController = null;
  if (controller && !controller.signal.aborted) {
    controller.abort();
  }
}

function formatDogfoodBytes(bytes) {
  const num = Number(bytes);
  if (!Number.isFinite(num) || num <= 0) return '0 B';
  if (num < 1024) return `${Math.round(num)} B`;
  if (num < 1024 * 1024) return `${(num / 1024).toFixed(1)} KB`;
  return `${(num / (1024 * 1024)).toFixed(2)} MB`;
}

async function copyDogfoodBundleJson(bundleId, buttonEl) {
  if (!bundleId) return;
  if (buttonEl instanceof HTMLButtonElement) {
    buttonEl.disabled = true;
  }
  try {
    const encodedId = encodeURIComponent(bundleId);
    const data = await apiGet(`/api/dogfood/bundles/${encodedId}/bundle-json`);
    await copyTextToClipboard(JSON.stringify(data, null, 2));
    showToast(`Dogfood JSON をコピーしました (${bundleId})`, 'pass');
  } catch (err) {
    showToast(`JSON 取得失敗: ${err?.message || 'error'}`, 'fail');
  } finally {
    if (buttonEl instanceof HTMLButtonElement) {
      buttonEl.disabled = false;
    }
  }
}

function renderInspectorDogfoodPanel() {
  const stateBadge = document.getElementById('inspectorDogfoodStateBadge');
  const metaEl = document.getElementById('inspectorDogfoodMeta');
  const activeWrap = document.getElementById('inspectorDogfoodActiveWrap');
  const listEl = document.getElementById('inspectorDogfoodList');
  if (!stateBadge || !metaEl || !activeWrap || !listEl) return;

  const statusObj = state.dogfoodStatus;
  const recState = String(statusObj?.state || 'idle');
  stateBadge.textContent = recState === 'recording' ? 'REC' : recState.toUpperCase();
  stateBadge.className = 'badge-chip mono';
  if (recState === 'recording') {
    stateBadge.classList.add('is-recording');
  } else if (recState === 'stale') {
    stateBadge.classList.add('is-warn');
  }

  if (state.dogfoodLoading) {
    metaEl.textContent = '読込中...';
  } else if (state.dogfoodError) {
    metaEl.textContent = '取得エラー';
  } else {
    const count = Array.isArray(statusObj?.recent_bundles) ? statusObj.recent_bundles.length : 0;
    metaEl.textContent = `直近 ${count} / 5 件`;
  }

  activeWrap.replaceChildren();
  const active = statusObj?.active;
  if (active && typeof active === 'object') {
    const box = document.createElement('div');
    box.className = `inspector-dogfood-active${recState === 'stale' ? ' is-stale' : ''}`;

    const title = document.createElement('div');
    title.className = 'inspector-dogfood-active__title mono';
    const labelPrefix = recState === 'recording' ? '録画中' : '残留状態';
    title.textContent = `${labelPrefix}: ${String(active.task || 'dogfood')}`;

    const devMeta = document.createElement('div');
    devMeta.className = 'inspector-dogfood-active__meta mono';
    devMeta.textContent = [
      `${active.device_name || ''} (${active.serial_masked || '...'})`.trim(),
      String(active.platform || ''),
      String(active.started_at || ''),
    ]
      .filter(Boolean)
      .join(' · ');

    box.appendChild(title);
    box.appendChild(devMeta);

    const progress = statusObj?.progress;
    if (progress && typeof progress === 'object') {
      const progMeta = document.createElement('div');
      progMeta.className = 'inspector-dogfood-active__meta mono';
      progMeta.textContent = `進捗: ${Number(progress.count) || 0}件 / ERR ${Number(progress.failed_count) || 0}`;
      box.appendChild(progMeta);

      const latestItems = Array.isArray(progress.latest_items) ? progress.latest_items : [];
      for (const item of latestItems.slice(0, 5)) {
        const line = document.createElement('div');
        line.className = 'inspector-history-row__summary mono';
        const statusMark = item?.ok ? 'OK' : 'ERR';
        line.textContent = `[${statusMark}] ${item?.action || 'action'} (${Number(item?.elapsed_ms) || 0}ms)`;
        box.appendChild(line);
      }
    }
    activeWrap.appendChild(box);
  }

  listEl.replaceChildren();
  if (state.dogfoodError) {
    const errDiv = document.createElement('div');
    errDiv.className = 'inspector-history-empty';
    errDiv.textContent = state.dogfoodError;
    listEl.appendChild(errDiv);
    return;
  }

  const bundles = Array.isArray(statusObj?.recent_bundles) ? statusObj.recent_bundles : [];
  if (!bundles.length) {
    const emptyDiv = document.createElement('div');
    emptyDiv.className = 'inspector-history-empty';
    emptyDiv.textContent = state.dogfoodLoading
      ? 'Dogfooding 情報を読み込んでいます...'
      : '保存済みの録画バンドルはまだありません。';
    listEl.appendChild(emptyDiv);
    return;
  }

  for (const bundle of bundles.slice(0, 5)) {
    const bundleId = String(bundle?.bundle_id || '');
    const row = document.createElement('div');
    row.className = 'inspector-dogfood-bundle';

    const head = document.createElement('div');
    head.className = 'inspector-dogfood-bundle__head';

    const taskEl = document.createElement('div');
    taskEl.className = 'inspector-dogfood-bundle__task mono';
    taskEl.textContent = String(bundle?.task || bundleId);

    const devBadge = document.createElement('span');
    devBadge.className = 'badge-chip mono';
    devBadge.textContent = `${bundle?.device_name || ''} ${bundle?.serial_masked || ''}`.trim() || 'device';

    head.appendChild(taskEl);
    head.appendChild(devBadge);
    row.appendChild(head);

    const durText =
      typeof bundle?.video_duration_sec === 'number'
        ? `${bundle.video_duration_sec.toFixed(1)}s`
        : '-';
    const sizeText = formatDogfoodBytes(bundle?.video_bytes);
    const actCount = Number(bundle?.action_history_count) || 0;
    const failCount = Number(bundle?.action_history_failed_count) || 0;

    const metaLine = document.createElement('div');
    metaLine.className = 'inspector-dogfood-bundle__meta mono';
    metaLine.textContent = [
      bundle?.started_at ? String(bundle.started_at).slice(0, 19).replace('T', ' ') : bundleId,
      `${durText} / ${sizeText}`,
      `${actCount}件${failCount > 0 ? ` (${failCount} ERR)` : ''}`,
    ].join(' · ');
    row.appendChild(metaLine);

    if (bundle?.recording_started_at_source) {
      const srcLine = document.createElement('div');
      srcLine.className = 'inspector-dogfood-bundle__source mono';
      srcLine.textContent = `sync: ${String(bundle.recording_started_at_source)}`;
      row.appendChild(srcLine);
    }

    const actions = document.createElement('div');
    actions.className = 'inspector-dogfood-bundle__actions';

    if (bundle?.has_mp4 && bundleId) {
      const dlLink = document.createElement('a');
      dlLink.className = 'btn btn-secondary btn-sm inspector-dogfood-dl';
      dlLink.href = `/api/dogfood/bundles/${encodeURIComponent(bundleId)}/files/recording.mp4`;
      dlLink.setAttribute('download', `${bundleId}_recording.mp4`);
      dlLink.textContent = 'MP4 DL';
      actions.appendChild(dlLink);
    }

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'btn btn-secondary btn-sm inspector-dogfood-copy';
    copyBtn.textContent = 'JSON コピー';
    copyBtn.addEventListener('click', () => {
      void copyDogfoodBundleJson(bundleId, copyBtn);
    });
    actions.appendChild(copyBtn);

    row.appendChild(actions);
    listEl.appendChild(row);
  }
}

async function fetchDogfoodStatus({ force = false } = {}) {
  if (!isInspectorDogfoodVisible()) return;
  if (!force && state.dogfoodLoadedOnce) return;

  abortDogfoodFetch();
  const controller = new AbortController();
  state.dogfoodAbortController = controller;
  const reqSeq = ++state.dogfoodRequestSeq;

  state.dogfoodLoading = true;
  state.dogfoodError = '';
  renderInspectorDogfoodPanel();

  try {
    const data = await apiGet('/api/dogfood/status?limit=5', {
      signal: controller.signal,
    });
    if (reqSeq !== state.dogfoodRequestSeq) return;
    state.dogfoodStatus = data && typeof data === 'object' ? data : { state: 'idle', recent_bundles: [] };
    state.dogfoodLoadedOnce = true;
  } catch (err) {
    if (crossViewCoordinator.isAbortError(err) || reqSeq !== state.dogfoodRequestSeq) {
      return;
    }
    state.dogfoodError = err?.message || 'Dogfooding 状態の取得に失敗しました';
  } finally {
    if (state.dogfoodAbortController === controller) {
      state.dogfoodAbortController = null;
    }
    if (reqSeq === state.dogfoodRequestSeq) {
      state.dogfoodLoading = false;
      renderInspectorDogfoodPanel();
      const headerBadgeWrap = document.querySelector(
        '[data-accordion-toggle="dogfooding"] .accordion-header__badges'
      );
      if (headerBadgeWrap) {
        const nextState = String(state.dogfoodStatus?.state || 'idle');
        headerBadgeWrap.replaceChildren();
        const chip = document.createElement('span');
        chip.className = 'badge-chip mono';
        if (nextState === 'recording') {
          chip.classList.add('is-recording');
          chip.textContent = 'REC';
        } else if (nextState === 'stale') {
          chip.classList.add('is-warn');
          chip.textContent = 'STALE';
        } else {
          chip.textContent = 'IDLE';
        }
        headerBadgeWrap.appendChild(chip);
      }
    }
  }
}

function scheduleActionHistoryRefresh() {
  const modalVisible = Boolean(els.watchersModal?.open) && state.watchersActiveTab === 'action_history';
  const inspectorVisible = isInspectorActionHistoryVisible();
  const dogfoodVisible = isInspectorDogfoodVisible();
  if (!modalVisible && !inspectorVisible && !dogfoodVisible) return;
  if (actionHistoryRefreshTimer !== null) return;
  actionHistoryRefreshTimer = window.setTimeout(() => {
    actionHistoryRefreshTimer = null;
    if (els.watchersModal?.open && state.watchersActiveTab === 'action_history') {
      void fetchActionHistory();
    }
    if (isInspectorActionHistoryVisible()) {
      void fetchInspectorActionHistory({ force: true });
    }
    if (isInspectorDogfoodVisible()) {
      void fetchDogfoodStatus({ force: true });
    }
  }, 250);
}

function formatActionHistoryCopyPayload(item) {
  const details =
    item?.details && typeof item.details === 'object' && !Array.isArray(item.details)
      ? item.details
      : {};
  return JSON.stringify(
    {
      seq: Number(item?.seq) || 0,
      ts: item?.ts ?? null,
      caller: String(item?.caller || 'cli'),
      ok: Boolean(item?.ok),
      serial: String(item?.serial || ''),
      action: String(item?.action || ''),
      elapsed_ms: Number(item?.elapsed_ms) || 0,
      summary: String(item?.summary || ''),
      details,
    },
    null,
    2
  );
}

function buildActionHistoryDetailsDrawer(item, seq, drawerId) {
  const drawer = document.createElement('div');
  drawer.className = 'action-history-row__details';
  drawer.id = drawerId;

  const ok = Boolean(item?.ok);
  const summaryText = String(item?.summary || '').trim();
  const details =
    item?.details && typeof item.details === 'object' && !Array.isArray(item.details)
      ? item.details
      : {};

  const header = document.createElement('div');
  header.className = 'action-history-details__header';

  const heading = document.createElement('span');
  heading.className = 'action-history-details__title mono';
  heading.textContent = `Action #${seq} details`;

  const copyBtn = document.createElement('button');
  copyBtn.type = 'button';
  copyBtn.className = 'btn btn-ghost btn-sm notify-touch-target action-history-details__copy';
  copyBtn.textContent = 'Copy';
  copyBtn.setAttribute('aria-label', `Copy action #${seq} diagnostic payload`);
  copyBtn.addEventListener('click', async () => {
    try {
      await copyTextToClipboard(formatActionHistoryCopyPayload(item));
      showToast(`Copied action #${seq}`, 'pass');
    } catch (err) {
      showToast(`Copy failed: ${err?.message || 'Clipboard unavailable'}`, 'fail');
    }
  });

  header.append(heading, copyBtn);
  drawer.appendChild(header);

  if (!ok) {
    const errorBox = document.createElement('div');
    errorBox.className = 'action-history-details__error';
    errorBox.setAttribute('role', 'alert');

    const errorLabel = document.createElement('div');
    errorLabel.className = 'action-history-details__error-label mono';
    errorLabel.textContent = 'Error';
    errorBox.appendChild(errorLabel);

    const rawErr = details.error;
    let errorDetailText = '';
    if (rawErr !== undefined && rawErr !== null && rawErr !== '') {
      errorDetailText =
        typeof rawErr === 'object' ? JSON.stringify(rawErr, null, 2) : String(rawErr);
    }
    if (errorDetailText) {
      const errorMsg = document.createElement('div');
      errorMsg.className = 'action-history-details__error-message mono';
      errorMsg.textContent = errorDetailText;
      errorBox.appendChild(errorMsg);
    }
    if (summaryText) {
      const errorSummary = document.createElement('div');
      errorSummary.className = 'action-history-details__error-summary';
      errorSummary.textContent = summaryText;
      errorBox.appendChild(errorSummary);
    }
    if (!errorDetailText && !summaryText) {
      const fallback = document.createElement('div');
      fallback.className = 'action-history-details__error-summary';
      fallback.textContent = 'Action failed';
      errorBox.appendChild(fallback);
    }

    drawer.appendChild(errorBox);
  } else if (summaryText) {
    const summaryFull = document.createElement('div');
    summaryFull.className = 'action-history-details__summary';
    summaryFull.textContent = summaryText;
    drawer.appendChild(summaryFull);
  }

  const detailEntries = Object.entries(details);
  if (detailEntries.length > 0) {
    const dl = document.createElement('dl');
    dl.className = 'action-history-details__list';

    for (const [key, value] of detailEntries) {
      const itemWrap = document.createElement('div');
      itemWrap.className = 'action-history-details__item';

      const dt = document.createElement('dt');
      dt.className = 'action-history-details__key mono';
      dt.textContent = String(key);

      const dd = document.createElement('dd');
      dd.className = 'action-history-details__value';
      if (value !== null && typeof value === 'object') {
        const pre = document.createElement('pre');
        pre.className = 'action-history-details__pre mono';
        pre.textContent = JSON.stringify(value, null, 2);
        dd.appendChild(pre);
      } else {
        dd.classList.add('mono');
        dd.textContent = value === null || value === undefined ? 'null' : String(value);
      }

      itemWrap.append(dt, dd);
      dl.appendChild(itemWrap);
    }

    drawer.appendChild(dl);
  } else {
    const emptyNote = document.createElement('div');
    emptyNote.className = 'action-history-details__empty mono';
    emptyNote.textContent = 'No additional details.';
    drawer.appendChild(emptyNote);
  }

  return drawer;
}

function renderActionHistoryPanel() {
  syncActionHistoryFilterControls();
  const filteredItems = getFilteredActionHistoryItems();
  const clientFiltered = hasClientActionHistoryFilters();
  const anyFiltered = hasActiveActionHistoryFilters();

  if (els.actionHistoryMeta) {
    if (state.actionHistoryError) {
      els.actionHistoryMeta.textContent = `取得エラー: ${state.actionHistoryError}`;
    } else if (state.actionHistoryLoading) {
      els.actionHistoryMeta.textContent = '読み込み中...';
    } else if (state.actionHistoryMeta) {
      const countLabel = clientFiltered
        ? `${filteredItems.length} / ${state.actionHistoryItems.length}件`
        : `${state.actionHistoryItems.length}件`;
      const parts = [
        countLabel,
        `seq:${Number(state.actionHistoryMeta.latest_seq) || 0}`,
      ];
      els.actionHistoryMeta.textContent = parts.join(' · ');
    } else {
      els.actionHistoryMeta.textContent = '';
    }
  }
  const listEl = els.actionHistoryList;
  if (!listEl) return;
  listEl.textContent = '';
  if (state.actionHistoryError) {
    const errDiv = document.createElement('div');
    errDiv.className = 'notify-empty is-error';
    errDiv.textContent = state.actionHistoryError;
    listEl.appendChild(errDiv);
    return;
  }
  if (state.actionHistoryLoading && state.actionHistoryItems.length === 0) {
    const loadingDiv = document.createElement('div');
    loadingDiv.className = 'notify-empty mono';
    loadingDiv.textContent = '操作履歴を読み込み中...';
    listEl.appendChild(loadingDiv);
    return;
  }
  if (filteredItems.length === 0) {
    if (anyFiltered) {
      const emptyWrap = document.createElement('div');
      emptyWrap.className = 'notify-empty action-history-empty-filter';

      const msg = document.createElement('div');
      msg.className = 'mono';
      msg.textContent = 'フィルタ条件に一致する操作履歴はありません。';

      const resetBtn = document.createElement('button');
      resetBtn.type = 'button';
      resetBtn.className = 'btn btn-secondary btn-sm notify-touch-target action-history-empty-reset';
      resetBtn.textContent = 'Reset filters';
      resetBtn.addEventListener('click', () => {
        resetActionHistoryFilters();
      });

      emptyWrap.append(msg, resetBtn);
      listEl.appendChild(emptyWrap);
      return;
    }
    const emptyDiv = document.createElement('div');
    emptyDiv.className = 'notify-empty mono';
    emptyDiv.textContent = '操作履歴はありません。';
    listEl.appendChild(emptyDiv);
    return;
  }
  for (const item of filteredItems) {
    const ok = Boolean(item?.ok);
    const seq = Number(item?.seq) || 0;
    const isExpanded = state.actionHistoryExpandedSeqs.has(seq);
    const drawerId = `action-history-details-${seq}`;

    const row = document.createElement('div');
    row.className = 'automation-event-row action-history-row';
    if (!ok) {
      row.classList.add('is-error');
    }
    if (isExpanded) {
      row.classList.add('is-expanded');
    }
    row.dataset.actionSeq = String(seq);

    const seqEl = document.createElement('span');
    seqEl.className = 'automation-event-row__seq mono';
    seqEl.textContent = `#${seq}`;

    const timeEl = document.createElement('span');
    timeEl.className = 'automation-event-row__time mono';
    timeEl.textContent = formatEventClock(item?.ts);

    const caller = String(item?.caller || 'cli');
    const callerEl = document.createElement('span');
    const callerCls =
      caller === 'mcp'
        ? 'is-mcp'
        : caller === 'api'
          ? 'is-api'
          : caller === 'automation'
            ? 'is-auto'
            : 'is-cli';
    callerEl.className = `event-type-badge action-caller-badge ${callerCls} mono`;
    callerEl.textContent = caller;

    const statusEl = document.createElement('span');
    statusEl.className = `event-type-badge ${ok ? 'is-action' : 'is-error'} mono`;
    statusEl.textContent = ok ? 'OK' : 'ERR';

    const metaEl = document.createElement('span');
    metaEl.className = 'automation-event-row__source mono';
    const rawSerial = String(item?.serial || '');
    const deviceLabel = resolveActionHistoryDeviceLabel(rawSerial);
    const elapsedMs = Number(item?.elapsed_ms) || 0;
    metaEl.textContent = `${deviceLabel} · ${String(item?.action || '—')} · ${elapsedMs}ms`;
    if (rawSerial) {
      metaEl.title = rawSerial;
    }

    const summaryEl = document.createElement('span');
    summaryEl.className = 'automation-event-row__summary';
    summaryEl.textContent = String(item?.summary || '');

    const toggleBtn = document.createElement('button');
    toggleBtn.type = 'button';
    toggleBtn.className = 'btn btn-ghost btn-sm notify-touch-target action-history-row__toggle';
    toggleBtn.setAttribute('aria-expanded', String(isExpanded));
    toggleBtn.setAttribute('aria-controls', drawerId);
    toggleBtn.setAttribute(
      'aria-label',
      `${isExpanded ? 'Hide' : 'Show'} details for action #${seq}`
    );
    toggleBtn.textContent = isExpanded ? 'Hide' : 'Details';

    toggleBtn.addEventListener('click', () => {
      const nextExpanded = !state.actionHistoryExpandedSeqs.has(seq);
      if (nextExpanded) {
        state.actionHistoryExpandedSeqs.add(seq);
      } else {
        state.actionHistoryExpandedSeqs.delete(seq);
      }
      row.classList.toggle('is-expanded', nextExpanded);
      toggleBtn.setAttribute('aria-expanded', String(nextExpanded));
      toggleBtn.setAttribute(
        'aria-label',
        `${nextExpanded ? 'Hide' : 'Show'} details for action #${seq}`
      );
      toggleBtn.textContent = nextExpanded ? 'Hide' : 'Details';

      const existingDrawer = row.querySelector('.action-history-row__details');
      if (nextExpanded && !existingDrawer) {
        row.appendChild(buildActionHistoryDetailsDrawer(item, seq, drawerId));
      } else if (!nextExpanded && existingDrawer) {
        existingDrawer.remove();
      }
    });

    row.append(seqEl, timeEl, callerEl, statusEl, metaEl, summaryEl, toggleBtn);
    if (isExpanded) {
      row.appendChild(buildActionHistoryDetailsDrawer(item, seq, drawerId));
    }
    listEl.appendChild(row);
  }
}

async function fetchActionHistory() {
  clearActionHistoryRefreshTimer();
  abortActionHistoryFetch();
  const controller = new AbortController();
  state.actionHistoryAbortController = controller;
  const reqSeq = ++state.actionHistoryRequestSeq;
  const isActiveTab = () =>
    Boolean(els.watchersModal?.open) && state.watchersActiveTab === 'action_history';

  state.actionHistoryLoading = true;
  state.actionHistoryError = '';
  if (isActiveTab()) {
    setButtonBusy(els.btnWatchersRefresh, true);
    renderActionHistoryPanel();
  }
  try {
    const qs = new URLSearchParams({ order: 'desc', limit: '50' });
    if (state.watchersFilterSerial) {
      qs.set('serial', state.watchersFilterSerial);
    }
    if (state.actionHistoryFilterCaller) {
      qs.set('caller', state.actionHistoryFilterCaller);
    }
    const data = await apiGet(`/api/action-history?${qs.toString()}`, {
      signal: controller.signal,
    });
    if (reqSeq !== state.actionHistoryRequestSeq) return;
    state.actionHistoryItems = Array.isArray(data?.items) ? data.items : [];
    const activeSeqs = new Set(state.actionHistoryItems.map((item) => Number(item?.seq) || 0));
    for (const seq of Array.from(state.actionHistoryExpandedSeqs)) {
      if (!activeSeqs.has(seq)) {
        state.actionHistoryExpandedSeqs.delete(seq);
      }
    }
    state.actionHistoryMeta = {
      latest_seq: Number(data?.latest_seq) || 0,
      count: Number(data?.count) || 0,
    };
  } catch (err) {
    if (crossViewCoordinator.isAbortError(err) || reqSeq !== state.actionHistoryRequestSeq) {
      return;
    }
    state.actionHistoryError = err?.message || '操作履歴の取得に失敗しました';
  } finally {
    if (state.actionHistoryAbortController === controller) {
      state.actionHistoryAbortController = null;
    }
    if (reqSeq === state.actionHistoryRequestSeq) {
      state.actionHistoryLoading = false;
      if (isActiveTab()) {
        setButtonBusy(els.btnWatchersRefresh, false);
        renderActionHistoryPanel();
      }
    }
  }
}

async function refreshActiveWatchersTab() {
  if (state.watchersActiveTab === 'action_history') {
    await fetchActionHistory();
    return;
  }
  await Promise.all([fetchAutomations({ force: true }), fetchAutomationEvents()]);
}

function setWatchersActiveTab(tab) {
  const nextTab = tab === 'action_history' ? 'action_history' : 'watchers';
  state.watchersActiveTab = nextTab;
  clearActionHistoryRefreshTimer();
  if (nextTab === 'action_history') {
    abortWatchersEventsFetch();
    state.watchersEventsRequestSeq += 1;
    state.watchersEventsLoading = false;
  } else {
    abortActionHistoryFetch();
    state.actionHistoryRequestSeq += 1;
    state.actionHistoryLoading = false;
  }
  setButtonBusy(els.btnWatchersRefresh, false);
  renderWatchersModal();
  if (!els.watchersModal?.open) return;
  void refreshActiveWatchersTab();
}

async function openWatchersModal({ serial = '', tab = null, returnFocusEl = null } = {}) {
  if (!els.watchersModal) return;
  state.watchersFilterSerial = typeof serial === 'string' ? serial.trim() : '';
  if (tab === 'action_history' || tab === 'watchers') {
    state.watchersActiveTab = tab;
  }
  if (!els.watchersModal.open) {
    state.watchersModalReturnFocus = captureFocusTarget(returnFocusEl ?? document.activeElement);
    els.watchersModal.showModal();
    registerOpenModal(els.watchersModal);
  }
  renderWatchersModal();
  await refreshActiveWatchersTab();
  if (els.watchersModal.open) {
    renderWatchersModal();
  }
}

function abortNotificationsFetch() {
  const controller = state.notifyAbortController;
  state.notifyAbortController = null;
  if (controller && !controller.signal.aborted) {
    controller.abort();
  }
}

function renderNotifyModalBody() {
  if (!els.notifyModalBody || !els.notifyMetaSummary) return;

  if (els.btnNotifyOtpOnly) {
    els.btnNotifyOtpOnly.classList.toggle('is-active', state.notifyOtpOnly);
    els.btnNotifyOtpOnly.setAttribute('aria-pressed', String(state.notifyOtpOnly));
  }

  if (state.notifyLoading) {
    els.notifyMetaSummary.textContent = 'Loading notifications...';
    els.notifyModalBody.innerHTML =
      '<div class="notify-empty mono">Loading device notifications...</div>';
    return;
  }

  if (state.notifyError) {
    els.notifyMetaSummary.textContent = 'Error';
    els.notifyModalBody.innerHTML = `<div class="notify-empty is-error">${escapeHtml(
      state.notifyError
    )}</div>`;
    return;
  }

  const data = state.notifyData;
  if (!data) {
    els.notifyMetaSummary.textContent = '';
    els.notifyModalBody.innerHTML = '<div class="notify-empty mono">No data loaded.</div>';
    return;
  }

  if (data.supported === false) {
    els.notifyMetaSummary.textContent = 'Unsupported OS';
    els.notifyModalBody.innerHTML = `<div class="notify-empty">${escapeHtml(
      data.reason || 'Notifications are not supported on this device.'
    )}</div>`;
    return;
  }

  const rawItems = Array.isArray(data.items) ? data.items : [];
  const total = Number.isFinite(Number(data.total)) ? Number(data.total) : rawItems.length;
  const queryNeedle = state.notifyQuery.trim().toLowerCase();
  const matchedItems = rawItems.filter((item) => {
    if (!item || typeof item !== 'object') return false;
    const pkg = String(item.pkg || '');
    const title = String(item.title || '');
    const text = String(item.text || '');
    const combined = `${pkg}\n${title}\n${text}`;
    if (queryNeedle && !combined.toLowerCase().includes(queryNeedle)) {
      return false;
    }
    const otps = Array.isArray(item.otp_codes) ? item.otp_codes : [];
    if (state.notifyOtpOnly && !otps.length) {
      return false;
    }
    return true;
  });
  const items = matchedItems.slice(0, 50);
  const seenOtps = new Set();
  const otpCandidates = [];
  for (const item of items) {
    const otps = Array.isArray(item.otp_codes) ? item.otp_codes : [];
    for (const code of otps) {
      if (!seenOtps.has(code)) {
        seenOtps.add(code);
        otpCandidates.push(code);
      }
    }
  }
  const matched = matchedItems.length;
  const otpCount = otpCandidates.length;
  els.notifyMetaSummary.textContent = `${matched}/${total} matched · ${otpCount} OTP`;

  if (!items.length) {
    els.notifyModalBody.innerHTML =
      '<div class="notify-empty mono">No matching notifications found.</div>';
    return;
  }

  els.notifyModalBody.innerHTML = items
    .map((item) => {
      const pkg = escapeHtml(item.pkg || 'unknown');
      const title = escapeHtml(item.title || '(No title)');
      const text = escapeHtml(item.text || '');
      const otps = Array.isArray(item.otp_codes) ? item.otp_codes : [];
      const otpBadges = otps
        .map(
          (code) =>
            `<button type="button" class="btn btn-sm notify-otp-badge mono" data-otp-code="${escapeHtml(
              code
            )}" title="Click to copy OTP"><span class="notify-otp-label">OTP</span> <span>${escapeHtml(
              code
            )}</span></button>`
        )
        .join('');
      return `
        <article class="notify-item">
          <div class="notify-item__head">
            <span class="port-pill mono" title="${pkg}">${pkg}</span>
            ${otpBadges ? `<div class="notify-item__otps">${otpBadges}</div>` : ''}
          </div>
          <div class="notify-item__title">${title}</div>
          ${text ? `<div class="notify-item__text">${text}</div>` : ''}
        </article>
      `;
    })
    .join('');
}

async function loadNotificationsForModal() {
  const serial = state.notifySerial;
  if (!serial) return;
  abortNotificationsFetch();
  const controller = new AbortController();
  state.notifyAbortController = controller;
  const reqId = ++state.notifyRequestSeq;
  state.notifyLoading = true;
  state.notifyError = null;
  setButtonBusy(els.btnNotifyRefresh, true);
  renderNotifyModalBody();

  const qs = new URLSearchParams({
    otp_only: 'false',
    limit: '100',
  });

  try {
    const data = await apiGet(
      `/api/devices/${encodeURIComponent(serial)}/notifications?${qs.toString()}`,
      { signal: controller.signal }
    );
    if (reqId !== state.notifyRequestSeq) return;
    state.notifyData = data;
  } catch (err) {
    if (crossViewCoordinator.isAbortError(err) || reqId !== state.notifyRequestSeq) return;
    state.notifyError = err.message || 'Failed to load notifications';
    state.notifyData = null;
  } finally {
    if (state.notifyAbortController === controller) {
      state.notifyAbortController = null;
    }
    if (reqId === state.notifyRequestSeq) {
      state.notifyLoading = false;
      setButtonBusy(els.btnNotifyRefresh, false);
      renderNotifyModalBody();
    }
  }
}

async function openNotifyModal(serialOverride = null, { returnFocusEl = null } = {}) {
  if (!els.notifyModal) return;
  const target = serialOverride || getSelectedDevice()?.serial || state.devices[0]?.serial;
  if (!target) {
    showToast('利用可能な端末がありません', 'warn');
    return;
  }

  const dev = state.devices.find((d) => d.serial === target);
  if (target !== state.notifySerial) {
    state.notifyQuery = '';
    state.notifyOtpOnly = false;
  }
  state.notifySerial = target;
  state.notifyData = null;
  state.notifyError = null;
  if (els.notifyDeviceBadge) {
    const badgeLabel = dev ? `${dev.name} (${target})` : target;
    els.notifyDeviceBadge.textContent = badgeLabel;
    els.notifyDeviceBadge.title = badgeLabel;
  }
  if (els.notifyQueryInput) {
    els.notifyQueryInput.value = state.notifyQuery;
  }
  if (els.btnNotifyOtpOnly) {
    els.btnNotifyOtpOnly.classList.toggle('is-active', state.notifyOtpOnly);
    els.btnNotifyOtpOnly.setAttribute('aria-pressed', String(state.notifyOtpOnly));
  }
  if (!els.notifyModal.open) {
    stopLiveMonitor();
    state.notifyModalReturnFocus = captureFocusTarget(returnFocusEl ?? document.activeElement);
    els.notifyModal.showModal();
    registerOpenModal(els.notifyModal);
    if (!els.notifyModal.contains(document.activeElement)) {
      els.btnCloseNotifyModal?.focus();
    }
  }
  await loadNotificationsForModal();
}

function scheduleLiveMonitor({ immediate = false } = {}) {
  clearLiveMonitorTimer();
  if (
    !state.liveMonitorEnabled ||
    document.hidden ||
    state.liveMonitorSweepInFlight ||
    state.auditGenerationInFlight ||
    isBlockingModalOpen() ||
    crossViewCoordinator.isGridSuspended()
  ) {
    return;
  }
  const delay = immediate ? 0 : state.liveMonitorIntervalMs;
  state.liveMonitorTimer = setTimeout(runLiveMonitorTick, delay);
}

async function runLiveMonitorTick() {
  state.liveMonitorTimer = null;
  if (
    !state.liveMonitorEnabled ||
    document.hidden ||
    state.liveMonitorSweepInFlight ||
    state.auditGenerationInFlight ||
    isBlockingModalOpen() ||
    crossViewCoordinator.isGridSuspended()
  ) {
    return;
  }
  if (!state.devices.length) {
    scheduleLiveMonitor();
    return;
  }

  state.liveMonitorSweepInFlight = true;
  try {
    const visibleSerials = getVisiblePreviewSerials();
    if (visibleSerials.length > 0) {
      await previewRequestPool.enqueueMany(visibleSerials, { scheduled: true });
    }
    if (shouldPollAutomationsInLiveMonitor()) {
      void fetchAutomations();
    }
  } finally {
    state.liveMonitorSweepInFlight = false;
    if (
      state.liveMonitorEnabled &&
      !document.hidden &&
      !state.auditGenerationInFlight &&
      !isBlockingModalOpen() &&
      !crossViewCoordinator.isGridSuspended()
    ) {
      scheduleLiveMonitor();
    }
  }
}

const REFRESH_DEBOUNCE_MS = 120;

const refreshScheduler = {
  timer: null,
  inFlight: false,
  pending: false,
  pendingImmediate: false,
  refreshAllShots: false,
  shotSerials: new Set(),
  forceInspectSelected: false,
  queuedWaiters: [],
  localQaSyncInFlight: 0,
  lastLocalInspectHydrateAt: {},
  lastLocalQaSyncAt: 0,
  lastLocalQaVisualAt: 0,
};

let refreshAllInFlightPromise = null;
let refreshAllFollowupOptions = null;

async function loadHealth() {
  const health = await apiGet('/api/health').catch(() => null);
  if (health && typeof health.scrcpy_embed_base_url === 'string') {
    state.scrcpyEmbedBaseUrl = health.scrcpy_embed_base_url;
  }
  return health;
}

function pruneDisconnectedDeviceState(devices) {
  const activeList = Array.isArray(devices) ? devices : [];
  const activeSerials = new Set(activeList.map((d) => d?.serial).filter(Boolean));

  for (const serial of Object.keys(state.previewObjectUrls)) {
    if (!activeSerials.has(serial)) {
      const url = state.previewObjectUrls[serial];
      delete state.previewObjectUrls[serial];
      delete state.previewMimeTypes[serial];
      if (url) {
        revokePreviewUrlSafely(url);
      }
    }
  }

  if (state.overviewTapAimSerial && !activeSerials.has(state.overviewTapAimSerial)) {
    state.overviewTapAimSerial = null;
  }

  const perSerialMaps = [
    state.previewMimeTypes,
    state.previewDiffFrames,
    state.previewDiffMetrics,
    state.previewEtags,
    state.previewSeq,
    state.previewFailures,
    state.previewBackoffUntil,
    state.inspections,
    state.inspectHydratedUrl,
    state.inspectSeq,
    state.scrollPercents,
    state.renderCache.gridCardSigs,
    state.renderCache.gridCardBboxSigs,
    refreshScheduler.lastLocalInspectHydrateAt,
  ];
  for (const map of perSerialMaps) {
    for (const serial of Object.keys(map)) {
      if (!activeSerials.has(serial)) {
        delete map[serial];
      }
    }
  }

  for (const serial of Array.from(visibleGridSerials)) {
    if (!activeSerials.has(serial)) {
      visibleGridSerials.delete(serial);
    }
  }

  if (state.selectedSerial && !activeSerials.has(state.selectedSerial)) {
    state.selectedSerial = activeList[0]?.serial || null;
  } else if (!state.selectedSerial && activeList.length) {
    state.selectedSerial = activeList[0].serial;
  }

  state.compareSerials = state.compareSerials.filter(
    (serial) => Boolean(serial) && activeSerials.has(serial)
  );
}

async function runRefreshAllOnce({
  refreshShots = false,
  shotSerials = null,
  forceInspectSelected = false,
} = {}) {
  if (crossViewCoordinator.isGridSuspended()) {
    return;
  }
  const signal = crossViewCoordinator.getGridSignal();
  if (signal?.aborted) {
    return;
  }

  const eagerShotSerials = refreshShots
    ? getVisiblePreviewSerials()
    : Array.isArray(shotSerials) && shotSerials.length > 0
      ? [...new Set(shotSerials.filter(Boolean))]
      : [];
  const startedShotSerials = new Set(eagerShotSerials);
  const shotPromises = eagerShotSerials.map((serial) =>
    previewRequestPool.enqueue(serial, { scheduled: true })
  );

  const prevFleetStatus = state.fleetStatus;
  state.fleetStatus = 'loading';
  if (state.devices.length === 0 && prevFleetStatus !== 'loading') {
    renderAll();
  }

  try {
    const [devices, jobs] = await Promise.all([
      apiGet('/api/devices', { signal }),
      apiGet('/api/jobs', { signal }),
    ]);
    if (signal?.aborted || crossViewCoordinator.isGridSuspended()) {
      return;
    }
    state.fleetStatus = 'ready';
    state.fleetError = null;
    state.devices = devices;
    state.jobs = jobs;
    pruneDisconnectedDeviceState(devices);
    renderAll();
    if (isLiveModalOpen()) {
      const activeDev = getLiveTouchDevice();
      if (activeDev) {
        syncLiveTouchToolbarCapabilities(activeDev);
        syncLiveTouchOrientationFromDevice(activeDev);
      }
    }
    if (state.selectedSerial) {
      ensureInspection(state.selectedSerial, { force: forceInspectSelected });
    }
    if (refreshShots && !signal?.aborted && !crossViewCoordinator.isGridSuspended()) {
      const remainingSerials = getVisiblePreviewSerials().filter(
        (serial) => !startedShotSerials.has(serial)
      );
      for (const serial of remainingSerials) {
        shotPromises.push(previewRequestPool.enqueue(serial, { scheduled: true }));
      }
    }
    if (shotPromises.length > 0) {
      await Promise.allSettled(shotPromises);
    }
  } catch (err) {
    if (crossViewCoordinator.isAbortError(err) || signal?.aborted) {
      if (state.fleetStatus === 'loading') {
        state.fleetStatus = prevFleetStatus === 'error' ? 'error' : 'idle';
      }
      return;
    }
    state.fleetStatus = 'error';
    state.fleetError = formatFleetErrorMessage(err);
    renderAll();
    throw err;
  }
}

async function refreshAll(options = {}) {
  if (refreshAllInFlightPromise) {
    const next = refreshAllFollowupOptions || {
      refreshShots: false,
      shotSerials: [],
      forceInspectSelected: false,
    };
    if (options.refreshShots) next.refreshShots = true;
    if (Array.isArray(options.shotSerials)) {
      for (const s of options.shotSerials) {
        if (s && !next.shotSerials.includes(s)) next.shotSerials.push(s);
      }
    }
    if (options.forceInspectSelected) next.forceInspectSelected = true;
    refreshAllFollowupOptions = next;
    await refreshAllInFlightPromise;
    if (refreshAllFollowupOptions) {
      const followup = refreshAllFollowupOptions;
      refreshAllFollowupOptions = null;
      return refreshAll(followup);
    }
    return;
  }

  refreshAllInFlightPromise = runRefreshAllOnce(options);
  try {
    await refreshAllInFlightPromise;
  } finally {
    refreshAllInFlightPromise = null;
  }
}

async function flushScheduledRefresh() {
  if (refreshScheduler.inFlight || !refreshScheduler.pending) {
    return;
  }
  const refreshShots = refreshScheduler.refreshAllShots;
  const shotSerials = refreshShots ? [] : [...refreshScheduler.shotSerials];
  const forceInspectSelected = refreshScheduler.forceInspectSelected;
  const waiters = refreshScheduler.queuedWaiters;

  refreshScheduler.pending = false;
  refreshScheduler.pendingImmediate = false;
  refreshScheduler.refreshAllShots = false;
  refreshScheduler.shotSerials.clear();
  refreshScheduler.forceInspectSelected = false;
  refreshScheduler.queuedWaiters = [];
  refreshScheduler.inFlight = true;

  try {
    await refreshAll({ refreshShots, shotSerials, forceInspectSelected });
    for (const waiter of waiters) {
      waiter.resolve();
    }
  } catch (err) {
    for (const waiter of waiters) {
      waiter.reject(err);
    }
  } finally {
    refreshScheduler.inFlight = false;
    if (
      refreshScheduler.pending &&
      refreshScheduler.timer === null &&
      !crossViewCoordinator.isGridSuspended()
    ) {
      if (refreshScheduler.pendingImmediate) {
        refreshScheduler.pendingImmediate = false;
        flushScheduledRefresh();
      } else {
        refreshScheduler.timer = setTimeout(() => {
          refreshScheduler.timer = null;
          flushScheduledRefresh();
        }, REFRESH_DEBOUNCE_MS);
      }
    }
  }
}

function scheduleRefresh({
  refreshShots = false,
  shotSerials = null,
  forceInspectSelected = false,
  immediate = false,
} = {}) {
  if (refreshShots) {
    refreshScheduler.refreshAllShots = true;
  }
  if (Array.isArray(shotSerials)) {
    for (const serial of shotSerials) {
      if (typeof serial === 'string' && serial) {
        refreshScheduler.shotSerials.add(serial);
      }
    }
  }
  if (forceInspectSelected) {
    refreshScheduler.forceInspectSelected = true;
  }
  refreshScheduler.pending = true;
  if (immediate) {
    refreshScheduler.pendingImmediate = true;
  }

  const promise = new Promise((resolve, reject) => {
    refreshScheduler.queuedWaiters.push({ resolve, reject });
  });

  if (!refreshScheduler.inFlight) {
    if (refreshScheduler.timer !== null) {
      clearTimeout(refreshScheduler.timer);
      refreshScheduler.timer = null;
    }
    if (immediate) {
      flushScheduledRefresh();
    } else {
      refreshScheduler.timer = setTimeout(() => {
        refreshScheduler.timer = null;
        flushScheduledRefresh();
      }, REFRESH_DEBOUNCE_MS);
    }
  }

  return promise;
}

async function syncAllDevices(url) {
  const targetUrl = normalizeUrlEntry(url);
  if (!targetUrl) {
    showToast('対象URLを入力してください', 'warn');
    return;
  }
  const clearCache = Boolean(els.qaClearCache?.checked);
  const reloadBtn = document.getElementById('btnReloadAll');
  setButtonBusy(reloadBtn, true);
  try {
    refreshScheduler.localQaSyncInFlight += 1;
    try {
      const results = await apiPost(
        '/api/qa/sync',
        { url: targetUrl, clear_cache: clearCache },
        { timeoutMs: QA_API_POST_TIMEOUT_MS }
      );
      const now = Date.now();
      for (const res of results) {
        state.inspectSeq[res.serial] = (state.inspectSeq[res.serial] || 0) + 1;
        state.inspections[res.serial] = res;
        if (typeof res.scroll_percent === 'number') {
          state.scrollPercents[res.serial] = res.scroll_percent;
        }
        state.inspectHydratedUrl[res.serial] = res.url || targetUrl;
        refreshScheduler.lastLocalInspectHydrateAt[res.serial] = now;
      }
      refreshScheduler.forceInspectSelected = false;
      refreshScheduler.lastLocalQaSyncAt = now;
      recordUrlHistory(targetUrl);
      clearPreviewEtags(results.map((res) => res.serial));
      await scheduleRefresh({ refreshShots: true, immediate: true });
      const failedEntries = (Array.isArray(results) ? results : []).filter(
        (res) => res && (res.navigated === false || Boolean(res.navigation_error) || Boolean(res.error))
      );
      if (failedEntries.length > 0) {
        const nameOf = (serial) => {
          const matched = state.devices.find((d) => d.serial === serial);
          return matched?.name || serial;
        };
        const summary = failedEntries
          .map((res) => `${nameOf(res.serial)}: ${res.navigation_error || res.error || '遷移失敗'}`)
          .join(' / ');
        showToast(
          `一部端末で ${targetUrl} を開けませんでした (${failedEntries.length}/${results.length}台): ${summary}`,
          'warn'
        );
      } else {
        showToast(`${results.length}台で ${targetUrl} を同期検証しました`, 'pass');
      }
    } finally {
      setButtonBusy(reloadBtn, false);
      refreshScheduler.localQaSyncInFlight = Math.max(0, refreshScheduler.localQaSyncInFlight - 1);
    }
  } catch (err) {
    showToast(`同期失敗: ${err.message}`, 'fail');
  }
}

async function clearVisualQaOverlays(serial = null, { localOnly = false, silent = false } = {}) {
  const clearBtn = localOnly ? null : document.getElementById('btnClearVisualQa');
  if (clearBtn) {
    setButtonBusy(clearBtn, true);
  }
  try {
    if (!localOnly) {
      await apiPost('/api/qa/visual/clear', serial ? { serial } : {});
    }
    for (const dev of state.devices) {
      if (!serial || dev.serial === serial) {
        dev.qa_issues = [];
      }
    }
    if (serial) {
      if (state.inspections[serial]) {
        state.inspections[serial].qa_issues = [];
      }
    } else {
      for (const key of Object.keys(state.inspections)) {
        if (state.inspections[key]) {
          state.inspections[key].qa_issues = [];
        }
      }
    }
    state.highlightedIssueId = null;
    if (!localOnly) {
      renderAll();
    }
    if (!silent) {
      showToast('QA オーバーレイをクリアしました', 'info');
    }
  } catch (err) {
    if (!silent) {
      showToast(`QA クリア失敗: ${err.message}`, 'fail');
    }
  } finally {
    if (clearBtn) {
      setButtonBusy(clearBtn, false);
    }
  }
}

async function runVisualQaScan({ serials = null, successMessage, errorPrefix }) {
  const qaBtn = document.getElementById(serials ? 'btnCompareVisualQa' : 'btnVisualQa');
  setButtonBusy(qaBtn, true);
  try {
    refreshScheduler.localQaSyncInFlight += 1;
    try {
      const url = els.targetUrlInput.value.trim();
      const payload = serials ? { url, serials } : { url };
      const visualMap = await apiPost('/api/qa/visual', payload, {
        timeoutMs: QA_API_POST_TIMEOUT_MS,
      });
      recordUrlHistory(url);
      if (visualMap && typeof visualMap === 'object') {
        for (const dev of state.devices) {
          if (Object.prototype.hasOwnProperty.call(visualMap, dev.serial)) {
            dev.qa_issues = Array.isArray(visualMap[dev.serial]) ? visualMap[dev.serial] : [];
            dev.current_url = url || dev.current_url;
            if (state.inspections[dev.serial]) {
              if (state.inspectHydratedUrl[dev.serial] === url) {
                state.inspections[dev.serial].qa_issues = dev.qa_issues;
              } else {
                delete state.inspections[dev.serial];
                delete state.inspectHydratedUrl[dev.serial];
              }
            }
          }
        }
        const selectedDev = getSelectedDevice();
        if (
          state.highlightedIssueId &&
          selectedDev &&
          !(selectedDev.qa_issues || []).some((issue) => issue.id === state.highlightedIssueId)
        ) {
          state.highlightedIssueId = null;
        }
        renderAll();
      }
      refreshScheduler.lastLocalQaVisualAt = Date.now();
      clearPreviewEtags(serials);
      await scheduleRefresh(
        serials ? { shotSerials: serials, immediate: true } : { refreshShots: true, immediate: true }
      );
      showToast(successMessage, 'warn');
    } finally {
      setButtonBusy(qaBtn, false);
      refreshScheduler.localQaSyncInFlight = Math.max(0, refreshScheduler.localQaSyncInFlight - 1);
    }
  } catch (err) {
    showToast(`${errorPrefix}: ${err.message}`, 'fail');
  }
}

function resolveDeviceFromFocusPayload(payload) {
  if (!payload || typeof payload !== 'object') return null;
  if (typeof payload.serial === 'string' && payload.serial.trim()) {
    const targetSerial = payload.serial.trim();
    return state.devices.find((d) => d.serial === targetSerial) || null;
  }
  if (typeof payload.slot === 'boolean') return null;
  let slot = NaN;
  if (typeof payload.slot === 'number') {
    slot = payload.slot;
  } else if (typeof payload.slot === 'string' && /^[1-9]$/.test(payload.slot.trim())) {
    slot = Number(payload.slot.trim());
  }
  if (Number.isInteger(slot) && slot >= 1 && slot <= 9) {
    return state.devices[slot - 1] || null;
  }
  return null;
}

function handleCockpitFocusEvent(payload) {
  if (!payload || typeof payload !== 'object') return;
  if (typeof payload.mode === 'string' && VALID_COCKPIT_MODES.has(payload.mode)) {
    setCockpitMode(payload.mode);
  }
  if (typeof payload.layout === 'string' && VALID_GRID_LAYOUTS.has(payload.layout)) {
    setGridLayout(payload.layout);
  }

  const action = payload.action === undefined || payload.action === null ? 'live_touch' : payload.action;
  if (typeof action !== 'string' || !VALID_COCKPIT_FOCUS_ACTIONS.has(action)) {
    return;
  }
  if (action === 'close_live_touch') {
    if (els.liveTouchModal?.open) {
      closeLiveTouchModal();
    }
    return;
  }
  if (action === 'mode' || action === 'layout') {
    return;
  }

  const dev = resolveDeviceFromFocusPayload(payload);
  if (!dev) {
    showToast('指定された端末が見つかりません', 'warn');
    return;
  }

  if (action === 'select') {
    selectGridDevice(dev.serial);
    return;
  }

  if (action === 'live_touch') {
    if (state.selectedSerial !== dev.serial) {
      state.selectedSerial = dev.serial;
      state.highlightedIssueId = null;
      renderAll();
    }
    if (els.liveTouchModal?.open) {
      switchLiveTouchDevice(dev);
    } else {
      openLiveTouchModal(dev);
    }
  }
}

let initialFocusHandled = false;

function applyInitialUrlFocusOnce() {
  if (initialFocusHandled) return;
  initialFocusHandled = true;
  let params;
  try {
    params = new URLSearchParams(window.location.search);
  } catch {
    return;
  }
  const focusSerial = (params.get('focus') || '').trim();
  const rawSlot = params.get('slot');
  const trimmedSlot = rawSlot !== null ? rawSlot.trim() : '';
  const hasValidSlot = /^[1-9]$/.test(trimmedSlot);
  const slotNum = hasValidSlot ? Number(trimmedSlot) : NaN;
  if (!focusSerial && !hasValidSlot) {
    return;
  }

  let dev = null;
  if (focusSerial) {
    dev = state.devices.find((d) => d.serial === focusSerial) || null;
  } else if (hasValidSlot) {
    dev = state.devices[slotNum - 1] || null;
  }

  if (!dev) {
    showToast('指定された端末が見つかりません', 'warn');
    return;
  }

  if (state.selectedSerial !== dev.serial) {
    state.selectedSerial = dev.serial;
    state.highlightedIssueId = null;
    renderAll();
  }
  const liveTouchParam = (params.get('live_touch') || '').trim().toLowerCase();
  const wantsLiveTouch = liveTouchParam !== '0' && liveTouchParam !== 'false';
  if (wantsLiveTouch) {
    openLiveTouchModal(dev);
  }
}

function setupWebSocket() {
  const BASE_RECONNECT_DELAY_MS = 500;
  const MAX_RECONNECT_DELAY_MS = 15000;
  const WS_POLICY_VIOLATION_CODE = 1008;

  let activeWs = null;
  let reconnectTimer = null;
  let reconnectAttempts = 0;
  let hasOpenedOnce = false;
  let isUnloading = false;

  const clearReconnectTimer = () => {
    if (reconnectTimer !== null) {
      window.clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  };

  const getReconnectDelayMs = (attempt) =>
    Math.min(MAX_RECONNECT_DELAY_MS, BASE_RECONNECT_DELAY_MS * 2 ** Math.min(attempt, 10));

  const scheduleReconnect = () => {
    if (isUnloading || reconnectTimer !== null) return;
    const delayMs = getReconnectDelayMs(reconnectAttempts);
    reconnectAttempts += 1;
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, delayMs);
  };

  const handleUnload = () => {
    isUnloading = true;
    state.wsConnected = false;
    clearReconnectTimer();
    const ws = activeWs;
    activeWs = null;
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
      try {
        ws.close();
      } catch {
        // Ignore close errors during page unload
      }
    }
  };

  window.addEventListener('pagehide', handleUnload);
  window.addEventListener('beforeunload', handleUnload);

  let automationWsRefreshTimer = null;
  const scheduleAutomationWsRefresh = () => {
    if (automationWsRefreshTimer !== null) return;
    automationWsRefreshTimer = window.setTimeout(() => {
      automationWsRefreshTimer = null;
      void fetchAutomations({ force: true });
      if (els.watchersModal?.open && state.watchersActiveTab === 'watchers') {
        void fetchAutomationEvents();
      }
    }, 350);
  };

  const connect = () => {
    if (isUnloading) return;
    clearReconnectTimer();
    if (
      activeWs &&
      (activeWs.readyState === WebSocket.OPEN || activeWs.readyState === WebSocket.CONNECTING)
    ) {
      return;
    }

    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${proto}//${location.host}/ws/events?token=${encodeURIComponent(apiToken)}`);
    activeWs = ws;

    ws.addEventListener('open', () => {
      if (ws !== activeWs) return;
      state.wsConnected = true;
      const isReconnect = hasOpenedOnce;
      hasOpenedOnce = true;
      reconnectAttempts = 0;
      clearReconnectTimer();
      if (isReconnect) {
        crossViewCoordinator.requestRefresh();
        void fetchAutomations({ force: true });
      }
    });

    ws.addEventListener('error', () => {
      if (ws !== activeWs) return;
      if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
        try {
          ws.close();
        } catch {
          // Ignore close errors after WebSocket error
        }
      }
    });

    ws.addEventListener('close', (evt) => {
      if (ws !== activeWs) return;
      activeWs = null;
      state.wsConnected = false;
      if (isUnloading || evt.code === WS_POLICY_VIOLATION_CODE) {
        clearReconnectTimer();
        return;
      }
      scheduleReconnect();
    });

    ws.addEventListener('message', (evt) => {
      if (ws !== activeWs) return;
      try {
        const msg = JSON.parse(evt.data);
        if (!msg.type || msg.type === 'heartbeat') return;
        if (msg.type === 'cockpit_focus') {
          handleCockpitFocusEvent(msg.payload);
          return;
        }
        if (msg.type === 'lock_changed') {
          const lock = msg.payload;
          const dev = state.devices.find((d) => d.serial === lock?.serial);
          if (dev) {
            dev.lock_state = lock;
            if (state.mode === 'fleet') {
              crossViewCoordinator.requestRenderOrDefer();
            }
          }
          return;
        }
        if (msg.type === 'job_updated') {
          const status = msg.payload?.status;
          const serial = msg.payload?.serial;
          if ((status === 'completed' || status === 'hitl_required') && serial) {
            crossViewCoordinator.requestRefresh({ shotSerials: [serial] });
          } else {
            crossViewCoordinator.requestRefresh();
          }
          return;
        }
        if (msg.type === 'qa_sync_completed') {
          if (
            refreshScheduler.localQaSyncInFlight > 0 ||
            Date.now() - refreshScheduler.lastLocalQaSyncAt < 500
          ) {
            return;
          }
          const syncedSerials = msg.payload?.serials;
          const selectedAffected =
            Boolean(state.selectedSerial) &&
            (!Array.isArray(syncedSerials) || syncedSerials.includes(state.selectedSerial));
          const recentlyHydratedLocally =
            refreshScheduler.localQaSyncInFlight > 0 ||
            (state.selectedSerial &&
              Date.now() - (refreshScheduler.lastLocalInspectHydrateAt[state.selectedSerial] || 0) <
                500);
          const options = {
            forceInspectSelected: Boolean(selectedAffected && !recentlyHydratedLocally),
          };
          if (Array.isArray(syncedSerials) && syncedSerials.length > 0) {
            options.shotSerials = syncedSerials;
          } else {
            options.refreshShots = true;
          }
          crossViewCoordinator.requestRefresh(options);
          return;
        }
        if (msg.type === 'visual_qa_completed') {
          if (
            refreshScheduler.localQaSyncInFlight > 0 ||
            Date.now() - refreshScheduler.lastLocalQaVisualAt < 500
          ) {
            return;
          }
          const issuesBySerial = msg.payload?.issues_by_serial;
          const serials =
            issuesBySerial && typeof issuesBySerial === 'object' ? Object.keys(issuesBySerial) : [];
          if (serials.length > 0) {
            crossViewCoordinator.requestRefresh({ shotSerials: serials });
          } else {
            crossViewCoordinator.requestRefresh({ refreshShots: true });
          }
          return;
        }
        if (msg.type === 'automation_updated') {
          scheduleAutomationWsRefresh();
          return;
        }
        if (msg.type === 'action_pulse') {
          renderActionPulse(msg);
          scheduleActionHistoryRefresh();
          return;
        }
        if (msg.type === 'visual_qa_cleared') {
          const payload = msg.payload && typeof msg.payload === 'object' ? msg.payload : {};
          const scopedSerials = new Set();
          if (typeof payload.serial === 'string' && payload.serial) {
            scopedSerials.add(payload.serial);
          }
          if (Array.isArray(payload.cleared)) {
            for (const s of payload.cleared) {
              if (typeof s === 'string' && s) {
                scopedSerials.add(s);
              }
            }
          }
          const clearAll = scopedSerials.size === 0;
          let changed = false;
          const removedIssueIds = new Set();

          for (const dev of state.devices) {
            if (
              (clearAll || scopedSerials.has(dev.serial)) &&
              Array.isArray(dev.qa_issues) &&
              dev.qa_issues.length > 0
            ) {
              for (const issue of dev.qa_issues) {
                if (issue?.id) removedIssueIds.add(issue.id);
              }
              dev.qa_issues = [];
              changed = true;
            }
          }

          for (const [key, inspection] of Object.entries(state.inspections)) {
            if (
              (clearAll || scopedSerials.has(key)) &&
              inspection &&
              Array.isArray(inspection.qa_issues) &&
              inspection.qa_issues.length > 0
            ) {
              for (const issue of inspection.qa_issues) {
                if (issue?.id) removedIssueIds.add(issue.id);
              }
              inspection.qa_issues = [];
              changed = true;
            }
          }

          if (
            state.highlightedIssueId &&
            (clearAll ||
              removedIssueIds.has(state.highlightedIssueId) ||
              (state.selectedSerial && scopedSerials.has(state.selectedSerial)))
          ) {
            state.highlightedIssueId = null;
            changed = true;
          }

          if (changed) {
            crossViewCoordinator.requestRenderOrDefer();
          }
          return;
        }
        crossViewCoordinator.requestRefresh();
      } catch {
        // Ignore malformed websocket messages
      }
    });
  };

  connect();
}

function installDialogFallback() {
  // Light-dismiss fallback for browsers without <dialog closedby> (e.g. Safari)
  if (!('closedBy' in HTMLDialogElement.prototype)) {
    const outside = (e, dialog) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    const bindLightDismiss = (dialog, onDismiss) => {
      if (!dialog) return;
      let pressedOutside = false;
      dialog.addEventListener('pointerdown', (e) => {
        pressedOutside = dialog.open && outside(e, dialog);
      });
      dialog.addEventListener('pointerup', (e) => {
        const shouldDismiss = pressedOutside && dialog.open && outside(e, dialog);
        pressedOutside = false;
        if (shouldDismiss) {
          onDismiss();
        }
      });
      dialog.addEventListener('pointercancel', () => {
        pressedOutside = false;
      });
    };
    bindLightDismiss(els.auditModal, () => els.auditModal.close());
    bindLightDismiss(els.watchersModal, () => els.watchersModal.close());
    bindLightDismiss(els.notifyModal, () => els.notifyModal.close());
    bindLightDismiss(els.liveTouchModal, () => closeLiveTouchModal());
  }
}

function handleRetryDevicesClick(button) {
  if (state.fleetStatus === 'loading' || refreshAllInFlightPromise) {
    return;
  }
  setButtonBusy(button, true);
  refreshAll({ refreshShots: true }).catch((err) => {
    state.fleetStatus = 'error';
    state.fleetError = formatFleetErrorMessage(err);
    renderAll();
  });
}

function bindEvents() {
  els.gridView?.addEventListener('click', (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;

    const retryBtn = target.closest('[data-action="retry-devices"]');
    if (retryBtn && els.gridView.contains(retryBtn)) {
      e.stopPropagation();
      handleRetryDevicesClick(retryBtn);
      return;
    }

    const expandBtn = target.closest('[data-card-expand]');
    if (expandBtn && els.gridView.contains(expandBtn)) {
      e.stopPropagation();
      openImageViewer(expandBtn.getAttribute('data-card-expand') || '', expandBtn);
      return;
    }

    const tapOverlay = target.closest('[data-card-tap-overlay]');
    if (
      tapOverlay &&
      els.gridView.contains(tapOverlay) &&
      state.overviewTapAimSerial &&
      tapOverlay.getAttribute('data-card-tap-overlay') === state.overviewTapAimSerial
    ) {
      e.stopPropagation();
      handleOverviewTapAimPick(tapOverlay, e);
      return;
    }

    const aimBtn = target.closest('[data-card-tap-aim]');
    if (aimBtn && els.gridView.contains(aimBtn)) {
      e.stopPropagation();
      toggleOverviewTapAimMode(aimBtn.getAttribute('data-card-tap-aim') || '');
      return;
    }

    const diffToggle = target.closest('[data-card-diff-toggle]');
    if (diffToggle && els.gridView.contains(diffToggle)) {
      e.stopPropagation();
      toggleOverviewDiff(diffToggle.getAttribute('data-card-diff-toggle') || '');
      return;
    }

    const quickBtn = target.closest('[data-card-quick-action]');
    if (quickBtn && els.gridView.contains(quickBtn)) {
      e.stopPropagation();
      void handleOverviewQuickAction(quickBtn, { shiftKey: Boolean(e.shiftKey) });
      return;
    }

    const btn = target.closest('.btn-open-fullscreen');
    if (btn && els.gridView.contains(btn)) {
      e.stopPropagation();
      const serial = btn.getAttribute('data-fullscreen-serial');
      const dev = state.devices.find((d) => d.serial === serial);
      if (dev) {
        openLiveTouchModal(dev);
      }
      return;
    }

    const card = target.closest('.device-card');
    if (card && els.gridView.contains(card)) {
      selectGridDevice(card.getAttribute('data-serial'));
    }
  });

  els.gridView?.addEventListener('contextmenu', (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;
    const tapBtn = target.closest('[data-card-quick-action="tap"]');
    if (tapBtn && els.gridView.contains(tapBtn)) {
      e.preventDefault();
      e.stopPropagation();
      toggleOverviewTapAimMode(tapBtn.getAttribute('data-serial') || '');
    }
  });

  els.gridView?.addEventListener('keydown', (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;
    const card = target.closest('.device-card');
    if (!card || !els.gridView.contains(card)) return;
    if (target !== card && target.closest('button, a, input, select, textarea')) return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      selectGridDevice(card.getAttribute('data-serial'));
    }
  });

  els.compareSlots?.addEventListener('change', (e) => {
    const target = e.target;
    if (!(target instanceof HTMLSelectElement) || !target.matches('.compare-select')) return;
    const idx = Number(target.getAttribute('data-slot'));
    const nextSerial = target.value;
    const prevSerial = state.compareSerials[idx] || '';
    const existingIdx = state.compareSerials.findIndex(
      (serial, slotIndex) => slotIndex !== idx && serial === nextSerial
    );
    if (existingIdx !== -1) {
      state.compareSerials[existingIdx] = prevSerial;
    }
    state.compareSerials[idx] = nextSerial;
    renderCompare();
  });

  const chooseCompareSlot = (slot) => {
    const serial = slot?.getAttribute('data-serial');
    if (!serial) return;
    if (state.selectedSerial !== serial) {
      state.selectedSerial = serial;
      state.highlightedIssueId = null;
    }
    renderCompare();
    renderInspector();
    ensureInspection(state.selectedSerial);
  };

  els.compareSlots?.addEventListener('click', (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;
    const retryBtn = target.closest('[data-action="retry-devices"]');
    if (retryBtn && els.compareSlots.contains(retryBtn)) {
      e.stopPropagation();
      handleRetryDevicesClick(retryBtn);
      return;
    }
    if (target.closest('select')) return;
    const slot = target.closest('.compare-slot');
    if (slot && els.compareSlots.contains(slot)) {
      chooseCompareSlot(slot);
    }
  });

  els.inspectorBody?.addEventListener('click', (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;
    const retryBtn = target.closest('[data-action="retry-devices"]');
    if (retryBtn && els.inspectorBody.contains(retryBtn)) {
      e.stopPropagation();
      handleRetryDevicesClick(retryBtn);
    }
  });

  els.compareSlots?.addEventListener('keydown', (e) => {
    const target = e.target;
    if (!(target instanceof Element) || target.closest('select')) return;
    const slot = target.closest('.compare-slot');
    if (!slot || !els.compareSlots.contains(slot)) return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      chooseCompareSlot(slot);
    }
  });

  for (const tablist of document.querySelectorAll('[role="tablist"]')) {
    syncTablistState(tablist);
    tablist.addEventListener('keydown', (e) => {
      const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
      if (!tabs.length) return;
      const idx = tabs.indexOf(document.activeElement);
      if (idx === -1) return;
      let nextIdx = -1;
      if (e.key === 'ArrowRight') nextIdx = (idx + 1) % tabs.length;
      else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') nextIdx = 0;
      else if (e.key === 'End') nextIdx = tabs.length - 1;
      if (nextIdx !== -1) {
        e.preventDefault();
        syncTablistState(tablist, tabs[nextIdx]);
        tabs[nextIdx].focus();
        tabs[nextIdx].click();
      }
    });
  }

  const mobileChromeToggle =
    els.btnToggleMobileChrome || document.getElementById('btnToggleMobileChrome');
  if (mobileChromeToggle) {
    els.btnToggleMobileChrome = mobileChromeToggle;
    mobileChromeToggle.addEventListener('click', () => {
      setMobileChromeExpanded(!state.mobileChromeExpanded);
    });
  }

  if (typeof window.matchMedia === 'function') {
    const compactMedia = window.matchMedia(COMPACT_CHROME_MEDIA_QUERY);
    const onCompactMediaChange = (event) => {
      if (event.matches) {
        setMobileChromeExpanded(false);
      }
    };
    if (typeof compactMedia.addEventListener === 'function') {
      compactMedia.addEventListener('change', onCompactMediaChange);
    } else if (typeof compactMedia.addListener === 'function') {
      compactMedia.addListener(onCompactMediaChange);
    }
  }

  for (const btn of document.querySelectorAll('[data-mode]')) {
    btn.addEventListener('click', () => {
      setCockpitMode(btn.getAttribute('data-mode'));
    });
  }

  for (const btn of document.querySelectorAll('[data-view]')) {
    btn.addEventListener('click', () => {
      setViewMode(btn.getAttribute('data-view'));
    });
  }

  for (const btn of document.querySelectorAll('[data-grid-layout]')) {
    btn.addEventListener('click', () => {
      setGridLayout(btn.getAttribute('data-grid-layout'));
      collapseMobileChromeOnCompact();
    });
  }

  const onPreviewImgLoad = (e) => {
    const target = e.target;
    if (target instanceof HTMLImageElement && target.hasAttribute('data-preview-serial')) {
      syncPreviewOverlayForFrame(target.closest('.preview-frame, .compare-shot-wrap'));
    }
  };
  els.gridView?.addEventListener('load', onPreviewImgLoad, true);
  els.compareSlots?.addEventListener('load', onPreviewImgLoad, true);
  window.addEventListener('resize', () => syncPreviewOverlayBounds());
  ensurePreviewOverlayObserver();

  for (const btn of document.querySelectorAll('[data-tab]')) {
    btn.addEventListener('click', () => {
      const tabKey = btn.getAttribute('data-tab');
      if (!tabKey) return;
      setActiveInspectorTab(tabKey);
      if (state.drawerCollapsed) {
        setDrawerCollapsed(false, { persist: true });
      }
      state.openAccordions[tabKey] = true;
      renderInspector();
      focusAccordionSection(tabKey);
      if (tabKey === 'console-net' && state.selectedSerial) {
        ensureInspection(state.selectedSerial);
      }
    });
  }

  els.btnToggleDrawer.addEventListener('click', () => {
    setDrawerCollapsed(!state.drawerCollapsed, { persist: true });
  });

  els.routePreset.addEventListener('change', () => {
    const selectedUrl = normalizeUrlEntry(els.routePreset.value);
    if (!selectedUrl) return;
    els.targetUrlInput.value = selectedUrl;
    syncPinButtonState();
    syncFleetTargetUrlUi();
    syncAllDevices(selectedUrl);
    collapseMobileChromeOnCompact();
  });

  els.targetUrlInput.addEventListener('input', () => {
    syncPinButtonState();
    syncTargetUrlRoutePreset();
    syncFleetTargetUrlUi();
  });

  els.btnPinUrl?.addEventListener('click', () => {
    togglePinUrl(els.targetUrlInput.value);
  });

  // IME-safe Enter handling for URL and Fleet forms
  for (const input of [els.targetUrlInput, els.fleetInstruction]) {
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        if (event.isComposing || event.keyCode === 229) {
          event.preventDefault();
        }
      }
    });
  }

  els.urlForm.addEventListener('submit', (e) => {
    e.preventDefault();
    syncAllDevices(els.targetUrlInput.value.trim());
  });

  document.getElementById('btnVisualQa').addEventListener('click', () => {
    collapseMobileChromeOnCompact();
    runVisualQaScan({
      successMessage: 'Visual QA スキャン完了',
      errorPrefix: 'Visual QA failed',
    });
  });

  document.getElementById('btnClearVisualQa')?.addEventListener('click', () => {
    collapseMobileChromeOnCompact();
    clearVisualQaOverlays();
  });

  document.getElementById('btnAuditBundle').addEventListener('click', (e) => {
    collapseMobileChromeOnCompact();
    state.auditSerials = null;
    generateAndShowAuditModal(null, {
      triggerEl: e.currentTarget instanceof HTMLElement ? e.currentTarget : null,
    });
  });

  els.btnCompareSwap?.addEventListener('click', () => {
    const active = state.compareSerials.filter(Boolean);
    if (active.length < 2) return;
    if (state.compareSerials.length >= 3 && state.compareSerials[2]) {
      const [slot0, slot1, slot2] = state.compareSerials;
      state.compareSerials = [slot1, slot2, slot0];
    } else {
      const [left, right] = state.compareSerials;
      state.compareSerials[0] = right || '';
      state.compareSerials[1] = left || '';
    }
    renderCompare();
  });

  els.btnCompareSyncScroll?.addEventListener('click', () => {
    state.compareSyncScroll = !state.compareSyncScroll;
    renderCompareSyncScrollButton();
    showToast(
      state.compareSyncScroll
        ? '同期スクロール ON（全比較端末を連動）'
        : '同期スクロール OFF（選択中の端末のみスクロール）',
      'info'
    );
  });

  els.btnCompareVisualQa?.addEventListener('click', () => {
    const serials = [...new Set(state.compareSerials.filter(Boolean))];
    if (!serials.length) return;
    runVisualQaScan({
      serials,
      successMessage: `比較中の${serials.length}台で Visual QA スキャン完了`,
      errorPrefix: 'Compare Visual QA failed',
    });
  });

  document.getElementById('btnCompareAudit').addEventListener('click', (e) => {
    const serials = [...new Set(state.compareSerials.filter(Boolean))];
    state.auditSerials = serials.length ? serials : null;
    generateAndShowAuditModal(state.auditSerials, {
      triggerEl: e.currentTarget instanceof HTMLElement ? e.currentTarget : null,
    });
  });

  els.fleetPreset.addEventListener('change', () => {
    if (els.fleetPreset.value) {
      els.fleetInstruction.value = els.fleetPreset.value;
    }
  });

  els.btnFleetTargetUrl?.addEventListener('click', () => {
    openFleetTargetUrlEditor();
  });

  els.fleetTargetUrlInput?.addEventListener('input', () => {
    if (!state.fleetUrlEditing || !els.targetUrlInput) return;
    els.targetUrlInput.value = els.fleetTargetUrlInput.value;
    syncPinButtonState();
    syncTargetUrlRoutePreset();
    syncFleetTargetUrlUi();
  });

  els.fleetTargetUrlInput?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      if (event.isComposing || event.keyCode === 229) {
        event.preventDefault();
        return;
      }
      event.preventDefault();
      closeFleetTargetUrlEditor({ commit: true, restoreFocus: true });
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeFleetTargetUrlEditor({ commit: false, restoreFocus: true });
    }
  });

  els.fleetTargetUrlInput?.addEventListener('blur', () => {
    if (!state.fleetUrlEditing) return;
    closeFleetTargetUrlEditor({ commit: true, restoreFocus: false });
  });

  els.fleetForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (state.fleetUrlEditing) {
      closeFleetTargetUrlEditor({ commit: true, restoreFocus: false });
    }
    if (state.fleetDispatchInFlight) return;
    const instruction = els.fleetInstruction.value.trim();
    if (!instruction) {
      showToast('並列タスク指示を入力してください', 'warn');
      return;
    }
    state.fleetDispatchInFlight = true;
    setButtonBusy(els.btnDispatchFleet, true);
    collapseMobileChromeOnCompact();
    try {
      const jobs = await apiPost('/api/fleet/dispatch', {
        instruction,
        target_url: els.targetUrlInput.value.trim(),
        wait: false,
      });
      showToast(`${jobs.length}台の端末へ並列ジョブを投入しました`, 'info');
      await scheduleRefresh();
    } catch (err) {
      showToast(`Fleet dispatch failed: ${err.message}`, 'fail');
    } finally {
      state.fleetDispatchInFlight = false;
      setButtonBusy(els.btnDispatchFleet, false);
    }
  });

  function syncScrollPresetButtons(percent) {
    const pct = Number(percent);
    syncToggleGroupButtons(
      '[data-scroll-preset]',
      (btn) => Number(btn.getAttribute('data-scroll-preset')) === pct
    );
  }

  async function syncCompareScroll(percent) {
    const pct = Math.max(0, Math.min(100, Number(percent) || 0));
    els.syncScrollSlider.value = String(pct);
    els.syncScrollSlider.setAttribute('aria-valuetext', `${pct}%`);
    els.syncScrollValue.textContent = `${pct}%`;
    syncScrollPresetButtons(pct);
    const compared = [...new Set(state.compareSerials.filter(Boolean))];
    const targets = state.compareSyncScroll
      ? compared
      : compared.includes(state.selectedSerial)
        ? [state.selectedSerial]
        : compared.slice(0, 1);
    if (!targets.length) return;
    try {
      const results = await Promise.all(
        targets.map((s) => apiPost(`/api/devices/${encodeURIComponent(s)}/scroll`, { percent: pct }))
      );
      for (const res of results) {
        if (res?.serial) {
          state.scrollPercents[res.serial] = Number(res.scroll_percent ?? pct);
        }
      }
      clearPreviewEtags(targets);
      await scheduleRefresh({ shotSerials: targets });
    } catch (err) {
      showToast(`同期スクロール失敗: ${err.message}`, 'fail');
    }
  }

  els.syncScrollSlider.addEventListener('input', (e) => {
    els.syncScrollSlider.setAttribute('aria-valuetext', `${e.target.value}%`);
    els.syncScrollValue.textContent = `${e.target.value}%`;
    syncScrollPresetButtons(e.target.value);
  });

  els.syncScrollSlider.addEventListener('change', (e) => {
    syncCompareScroll(e.target.value);
  });

  for (const btn of document.querySelectorAll('[data-scroll-preset]')) {
    btn.addEventListener('click', () => {
      syncCompareScroll(btn.getAttribute('data-scroll-preset'));
    });
  }

  document.getElementById('btnCloseAuditModal').addEventListener('click', () => {
    els.auditModal.close();
  });

  els.btnToggleAuditOptions?.addEventListener('click', () => {
    const isExpanded =
      els.btnToggleAuditOptions.getAttribute('aria-expanded') === 'true';
    setAuditOptionsExpanded(!isExpanded);
  });

  els.btnToggleAuditDevices?.addEventListener('click', () => {
    const isExpanded =
      els.btnToggleAuditDevices.getAttribute('aria-expanded') === 'true';
    setAuditDevicesExpanded(!isExpanded);
  });

  els.btnAuditMoreExports?.addEventListener('click', () => {
    const willOpen = !isAuditMoreExportsOpen();
    setAuditMoreExportsOpen(willOpen, { focusFirst: willOpen });
  });

  els.auditMoreExportsMenu?.addEventListener('click', (e) => {
    if (!isAuditMoreExportsOpen()) return;
    const action = e.target instanceof Element ? e.target.closest('button, a') : null;
    if (!action || !els.auditMoreExportsMenu.contains(action)) return;
    if (action.hasAttribute('disabled') || action.getAttribute('aria-disabled') === 'true') {
      return;
    }
    setAuditMoreExportsOpen(false, { restoreFocus: true });
  });

  document.addEventListener('click', (e) => {
    if (!isAuditMoreExportsOpen()) return;
    if (e.target instanceof Node && els.auditMoreExports?.contains(e.target)) return;
    setAuditMoreExportsOpen(false);
  });

  els.auditModal?.addEventListener('cancel', (e) => {
    if (isAuditMoreExportsOpen()) {
      e.preventDefault();
      setAuditMoreExportsOpen(false, { restoreFocus: true });
    }
  });

  els.auditModal?.addEventListener('keydown', (e) => {
    if (!isAuditMoreExportsOpen()) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      setAuditMoreExportsOpen(false, { restoreFocus: true });
      return;
    }
    if (e.key === 'Tab' && !e.altKey && !e.ctrlKey && !e.metaKey) {
      trapAuditMoreExportsTab(e);
      return;
    }
    if (
      !e.altKey &&
      !e.ctrlKey &&
      !e.metaKey &&
      !e.shiftKey &&
      (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Home' || e.key === 'End')
    ) {
      handleAuditMoreExportsArrowNavigation(e);
    }
  });

  const compactAuditMq = window.matchMedia?.(COMPACT_AUDIT_MODAL_MEDIA);
  compactAuditMq?.addEventListener?.('change', (e) => {
    setAuditMoreExportsOpen(false);
    if (!e.matches) {
      setAuditOptionsExpanded(true);
      setAuditDevicesExpanded(true);
    } else if (els.auditModal?.open) {
      setAuditOptionsExpanded(false);
      setAuditDevicesExpanded(false);
    }
  });

  function teardownBlockingModalClose({
    dialogEl,
    toastStackEl,
    returnFocusKey,
    onBeforeFocusRestore,
    onAfterFocusRestore,
  }) {
    unregisterOpenModal(dialogEl);
    clearModalToastStack(toastStackEl);
    onBeforeFocusRestore?.();
    const returnFocus = state[returnFocusKey];
    state[returnFocusKey] = null;
    restoreFocusTarget(returnFocus);
    onAfterFocusRestore?.();
    if (!isBlockingModalOpen()) {
      crossViewCoordinator.flushDeferredRefresh();
    }
    if (state.liveMonitorEnabled && !document.hidden && !isBlockingModalOpen()) {
      scheduleLiveMonitor({ immediate: true });
    }
  }

  els.auditModal?.addEventListener('close', () => {
    teardownBlockingModalClose({
      dialogEl: els.auditModal,
      toastStackEl: els.auditToastStack,
      returnFocusKey: 'auditModalReturnFocus',
      onBeforeFocusRestore: () => {
        abortAuditGeneration({ bumpSeq: true });
        abortAuditHistoryLoad({ bumpSeq: true });
        abortAuditDiff({ bumpSeq: true });
        setAuditMoreExportsOpen(false);
      },
    });
  });

  document.getElementById('btnLiveTouchOpenNotifications')?.addEventListener('click', () => {
    const shortcutsTrigger = els.liveTouchModal?.querySelector('[data-lt-popover="shortcuts"]');
    const fallbackTrigger = document.getElementById('btnCloseLiveTouch');
    const returnFocusEl =
      shortcutsTrigger instanceof HTMLElement &&
      !shortcutsTrigger.disabled &&
      !shortcutsTrigger.hidden
        ? shortcutsTrigger
        : fallbackTrigger;
    closeLiveTouchPopovers({ restoreFocus: true });
    openNotifyModal(state.liveTouchSerial, { returnFocusEl });
  });

  els.btnCloseWatchersModal?.addEventListener('click', () => {
    els.watchersModal?.close();
  });

  els.watchersModal?.addEventListener('close', () => {
    teardownBlockingModalClose({
      dialogEl: els.watchersModal,
      toastStackEl: els.watchersToastStack,
      returnFocusKey: 'watchersModalReturnFocus',
      onBeforeFocusRestore: () => {
        cancelWatchersModalFetches();
        state.actionHistoryExpandedSeqs.clear();
        setButtonBusy(els.btnWatchersRefresh, false);
        setButtonBusy(els.btnWatchersDisarmDevice, false);
      },
    });
  });

  els.watchersSerialFilter?.addEventListener('change', () => {
    state.watchersFilterSerial = els.watchersSerialFilter.value || '';
    renderWatchersModal();
    if (els.watchersModal?.open) {
      void refreshActiveWatchersTab();
    }
  });

  els.btnWatchersRefresh?.addEventListener('click', () => {
    if (!els.watchersModal?.open) return;
    void refreshActiveWatchersTab();
  });

  els.tabWatcherEvents?.addEventListener('click', () => {
    setWatchersActiveTab('watchers');
  });

  els.tabActionHistory?.addEventListener('click', () => {
    setWatchersActiveTab('action_history');
  });

  els.actionHistoryFilterBar?.addEventListener('click', (e) => {
    const chip = e.target.closest('[data-action-history-status]');
    if (!chip || !els.actionHistoryFilterBar.contains(chip)) return;
    const nextStatus = chip.getAttribute('data-action-history-status') || 'all';
    if (nextStatus !== 'all' && nextStatus !== 'ok' && nextStatus !== 'err') return;
    if (state.actionHistoryFilterStatus === nextStatus) return;
    state.actionHistoryFilterStatus = nextStatus;
    renderActionHistoryPanel();
  });

  els.actionHistoryCallerFilter?.addEventListener('change', () => {
    state.actionHistoryFilterCaller = els.actionHistoryCallerFilter.value || '';
    syncActionHistoryFilterControls();
    if (els.watchersModal?.open && state.watchersActiveTab === 'action_history') {
      void fetchActionHistory();
    }
  });

  els.actionHistorySearchInput?.addEventListener('input', () => {
    const nextQuery = els.actionHistorySearchInput.value || '';
    if (els.btnActionHistoryReset) {
      els.btnActionHistoryReset.disabled = !hasActiveActionHistoryFilters();
    }
    if (actionHistorySearchTimer !== null) {
      window.clearTimeout(actionHistorySearchTimer);
    }
    actionHistorySearchTimer = window.setTimeout(() => {
      actionHistorySearchTimer = null;
      if (!els.watchersModal?.open) return;
      state.actionHistoryFilterQuery = nextQuery;
      if (state.watchersActiveTab === 'action_history') {
        renderActionHistoryPanel();
      }
    }, ACTION_HISTORY_SEARCH_DEBOUNCE_MS);
  });

  els.btnActionHistoryReset?.addEventListener('click', () => {
    resetActionHistoryFilters();
  });

  els.btnWatchersDisarmDevice?.addEventListener('click', () => {
    void disarmWatchersForSelectedSerial();
  });

  els.watchersActiveList?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-disarm-watcher]');
    if (!btn || !els.watchersActiveList.contains(btn)) return;
    const wid = btn.getAttribute('data-disarm-watcher') || '';
    void disarmSingleWatcher(wid);
  });

  els.btnCloseNotifyModal?.addEventListener('click', () => {
    els.notifyModal?.close();
  });

  els.notifyModal?.addEventListener('close', () => {
    teardownBlockingModalClose({
      dialogEl: els.notifyModal,
      toastStackEl: els.notifyToastStack,
      returnFocusKey: 'notifyModalReturnFocus',
      onBeforeFocusRestore: () => {
        abortNotificationsFetch();
        state.notifyRequestSeq += 1;
        state.notifyLoading = false;
        setButtonBusy(els.btnNotifyRefresh, false);
      },
      onAfterFocusRestore: () => {
        if (els.liveTouchModal?.open && !els.liveTouchModal.contains(document.activeElement)) {
          const closeBtn = document.getElementById('btnCloseLiveTouch');
          if (closeBtn instanceof HTMLElement && !closeBtn.hasAttribute('disabled')) {
            closeBtn.focus({ preventScroll: true });
          }
        }
      },
    });
  });

  els.btnNotifyOtpOnly?.addEventListener('click', () => {
    state.notifyOtpOnly = !state.notifyOtpOnly;
    if (state.notifyData || state.notifyLoading) {
      renderNotifyModalBody();
      return;
    }
    loadNotificationsForModal();
  });

  const handleNotifyQueryLiveUpdate = () => {
    state.notifyQuery = els.notifyQueryInput?.value || '';
    if (state.notifyData) {
      renderNotifyModalBody();
    }
  };
  els.notifyQueryInput?.addEventListener('input', handleNotifyQueryLiveUpdate);
  els.notifyQueryInput?.addEventListener('search', handleNotifyQueryLiveUpdate);

  els.notifyQueryInput?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.isComposing) {
      e.preventDefault();
      els.notifyFilterForm?.requestSubmit();
    }
  });

  els.notifyFilterForm?.addEventListener('submit', (e) => {
    e.preventDefault();
    state.notifyQuery = els.notifyQueryInput?.value || '';
    if (state.notifyData?.supported === false) {
      renderNotifyModalBody();
      return;
    }
    const isExplicitRefresh = e.submitter === els.btnNotifyRefresh;
    if (isExplicitRefresh || !state.notifyData) {
      if (!isExplicitRefresh && state.notifyLoading) {
        renderNotifyModalBody();
        return;
      }
      loadNotificationsForModal();
      return;
    }
    renderNotifyModalBody();
  });

  els.notifyModalBody?.addEventListener('click', async (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;
    const badge = target.closest('.notify-otp-badge');
    if (!badge || !els.notifyModalBody.contains(badge)) return;
    const code = badge.getAttribute('data-otp-code');
    if (!code) return;
    let copied = false;
    try {
      await navigator.clipboard.writeText(code);
      copied = true;
    } catch {
      copied = false;
    }
    badge.innerHTML = `<span class="notify-otp-label">${copied ? 'Copied' : 'OTP'}</span> <span>${escapeHtml(
      code
    )}</span>`;
    badge.classList.add('is-copied');
    showToast(copied ? `Copied OTP: ${code}` : `OTP: ${code}`, copied ? 'pass' : 'info');
  });

  els.auditBaselineSelect?.addEventListener('change', (e) => {
    const baselineId = e.target.value;
    if (!baselineId) {
      clearAuditDiffState();
      renderAuditModalBody();
      return;
    }
    loadAuditDiff(baselineId, state.lastBundle?.bundle_id);
  });

  els.auditHistorySelect?.addEventListener('change', (e) => {
    const selectedId = e.target.value;
    if (selectedId && selectedId !== state.lastBundle?.bundle_id) {
      loadAuditBundleFromHistory(selectedId);
    }
  });

  els.btnAuditReloadLatest?.addEventListener('click', async () => {
    await refreshAuditHistory();
    const latest = state.auditHistory[0];
    if (!latest?.bundle_id) {
      showToast('再表示できる履歴がありません', 'warn');
      return;
    }
    if (els.auditHistorySelect) {
      els.auditHistorySelect.value = latest.bundle_id;
    }
    await loadAuditBundleFromHistory(latest.bundle_id);
  });

  els.auditFilterChip?.addEventListener('click', () => {
    state.auditSerials = null;
    renderAuditFilterChip();
    generateAndShowAuditModal(null);
  });

  for (const btn of document.querySelectorAll('[data-scope]')) {
    btn.addEventListener('click', () => {
      syncAuditScopeButtons(btn.getAttribute('data-scope'));
      generateAndShowAuditModal(state.auditSerials);
    });
  }

  for (const btn of document.querySelectorAll('[data-sheet]')) {
    btn.addEventListener('click', () => {
      syncAuditSheetButtons(btn.getAttribute('data-sheet'));
      generateAndShowAuditModal(state.auditSerials);
    });
  }

  for (const btn of document.querySelectorAll('[data-preview]')) {
    btn.addEventListener('click', () => {
      state.auditPreviewTab = btn.getAttribute('data-preview');
      syncTablistState(btn.closest('[role="tablist"]'), btn);
      renderAuditModalBody();
    });
  }

  document.getElementById('btnDownloadJson').addEventListener('click', () => {
    if (!state.lastBundle) return;
    const blob = new Blob([JSON.stringify(state.lastBundle.audit_json, null, 2)], {
      type: 'application/json',
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'audit-bundle.json';
    a.click();
    URL.revokeObjectURL(url);
  });

  document.getElementById('btnCopyMd').addEventListener('click', async () => {
    if (!state.lastBundle) return;
    try {
      await copyTextToClipboard(state.lastBundle.fix_plan_md);
      showToast('fix-plan.md をクリップボードへコピーしました', 'pass');
    } catch (err) {
      showToast(`コピー失敗: ${err.message}`, 'fail');
    }
  });

  document.getElementById('btnSendMcp').addEventListener('click', async () => {
    const b = state.lastBundle;
    if (!b) return;
    const { historyRecord, scope, sheetMode, serials } = resolveAuditBundleMetadata(
      b.bundle_id,
      b.audit_json,
      {
        scope: state.auditScope,
        sheetMode: state.auditSheetMode,
        serials: state.auditSerials,
      }
    );
    const url =
      b.audit_json?.targetUrl || historyRecord?.targetUrl || els.targetUrlInput.value.trim();
    const payload = {
      tool: 'export_audit_bundle',
      bundle_id: b.bundle_id,
      url,
      scope,
      sheet_mode: sheetMode,
      serials,
      arguments: {
        url,
        scope,
        sheet_mode: sheetMode,
        serials,
      },
    };
    try {
      await copyTextToClipboard(JSON.stringify(payload, null, 2));
      showToast(`MCP export_audit_bundle ペイロードをコピーしました (${b.bundle_id})`, 'pass');
    } catch (err) {
      showToast(`MCPペイロードのコピーに失敗しました: ${err.message}`, 'fail');
    }
  });

  els.btnLiveMonitor?.addEventListener('click', () => {
    state.liveMonitorEnabled = !state.liveMonitorEnabled;
    renderLiveControls();
    if (state.liveMonitorEnabled) {
      scheduleLiveMonitor({ immediate: true });
    } else {
      stopLiveMonitor();
    }
  });

  els.liveIntervalSelect?.addEventListener('change', (e) => {
    const ms = Number(e.target.value);
    if (VALID_LIVE_MONITOR_INTERVALS.has(ms)) {
      state.liveMonitorIntervalMs = ms;
      saveLiveMonitorInterval(ms);
      if (state.liveMonitorEnabled && !document.hidden) {
        scheduleLiveMonitor();
      }
    }
  });

  els.btnCloseImageViewer?.addEventListener('click', (e) => {
    e.stopPropagation();
    closeImageViewer();
  });

  els.imageViewer?.addEventListener('click', (e) => {
    if (e.target === els.imageViewer) {
      closeImageViewer();
    }
  });

  els.imageViewer?.addEventListener(
    'wheel',
    (e) => {
      if (!imageViewerState.open) return;
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
      const next = clampImageViewerTransform(
        imageViewerState.scale * factor,
        imageViewerState.tx,
        imageViewerState.ty
      );
      imageViewerState.scale = next.scale;
      imageViewerState.tx = next.tx;
      imageViewerState.ty = next.ty;
      applyImageViewerTransform();
    },
    { passive: false }
  );

  els.imageViewerImg?.addEventListener('dblclick', (e) => {
    e.preventDefault();
    resetImageViewerTransform();
  });

  els.imageViewerImg?.addEventListener('pointerdown', (e) => {
    if (!imageViewerState.open) return;
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    e.preventDefault();
    try {
      els.imageViewerImg.setPointerCapture(e.pointerId);
    } catch {
      // ignore if capture unsupported
    }
    imageViewerState.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

    if (imageViewerState.pointers.size === 2) {
      const [p1, p2] = Array.from(imageViewerState.pointers.values());
      const dist = Math.hypot(p2.x - p1.x, p2.y - p1.y) || 1;
      imageViewerState.pinchStart = {
        dist,
        scale: imageViewerState.scale,
        tx: imageViewerState.tx,
        ty: imageViewerState.ty,
        midX: (p1.x + p2.x) / 2,
        midY: (p1.y + p2.y) / 2,
      };
      imageViewerState.panStart = null;
      return;
    }

    if (imageViewerState.pointers.size === 1) {
      if (e.pointerType !== 'mouse') {
        const now = Date.now();
        if (now - imageViewerState.lastTapAt < 300) {
          imageViewerState.lastTapAt = 0;
          resetImageViewerTransform();
          return;
        }
        imageViewerState.lastTapAt = now;
      }
      if (imageViewerState.scale > 1.01) {
        imageViewerState.panStart = {
          x: e.clientX,
          y: e.clientY,
          tx: imageViewerState.tx,
          ty: imageViewerState.ty,
        };
        els.imageViewerImg.classList.add('is-panning');
      }
    }
  });

  els.imageViewerImg?.addEventListener('pointermove', (e) => {
    if (!imageViewerState.open || !imageViewerState.pointers.has(e.pointerId)) return;
    imageViewerState.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

    if (imageViewerState.pointers.size === 2 && imageViewerState.pinchStart) {
      const [p1, p2] = Array.from(imageViewerState.pointers.values());
      const dist = Math.hypot(p2.x - p1.x, p2.y - p1.y) || 1;
      const midX = (p1.x + p2.x) / 2;
      const midY = (p1.y + p2.y) / 2;
      const ps = imageViewerState.pinchStart;
      const next = clampImageViewerTransform(
        ps.scale * (dist / ps.dist),
        ps.tx + (midX - ps.midX),
        ps.ty + (midY - ps.midY)
      );
      imageViewerState.scale = next.scale;
      imageViewerState.tx = next.tx;
      imageViewerState.ty = next.ty;
      applyImageViewerTransform();
      return;
    }

    if (imageViewerState.pointers.size === 1 && imageViewerState.panStart) {
      const ps = imageViewerState.panStart;
      const next = clampImageViewerTransform(
        imageViewerState.scale,
        ps.tx + (e.clientX - ps.x),
        ps.ty + (e.clientY - ps.y)
      );
      imageViewerState.tx = next.tx;
      imageViewerState.ty = next.ty;
      applyImageViewerTransform();
    }
  });

  const endImageViewerPointer = (e) => {
    imageViewerState.pointers.delete(e.pointerId);
    if (imageViewerState.pointers.size < 2) {
      imageViewerState.pinchStart = null;
    }
    if (imageViewerState.pointers.size === 0) {
      imageViewerState.panStart = null;
      els.imageViewerImg?.classList.remove('is-panning');
    } else if (imageViewerState.pointers.size === 1 && imageViewerState.scale > 1.01) {
      const remaining = Array.from(imageViewerState.pointers.values())[0];
      imageViewerState.panStart = {
        x: remaining.x,
        y: remaining.y,
        tx: imageViewerState.tx,
        ty: imageViewerState.ty,
      };
    }
  };
  els.imageViewerImg?.addEventListener('pointerup', endImageViewerPointer);
  els.imageViewerImg?.addEventListener('pointercancel', endImageViewerPointer);

  document.getElementById('btnPwaReload')?.addEventListener('click', () => {
    window.location.reload();
  });

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      stopLiveMonitor();
    } else if (state.liveMonitorEnabled) {
      scheduleLiveMonitor({ immediate: true });
    }
  });

  document.getElementById('btnCloseLiveTouch')?.addEventListener('click', () => {
    closeLiveTouchModal();
  });

  els.btnLiveTouchNativeBar?.addEventListener('click', () => {
    toggleLiveTouchNativeBar();
  });

  els.liveTouchStage?.addEventListener('click', (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;

    const closeBtn = target.closest('[data-lt-close-popover]');
    if (closeBtn) {
      closeLiveTouchPopovers({ restoreFocus: true });
      return;
    }

    const popoverBtn = target.closest('[data-lt-popover]');
    if (popoverBtn && !popoverBtn.disabled) {
      toggleLiveTouchPopover(popoverBtn.getAttribute('data-lt-popover'));
      return;
    }

    const keyBtn = target.closest('[data-lt-key]');
    if (keyBtn && !keyBtn.disabled) {
      const keycode = keyBtn.getAttribute('data-lt-key');
      if (keycode) {
        sendLiveTouchKeyevent(keycode);
      }
      return;
    }

    const softKbdBtn = target.closest('#btnLiveTouchSoftKbd');
    if (softKbdBtn && !softKbdBtn.disabled) {
      toggleLiveTouchSoftKeyboard();
      return;
    }

    const actionBtn = target.closest('[data-lt-action]');
    if (actionBtn && !actionBtn.disabled) {
      const action = actionBtn.getAttribute('data-lt-action');
      if (action) {
        dispatchLiveTouchAction(action);
      }
      return;
    }

    if (
      state.liveTouchOpenPopover &&
      !target.closest('[data-lt-popover-panel]') &&
      !target.closest('.live-touch-toolbar')
    ) {
      closeLiveTouchPopovers();
    }
  });

  els.liveTouchTextInput?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.isComposing || event.keyCode === 229)) {
      event.preventDefault();
    }
  });

  els.liveTouchTextForm?.addEventListener('submit', (e) => {
    e.preventDefault();
    sendLiveTouchText();
  });

  els.liveTouchModal?.addEventListener('cancel', (e) => {
    if (state.liveTouchOpenPopover) {
      e.preventDefault();
      closeLiveTouchPopovers({ restoreFocus: true });
    }
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && imageViewerState.open) {
      e.preventDefault();
      e.stopPropagation();
      closeImageViewer();
      return;
    }
    if (
      e.key === 'Escape' &&
      state.overviewTapAimSerial &&
      !els.liveTouchModal?.open &&
      !els.notifyModal?.open &&
      !els.auditModal?.open &&
      !els.watchersModal?.open
    ) {
      e.preventDefault();
      exitOverviewTapAimMode({ notify: true });
      return;
    }
    if (!els.liveTouchModal?.open) return;
    if (els.notifyModal?.open || els.auditModal?.open || els.watchersModal?.open) return;

    if (state.liveTouchOpenPopover) {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        closeLiveTouchPopovers({ restoreFocus: true });
        return;
      }

      if (e.key === 'Tab' && !e.altKey && !e.ctrlKey && !e.metaKey) {
        trapLiveTouchPopoverTab(e, state.liveTouchOpenPopover);
        return;
      }

      return;
    }

    const activeEl = document.activeElement;
    if (
      activeEl instanceof Element &&
      (activeEl.matches('input, textarea, select') || activeEl.isContentEditable)
    ) {
      return;
    }

    if (!e.altKey || e.ctrlKey || e.metaKey) return;

    const keyLower = typeof e.key === 'string' ? e.key.toLowerCase() : '';
    const code = e.code || '';

    const hotkeyActionMap = [
      { match: code === 'ArrowLeft' || e.key === 'ArrowLeft', action: 'nav_back', cap: 'keyevent' },
      { match: code === 'KeyH' || keyLower === 'h', action: 'nav_home', cap: 'keyevent' },
      { match: code === 'KeyR' || keyLower === 'r', action: 'nav_recents', cap: 'keyevent' },
      { match: code === 'KeyN' || keyLower === 'n', action: 'open_notifications', cap: 'statusbar' },
      { match: code === 'KeyQ' || keyLower === 'q', action: 'open_quick_settings', cap: 'statusbar' },
      { match: code === 'BracketLeft' || e.key === '[', action: 'swipe_prev', cap: 'swipe' },
      { match: code === 'BracketRight' || e.key === ']', action: 'swipe_next', cap: 'swipe' },
      { match: code === 'KeyP' || keyLower === 'p', action: 'wake_or_power', cap: 'wake' },
      { match: code === 'KeyO' || keyLower === 'o', action: 'rotate_toggle', cap: 'rotation' },
      { match: code === 'KeyV' || keyLower === 'v', action: 'visual_qa', cap: 'visual_qa' },
    ];

    if (code === 'KeyT' || keyLower === 't') {
      e.preventDefault();
      toggleLiveTouchNativeBar();
      return;
    }

    if (code === 'KeyI' || keyLower === 'i') {
      e.preventDefault();
      toggleLiveTouchPopover('text');
      return;
    }

    const matched = hotkeyActionMap.find((entry) => entry.match);
    if (!matched) return;

    e.preventDefault();
    const dev = getLiveTouchDevice();
    if (!hasDeviceCapability(dev, matched.cap)) {
      return;
    }
    dispatchLiveTouchAction(matched.action);
  });

  document.addEventListener('keydown', (e) => {
    if (e.repeat || e.isComposing) return;
    if (e.ctrlKey && e.altKey && e.shiftKey && !e.metaKey) {
      if (shouldBlockGlobalStreamDeckShortcut()) return;
      if (handleGlobalStreamDeckShortcut(e)) {
        e.preventDefault();
        e.stopPropagation();
      }
    }
  });

  els.liveTouchModal?.addEventListener('close', () => {
    unregisterOpenModal(els.liveTouchModal);
    clearModalToastStack(els.liveTouchToastStack);
    crossViewCoordinator.exitLiveTouch();
  });

  let liveTouchResizeRaf = null;
  window.addEventListener('resize', () => {
    if (!isLiveModalOpen()) return;
    if (liveTouchResizeRaf !== null) {
      cancelAnimationFrame(liveTouchResizeRaf);
    }
    liveTouchResizeRaf = requestAnimationFrame(() => {
      liveTouchResizeRaf = null;
      if (!isLiveModalOpen()) return;
      const activeDev = getLiveTouchDevice();
      if (activeDev) {
        updateLiveTouchModalWidth(activeDev);
      }
    });
  });

  els.liveTouchIframe?.addEventListener('load', () => {
    const rawSrc = (els.liveTouchIframe.getAttribute('src') || '').trim().toLowerCase();
    const resolvedSrc = (els.liveTouchIframe.src || '').trim().toLowerCase();
    const activeDev = getLiveTouchDevice();
    if (
      !isLiveModalOpen() ||
      !activeDev ||
      isIosDevice(activeDev) ||
      !rawSrc ||
      rawSrc.startsWith('about:blank') ||
      resolvedSrc.startsWith('about:blank')
    ) {
      return;
    }
    requestLiveTouchDimensions();
  });

  els.liveTouchIframe?.addEventListener('error', () => {
    const rawSrc = (els.liveTouchIframe.getAttribute('src') || '').trim().toLowerCase();
    const activeDev = getLiveTouchDevice();
    if (
      !isLiveModalOpen() ||
      !activeDev ||
      isIosDevice(activeDev) ||
      !rawSrc ||
      rawSrc.startsWith('about:blank')
    ) {
      return;
    }
    handleLiveTouchEmbedError('error', state.liveTouchEmbedRequestId);
  });

  window.addEventListener('message', (event) => {
    if (event.data?.type === 'devicelab:hotkey') {
      if (!isTrustedLiveTouchMessage(event)) {
        return;
      }
      if (shouldBlockGlobalStreamDeckShortcut()) {
        return;
      }
      handleGlobalStreamDeckShortcut(event.data);
      return;
    }

    if (event.data?.type === 'ws-scrcpy-web:theme-ready') {
      if (!isTrustedLiveTouchMessage(event)) {
        return;
      }
      markLiveTouchEmbedReady();
      const targetOrigin = getEmbedOrigin();
      if (targetOrigin && els.liveTouchIframe?.contentWindow) {
        try {
          els.liveTouchIframe.contentWindow.postMessage(
            { type: 'ws-scrcpy-web:theme', theme: 'dark' },
            targetOrigin
          );
        } catch {
          // ignore cross-origin or detached iframe errors
        }
      }
      return;
    }

    handleLiveTouchDimensionsMessage(event);
  });
}

installDialogFallback();
initUrlControls();
bindEvents();
const initialDrawerCollapsed = isStackedInspectorViewport()
  ? (loadStoredStackedDrawerCollapsed() ?? true)
  : false;
setDrawerCollapsed(initialDrawerCollapsed, { persist: false });
setMobileChromeExpanded(false);
ensureStickyTopOffsetObserver();
const initialModeBtn = document.querySelector(`[data-mode="${state.mode}"]`);
if (initialModeBtn) {
  syncToggleGroupButtons('[data-mode]', initialModeBtn);
}
setActiveInspectorTab(state.activeTab);
renderLiveControls();
applyGridLayout();
renderAll();
setupWebSocket();
Promise.all([loadHealth(), refreshAll({ refreshShots: true }), fetchAutomations({ force: true })])
  .then(() => {
    applyInitialUrlFocusOnce();
  })
  .catch((err) => {
    state.fleetStatus = 'error';
    state.fleetError = formatFleetErrorMessage(err);
    renderAll();
  })
  .finally(() => {
    scheduleLiveMonitor();
  });

if ('serviceWorker' in navigator) {
  const registerSw = () => {
    navigator.serviceWorker.register('/sw.js').catch(() => {
      // Safely ignore registration errors so UI is never blocked.
    });
  };
  if (document.readyState === 'complete') {
    registerSw();
  } else {
    window.addEventListener('load', registerSw, { once: true });
  }
}
