export const PALETTE = [
  "#38bdf8",
  "#a855f7",
  "#f59e0b",
  "#22c55e",
  "#f43f5e",
  "#6366f1",
  "#64748b",
];

export const PREFS_KEY = "agy_dashboard_prefs_v1";
export const DEFAULT_USD_TO_HKD = 7.78;

export const DATA_PAGES = [
  "token",
  "vertex",
  "aistudio",
  "codex",
  "deepseek",
  "colab",
  "projects",
];

export function loadPrefs() {
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch (_) {
    return {};
  }
}

export function parseHashPage() {
  if (window.location.hash === "#colab") return "colab";
  if (window.location.hash === "#vertex") return "vertex";
  if (window.location.hash === "#aistudio") return "aistudio";
  if (window.location.hash === "#codex") return "codex";
  if (window.location.hash === "#deepseek") return "deepseek";
  if (window.location.hash === "#projects") return "projects";
  if (window.location.hash === "#review") return "review";
  if (window.location.hash === "#mcp-bridge") return "mcp-bridge";
  if (window.location.hash === "#fingerprint") return "fingerprint";
  return "token";
}

const initialPage = parseHashPage();
const savedPrefs = loadPrefs();
const validWindows = new Set(["1h", "5h", "24h", "7d", "all"]);
const validMetrics = new Set(["weighted", "billable", "gross"]);
const validRefresh = new Set([5000, 15000, 30000, 0]);
const initialNotify =
  Boolean(savedPrefs.notifyEnabled) &&
  typeof Notification !== "undefined" &&
  Notification.permission === "granted";

export const state = {
  page: initialPage,
  window: validWindows.has(savedPrefs.window) ? savedPrefs.window : "5h",
  metric: validMetrics.has(savedPrefs.metric) ? savedPrefs.metric : "weighted",
  filter: "all", // all | active | subagents | bloated | gpu
  vtxFilter: "all", // all | active | subagents | bloated | gpu
  aisFilter: "all", // all | active | subagents | bloated | gpu
  cdxFilter: "all", // all | active | subagents | bloated | archived
  dshFilter: "all", // all | active | subagents | archived
  sharePool: "total", // total | gemini | claude
  vtxSharePool: "total", // total | gemini | claude
  aisBillingTier: savedPrefs.aisBillingTier === "free" ? "free" : "paid",
  search: "",
  vtxSearch: "",
  aisSearch: "",
  cdxSearch: "",
  dshSearch: "",
  colabJobFilter: "all", // all | live | hold | ended
  colabJobScope: savedPrefs.colabJobScope === "all" ? "all" : "window", // window | all
  colabJobSearch: "",
  colabHistFilter: "all",
  colabHistScope: savedPrefs.colabHistScope === "all" ? "all" : "window", // window | all
  colabHideZero: savedPrefs.colabHideZero !== false,
  colabHistSearch: "",
  projFilter: "all", // all | cross | active | gpu
  projSearch: "",
  projSortBy: "share",
  projSortDesc: true,
  sortBy: "share",
  sortDesc: true,
  vtxSortBy: "share",
  vtxSortDesc: true,
  aisSortBy: "share",
  aisSortDesc: true,
  cdxSortBy: "share",
  cdxSortDesc: true,
  dshSortBy: "share",
  dshSortDesc: true,
  expandedIds: new Set(),
  vtxExpandedIds: new Set(),
  aisExpandedIds: new Set(),
  cdxExpandedIds: new Set(),
  dshExpandedIds: new Set(),
  projExpandedKeys: new Set(),
  colabExpandedJobIds: new Set(),
  revRange: "all",
  revCwd: "all",
  revStatus: "all",
  revSearch: "",
  revAgent: "",
  revIncludeSubagents: false,
  revExpandedIds: new Set(),
  revLoadingIds: new Set(),
  revSessionCache: {},
  revData: null,
  revHookHelpOpen: false,
  revSearchTimer: null,
  revLastRenderSig: "",
  revCwdSelectSig: "",
  revAgentSelectSig: "",
  revTurnDesc: Boolean(savedPrefs.revTurnDesc),
  revSessionOrder: savedPrefs.revSessionOrder === "asc" ? "asc" : "desc",
  revActiveSid: "",
  revFloatSelectSig: "",
  revScrollRafPending: false,
  revTurnLookup: {},
  revHitLookup: {},
  revTooltipHideTimer: null,
  dirtyPages: new Set(),
  lastStatsFetchAt: 0,
  revAbort: null,
  revReqSeq: 0,
  revDetailAborts: {},
  pairModalOpener: null,
  approvalOsNotify: false,
  dismissedApprovalKeys: new Set(),
  notifiedApprovalKeys: new Set(),
  rcRefreshing: false,
  rcBusy: false,
  rcBusyAction: "",
  rcCfgBusy: false,
  rcOptsInitialized: false,
  rcPopoverOpen: false,
  rcMessage: "",
  rcMessageIsErr: false,
  rcMessageUntil: 0,
  rcLastData: null,
  fbRefreshing: false,
  fbBusy: false,
  fbBusyAction: "",
  fbPopoverOpen: false,
  fbMessage: "",
  fbMessageIsErr: false,
  fbMessageUntil: 0,
  fbLastData: null,
  awayRefreshing: false,
  awayBusy: false,
  awayBusyAction: "",
  awayCfgBusy: false,
  awayPopoverOpen: false,
  awayMessage: "",
  awayMessageIsErr: false,
  awayMessageUntil: 0,
  awayLastData: null,
  refreshMs: validRefresh.has(Number(savedPrefs.refreshMs))
    ? Number(savedPrefs.refreshMs)
    : 5000,
  notifyEnabled: initialNotify,
  lastNotifiedAt: {},
  timer: null,
  sse: null,
  sseStatsTimer: null,
  sseReviewTimer: null,
  data: null,
};

// Late-bound root actions registered in main.js to keep module imports acyclic.
export const actions = {};

export function savePrefs() {
  try {
    localStorage.setItem(
      PREFS_KEY,
      JSON.stringify({
        window: state.window,
        metric: state.metric,
        refreshMs: state.refreshMs,
        colabJobScope: state.colabJobScope,
        colabHistScope: state.colabHistScope,
        colabHideZero: state.colabHideZero,
        notifyEnabled: state.notifyEnabled,
        aisBillingTier: state.aisBillingTier,
        revTurnDesc: state.revTurnDesc,
        revSessionOrder: state.revSessionOrder,
      })
    );
  } catch (_) {
    // ignore storage quota errors
  }
}
