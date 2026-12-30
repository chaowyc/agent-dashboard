import { actions, parseHashPage, savePrefs, state } from "./state.js";
import { bindCopyButtons, debounce, hideChartTooltip } from "./utils.js";
import { closeEventSource, fetchStats, scheduleRefresh } from "./api.js";
import { onVisibilityChange as bridgeVisibility } from "./mcp_bridge.js";
import { onVisibilityChange as fingerprintVisibility } from "./fingerprint.js";
import {
  closeMobilePairModal,
  fetchAwayMode,
  fetchFeishuBridge,
  fetchRemoteControl,
  loadMobilePairingModal,
  maybeFireNotifications,
  renderAwayMode,
  renderFeishuBridge,
  renderRemoteControl,
  syncControlsFromPrefs,
  toggleApprovalOsNotify,
  toggleFeishuBridge,
  toggleRemoteControl,
  triggerAwayMode,
  updateAwayConfig,
  updateNotifyButton,
  updateRemoteControlConfig,
  updateReviewOsNotifyButton,
} from "./controls.js";
import { renderColabHistoryTable, renderColabLifecycle } from "./colab.js";
import { renderProjects } from "./projects.js";
import {
  renderAIStudioTable,
  renderCodexTable,
  renderDeepSeekTable,
  renderThreadsTable,
  renderVertexTable,
} from "./channels.js";
import {
  collapseAllReviewSessions,
  collapseReviewSessionAndReturn,
  fetchReview,
  getActiveExpandedReviewInfo,
  hideRevNodeTooltip,
  jumpToReviewSession,
  renderReview,
  scrollToReviewCardBottom,
  scrollToReviewCardHeader,
  scrollToReviewElement,
  toggleReviewModeB,
  toggleReviewTurnOrder,
  updateReviewFloatNav,
} from "./review.js";
import {
  jumpToThreadOnTokenPage,
  renderActiveChart,
  renderAll,
  switchPage,
} from "./router.js";

// Wire acyclic late-bound actions used by lower modules before initial boot.
Object.assign(actions, {
  fetchStats,
  fetchReview,
  renderAll,
  switchPage,
  syncControlsFromPrefs,
  jumpToReviewSession,
  jumpToThreadOnTokenPage,
  updateReviewOsNotifyButton,
});

function bindSortHeaders(selector, datasetKey, sortByKey, sortDescKey, nonDescCols, onSort) {
  const nonDesc = new Set(nonDescCols);
  document.querySelectorAll(selector).forEach((th) => {
    th.addEventListener("click", () => {
      const col = th.dataset[datasetKey];
      if (state[sortByKey] === col) {
        state[sortDescKey] = !state[sortDescKey];
      } else {
        state[sortByKey] = col;
        state[sortDescKey] = !nonDesc.has(col);
      }
      document.querySelectorAll(selector).forEach((el) => {
        el.classList.remove("active-sort", "desc", "asc");
        el.textContent = el.textContent.replace(/[↓↑]\s*$/, "").trim();
      });
      th.classList.add("active-sort", state[sortDescKey] ? "desc" : "asc");
      th.textContent = `${th.textContent} ${state[sortDescKey] ? "↓" : "↑"}`;
      onSort();
    });
  });
}

function bindFilterPills(selector, datasetKey, stateKey, onSelect) {
  document.querySelectorAll(selector).forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(selector).forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state[stateKey] = btn.dataset[datasetKey];
      onSelect();
    });
  });
}

// Bind Page Navigation Tabs & URL Hash
document.querySelectorAll("#page-nav .page-tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    switchPage(btn.dataset.page, true);
  });
});

window.addEventListener("hashchange", () => {
  const nextP = parseHashPage();
  if (nextP !== state.page) {
    switchPage(nextP, false);
  }
});

// Bind Topbar Window & Metric Controls
document.querySelectorAll("#window-tabs .seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#window-tabs .seg-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.window = btn.dataset.win;
    savePrefs();
    fetchStats(false);
  });
});

document.querySelectorAll("#metric-tabs .seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#metric-tabs .seg-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.metric = btn.dataset.metric;
    savePrefs();
    renderAll();
  });
});

document.getElementById("refresh-interval").addEventListener("change", (ev) => {
  state.refreshMs = Number(ev.target.value);
  savePrefs();
  scheduleRefresh();
});

document.getElementById("btn-refresh-quota").addEventListener("click", () => {
  fetchStats(true);
});

// Filter Pill Bars & Search Inputs Across Channel Pages
bindFilterPills("#filter-pills .pill", "filter", "filter", () => {
  if (state.data) renderThreadsTable(state.data.threads, state.data.generated_at);
});

document.getElementById("share-pool-mode").addEventListener("change", (ev) => {
  state.sharePool = ev.target.value;
  if (state.data) renderThreadsTable(state.data.threads, state.data.generated_at);
});

const debouncedRenderThreads = debounce(() => {
  if (state.data) renderThreadsTable(state.data.threads, state.data.generated_at);
}, 180);

document.getElementById("search-input").addEventListener("input", (ev) => {
  state.search = ev.target.value;
  debouncedRenderThreads();
});

bindFilterPills("#vtx-filter-pills .pill", "vtxFilter", "vtxFilter", () => {
  if (state.data && state.data.vertex) {
    renderVertexTable(state.data.vertex.threads || [], state.data.generated_at);
  }
});

document.getElementById("vtx-share-pool-mode").addEventListener("change", (ev) => {
  state.vtxSharePool = ev.target.value;
  if (state.data && state.data.vertex) {
    renderVertexTable(state.data.vertex.threads || [], state.data.generated_at);
  }
});

const debouncedRenderVtx = debounce(() => {
  if (state.data && state.data.vertex) {
    renderVertexTable(state.data.vertex.threads || [], state.data.generated_at);
  }
}, 180);

document.getElementById("vtx-search-input").addEventListener("input", (ev) => {
  state.vtxSearch = ev.target.value;
  debouncedRenderVtx();
});

bindFilterPills("#colab-job-filter-pills .pill", "jobFilter", "colabJobFilter", () => {
  if (state.data && state.data.colab) {
    renderColabLifecycle(state.data.colab, state.data.generated_at, state.data.window);
  }
});

document.querySelectorAll("#colab-job-scope-pills .pill").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.colabJobScope = btn.dataset.jobScope === "all" ? "all" : "window";
    savePrefs();
    if (state.data && state.data.colab) {
      renderColabLifecycle(state.data.colab, state.data.generated_at, state.data.window);
    } else {
      syncControlsFromPrefs();
    }
  });
});

const debouncedRenderColabLifecycle = debounce(() => {
  if (state.data && state.data.colab) {
    renderColabLifecycle(state.data.colab, state.data.generated_at, state.data.window);
  }
}, 180);

document.getElementById("colab-job-search")?.addEventListener("input", (ev) => {
  state.colabJobSearch = ev.target.value;
  debouncedRenderColabLifecycle();
});

bindFilterPills("#colab-hist-filter-pills .pill", "colabFilter", "colabHistFilter", () => {
  if (state.data && state.data.colab) {
    renderColabHistoryTable(state.data.colab, state.data.generated_at, state.data.window);
  }
});

document.querySelectorAll("#colab-hist-scope-pills .pill").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.colabHistScope = btn.dataset.histScope === "all" ? "all" : "window";
    savePrefs();
    if (state.data && state.data.colab) {
      renderColabHistoryTable(state.data.colab, state.data.generated_at, state.data.window);
    } else {
      syncControlsFromPrefs();
    }
  });
});

document.getElementById("btn-colab-hide-zero")?.addEventListener("click", () => {
  state.colabHideZero = !state.colabHideZero;
  savePrefs();
  if (state.data && state.data.colab) {
    renderColabHistoryTable(state.data.colab, state.data.generated_at, state.data.window);
  } else {
    syncControlsFromPrefs();
  }
});

const debouncedRenderColabHistory = debounce(() => {
  if (state.data && state.data.colab) {
    renderColabHistoryTable(state.data.colab, state.data.generated_at, state.data.window);
  }
}, 180);

document.getElementById("colab-hist-search").addEventListener("input", (ev) => {
  state.colabHistSearch = ev.target.value;
  debouncedRenderColabHistory();
});

bindFilterPills("#proj-filter-pills .pill", "projFilter", "projFilter", () => {
  if (state.data) renderProjects(state.data);
});

const debouncedRenderProjects = debounce(() => {
  if (state.data) renderProjects(state.data);
}, 180);

document.getElementById("proj-search-input")?.addEventListener("input", (ev) => {
  state.projSearch = ev.target.value;
  debouncedRenderProjects();
});

document.querySelectorAll("#ais-tier-toggle .seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const nextTier = btn.dataset.aisTier === "free" ? "free" : "paid";
    if (state.aisBillingTier === nextTier) return;
    state.aisBillingTier = nextTier;
    savePrefs();
    syncControlsFromPrefs();
    if (state.data) renderAll();
  });
});

bindFilterPills("#ais-filter-pills .pill", "aisFilter", "aisFilter", () => {
  if (state.data && state.data.aistudio) {
    renderAIStudioTable(state.data.aistudio.threads || [], state.data.generated_at);
  }
});

const debouncedRenderAis = debounce(() => {
  if (state.data && state.data.aistudio) {
    renderAIStudioTable(state.data.aistudio.threads || [], state.data.generated_at);
  }
}, 180);

document.getElementById("ais-search-input")?.addEventListener("input", (ev) => {
  state.aisSearch = ev.target.value;
  debouncedRenderAis();
});

bindFilterPills("#cdx-filter-pills .pill", "cdxFilter", "cdxFilter", () => {
  if (state.data && state.data.codex) {
    renderCodexTable(state.data.codex.threads || [], state.data.generated_at);
  }
});

const debouncedRenderCdx = debounce(() => {
  if (state.data && state.data.codex) {
    renderCodexTable(state.data.codex.threads || [], state.data.generated_at);
  }
}, 180);

document.getElementById("cdx-search-input")?.addEventListener("input", (ev) => {
  state.cdxSearch = ev.target.value;
  debouncedRenderCdx();
});

bindFilterPills("#dsh-filter-pills .pill", "dshFilter", "dshFilter", () => {
  if (state.data && state.data.deepseek) {
    renderDeepSeekTable(state.data.deepseek.threads || [], state.data.generated_at);
  }
});

const debouncedRenderDsh = debounce(() => {
  if (state.data && state.data.deepseek) {
    renderDeepSeekTable(state.data.deepseek.threads || [], state.data.generated_at);
  }
}, 180);

document.getElementById("dsh-search-input")?.addEventListener("input", (ev) => {
  state.dshSearch = ev.target.value;
  debouncedRenderDsh();
});

// Sortable Table Headers Across Channels & Projects
bindSortHeaders(
  ".threads-table th[data-sort]",
  "sort",
  "sortBy",
  "sortDesc",
  ["title", "workspace"],
  () => {
    if (state.data) renderThreadsTable(state.data.threads, state.data.generated_at);
  }
);

bindSortHeaders(
  "#vtx-threads-table th[data-vtx-sort]",
  "vtxSort",
  "vtxSortBy",
  "vtxSortDesc",
  ["title", "workspace"],
  () => {
    if (state.data && state.data.vertex) {
      renderVertexTable(state.data.vertex.threads || [], state.data.generated_at);
    }
  }
);

bindSortHeaders(
  "#ais-threads-table th[data-ais-sort]",
  "aisSort",
  "aisSortBy",
  "aisSortDesc",
  ["title", "workspace"],
  () => {
    if (state.data && state.data.aistudio) {
      renderAIStudioTable(state.data.aistudio.threads || [], state.data.generated_at);
    }
  }
);

bindSortHeaders(
  "#cdx-threads-table th[data-cdx-sort]",
  "cdxSort",
  "cdxSortBy",
  "cdxSortDesc",
  ["title", "workspace"],
  () => {
    if (state.data && state.data.codex) {
      renderCodexTable(state.data.codex.threads || [], state.data.generated_at);
    }
  }
);

bindSortHeaders(
  "#dsh-threads-table th[data-dsh-sort]",
  "dshSort",
  "dshSortBy",
  "dshSortDesc",
  ["title", "workspace"],
  () => {
    if (state.data && state.data.deepseek) {
      renderDeepSeekTable(state.data.deepseek.threads || [], state.data.generated_at);
    }
  }
);

bindSortHeaders(
  "#proj-table th[data-proj-sort]",
  "projSort",
  "projSortBy",
  "projSortDesc",
  ["workspace"],
  () => {
    if (state.data) renderProjects(state.data);
  }
);

// Header Popovers: Away Mode, Remote Control & Feishu Bridge
document.getElementById("btn-away-toggle")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  const act = ev.currentTarget?.dataset?.awayAction || "";
  triggerAwayMode(act);
});

document.getElementById("btn-away-detail")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  state.awayPopoverOpen = !state.awayPopoverOpen;
  if (state.awayPopoverOpen) {
    if (state.rcPopoverOpen) {
      state.rcPopoverOpen = false;
      renderRemoteControl();
    }
    if (state.fbPopoverOpen) {
      state.fbPopoverOpen = false;
      renderFeishuBridge();
    }
  }
  renderAwayMode();
  if (state.awayPopoverOpen) {
    fetchAwayMode(true);
  }
});

document.getElementById("btn-away-pop-toggle")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  const act = ev.currentTarget?.dataset?.awayAction || "";
  triggerAwayMode(act);
});

document.getElementById("btn-away-pop-check")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  triggerAwayMode("check");
});

document.getElementById("btn-away-refresh")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  fetchAwayMode(true);
});

document.getElementById("btn-away-pop-close")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  state.awayPopoverOpen = false;
  renderAwayMode();
});

document.getElementById("away-opt-strong-notify")?.addEventListener("change", (ev) => {
  ev.stopPropagation();
  updateAwayConfig({ strong_approval_notify: Boolean(ev.currentTarget.checked) });
});

document.getElementById("away-opt-repeat-sec")?.addEventListener("change", (ev) => {
  ev.stopPropagation();
  updateAwayConfig({ approval_repeat_sec: Number(ev.currentTarget.value || 120) });
});

document.getElementById("away-opt-auto-heal")?.addEventListener("change", (ev) => {
  ev.stopPropagation();
  const on = Boolean(ev.currentTarget.checked);
  updateAwayConfig({ auto_heal_remote: on, auto_heal_feishu: on });
});

document.getElementById("btn-rc-detail")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  state.rcPopoverOpen = !state.rcPopoverOpen;
  if (state.rcPopoverOpen) {
    if (state.fbPopoverOpen) {
      state.fbPopoverOpen = false;
      renderFeishuBridge();
    }
    if (state.awayPopoverOpen) {
      state.awayPopoverOpen = false;
      renderAwayMode();
    }
  }
  renderRemoteControl();
  if (state.rcPopoverOpen && !state.rcLastData) {
    fetchRemoteControl(true);
  }
});

document.getElementById("btn-rc-toggle")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  const act = ev.currentTarget?.dataset?.rcAction || "";
  toggleRemoteControl(act);
});

document.getElementById("btn-rc-pop-toggle")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  const act = ev.currentTarget?.dataset?.rcAction || "";
  toggleRemoteControl(act);
});

document.getElementById("btn-rc-pop-restart")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  toggleRemoteControl("restart");
});

document.getElementById("btn-rc-pop-reset-breaker")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  toggleRemoteControl("reset_breaker");
});

document.getElementById("btn-rc-pop-stop")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  toggleRemoteControl("stop");
});

document.getElementById("rc-opt-autoreconnect")?.addEventListener("change", (ev) => {
  ev.stopPropagation();
  updateRemoteControlConfig({ auto_reconnect_enabled: Boolean(ev.currentTarget.checked) });
});

document.getElementById("rc-opt-feishu-notify")?.addEventListener("change", (ev) => {
  ev.stopPropagation();
  updateRemoteControlConfig({ feishu_notify_enabled: Boolean(ev.currentTarget.checked) });
});

document.getElementById("rc-opt-session")?.addEventListener("change", (ev) => {
  ev.stopPropagation();
  ev.currentTarget.dataset.dirty = "1";
});

document.getElementById("rc-opt-name")?.addEventListener("input", (ev) => {
  ev.stopPropagation();
  ev.currentTarget.dataset.dirty = "1";
});

document.getElementById("btn-rc-refresh")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  fetchRemoteControl(true);
});

document.getElementById("btn-rc-pop-close")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  state.rcPopoverOpen = false;
  renderRemoteControl();
});

document.getElementById("btn-fb-detail")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  state.fbPopoverOpen = !state.fbPopoverOpen;
  if (state.fbPopoverOpen) {
    if (state.rcPopoverOpen) {
      state.rcPopoverOpen = false;
      renderRemoteControl();
    }
    if (state.awayPopoverOpen) {
      state.awayPopoverOpen = false;
      renderAwayMode();
    }
  }
  renderFeishuBridge();
  if (state.fbPopoverOpen && !state.fbLastData) {
    fetchFeishuBridge(true);
  }
});

document.getElementById("btn-fb-toggle")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  const act = ev.currentTarget?.dataset?.fbAction || "";
  toggleFeishuBridge(act);
});

document.getElementById("btn-fb-pop-toggle")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  const act = ev.currentTarget?.dataset?.fbAction || "";
  toggleFeishuBridge(act);
});

document.getElementById("btn-fb-pop-restart")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  toggleFeishuBridge("restart");
});

document.getElementById("btn-fb-refresh")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  fetchFeishuBridge(true);
});

document.getElementById("btn-fb-pop-close")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  state.fbPopoverOpen = false;
  renderFeishuBridge();
});

document.addEventListener("click", (ev) => {
  if (state.awayPopoverOpen) {
    const awayWidget = document.getElementById("away-header-widget");
    if (awayWidget && !awayWidget.contains(ev.target)) {
      state.awayPopoverOpen = false;
      renderAwayMode();
    }
  }
  if (state.rcPopoverOpen) {
    const widget = document.getElementById("rc-header-widget");
    if (widget && !widget.contains(ev.target)) {
      state.rcPopoverOpen = false;
      renderRemoteControl();
    }
  }
  if (state.fbPopoverOpen) {
    const fbWidget = document.getElementById("fb-header-widget");
    if (fbWidget && !fbWidget.contains(ev.target)) {
      state.fbPopoverOpen = false;
      renderFeishuBridge();
    }
  }
});

document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") {
    if (state.awayPopoverOpen) {
      state.awayPopoverOpen = false;
      renderAwayMode();
    }
    if (state.rcPopoverOpen) {
      state.rcPopoverOpen = false;
      renderRemoteControl();
    }
    if (state.fbPopoverOpen) {
      state.fbPopoverOpen = false;
      renderFeishuBridge();
    }
    const pairModal = document.getElementById("mobile-pair-modal");
    if (pairModal && !pairModal.hidden) {
      closeMobilePairModal();
    }
  }
});

// Mobile Pairing Modal & Desktop Notification Toggle
document.getElementById("btn-mobile-pair")?.addEventListener("click", () => {
  const modal = document.getElementById("mobile-pair-modal");
  if (!modal) return;
  state.pairModalOpener = document.activeElement;
  modal.hidden = false;
  loadMobilePairingModal(false);
  document.getElementById("btn-pair-close")?.focus();
});

document.getElementById("btn-pair-close")?.addEventListener("click", () => {
  closeMobilePairModal();
});

document.getElementById("mobile-pair-modal")?.addEventListener("click", (ev) => {
  if (ev.target && ev.target.id === "mobile-pair-modal") {
    closeMobilePairModal();
  }
});

document.getElementById("btn-pair-refresh")?.addEventListener("click", () => {
  loadMobilePairingModal(false);
});

document.getElementById("btn-pair-rotate")?.addEventListener("click", () => {
  if (!confirm("确认轮换 Bearer Token？已配对的手机设备将需要重新扫码连接。")) return;
  loadMobilePairingModal(true);
});

document.getElementById("btn-notify-toggle")?.addEventListener("click", async () => {
  if (typeof Notification === "undefined") return;
  if (!state.notifyEnabled) {
    let perm = Notification.permission;
    if (perm === "default") {
      try {
        perm = await Notification.requestPermission();
      } catch (_) {
        perm = "denied";
      }
    }
    if (perm === "granted") {
      state.notifyEnabled = true;
      savePrefs();
      updateNotifyButton();
      if (state.data) maybeFireNotifications(state.data);
    } else {
      state.notifyEnabled = false;
      savePrefs();
      updateNotifyButton();
      alert("浏览器未授予桌面通知权限，请在浏览器网站设置中允许通知。");
    }
  } else {
    state.notifyEnabled = false;
    savePrefs();
    updateNotifyButton();
  }
});

// Page 8: Conversation Review Bindings
document.getElementById("btn-rev-refresh")?.addEventListener("click", () => {
  fetchReview(true);
});

document.getElementById("btn-rev-os-notify")?.addEventListener("click", () => {
  toggleApprovalOsNotify();
});

document.getElementById("btn-rev-mode-toggle")?.addEventListener("click", () => {
  toggleReviewModeB();
});

document.getElementById("btn-rev-hook-help")?.addEventListener("click", () => {
  state.revHookHelpOpen = !state.revHookHelpOpen;
  state.revLastRenderSig = "";
  renderReview();
});

bindCopyButtons(document, ".copy-rev-cmd");

document.getElementById("rev-cwd-select")?.addEventListener("change", (ev) => {
  state.revCwd = ev.target.value || "all";
  fetchReview(false);
});

document.getElementById("rev-agent-select")?.addEventListener("change", (ev) => {
  const val = ev.target.value || "";
  state.revAgent = val;
  state.revIncludeSubagents = val !== "" && val !== "__main__";
  fetchReview(false);
});

document.querySelectorAll("#rev-range-pills .pill").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.revRange = btn.dataset.revRange || "all";
    fetchReview(false);
  });
});

document.querySelectorAll("#rev-status-pills .pill").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.revStatus = btn.dataset.revStatus || "all";
    fetchReview(false);
  });
});

document.getElementById("btn-rev-subagents")?.addEventListener("click", () => {
  state.revIncludeSubagents = !state.revIncludeSubagents;
  state.revAgent = state.revIncludeSubagents ? "__all__" : "";
  fetchReview(false);
});

document.getElementById("rev-search-input")?.addEventListener("input", (ev) => {
  state.revSearch = ev.target.value || "";
  if (state.revSearchTimer) clearTimeout(state.revSearchTimer);
  state.revSearchTimer = setTimeout(() => {
    fetchReview(false);
  }, 220);
});

document.getElementById("btn-rev-session-order")?.addEventListener("click", () => {
  state.revSessionOrder = state.revSessionOrder === "asc" ? "desc" : "asc";
  savePrefs();
  fetchReview(false);
});

document.getElementById("btn-rev-turn-order")?.addEventListener("click", () => {
  toggleReviewTurnOrder();
});

document.getElementById("btn-rev-collapse-all")?.addEventListener("click", () => {
  collapseAllReviewSessions();
});

document.getElementById("btn-rev-nav-card-top")?.addEventListener("click", () => {
  const info = getActiveExpandedReviewInfo();
  if (info) scrollToReviewCardHeader(info.sid, false);
});

document.getElementById("btn-rev-nav-card-bottom")?.addEventListener("click", () => {
  const info = getActiveExpandedReviewInfo();
  if (info) scrollToReviewCardBottom(info.sid);
});

document.getElementById("btn-rev-nav-prev")?.addEventListener("click", () => {
  const info = getActiveExpandedReviewInfo();
  if (!info || info.turnEls.length === 0) return;
  const prevIdx = Math.max(0, info.activeIdx - 1);
  scrollToReviewElement(info.turnEls[prevIdx], 66);
});

document.getElementById("btn-rev-nav-next")?.addEventListener("click", () => {
  const info = getActiveExpandedReviewInfo();
  if (!info || info.turnEls.length === 0) return;
  const nextIdx = Math.min(info.turnEls.length - 1, info.activeIdx + 1);
  scrollToReviewElement(info.turnEls[nextIdx], 66);
});

document.getElementById("rev-float-turn-select")?.addEventListener("change", (ev) => {
  const info = getActiveExpandedReviewInfo();
  const targetNum = String(ev.target.value || "");
  if (!info || !targetNum) return;
  const matchEl = info.turnEls.find((el) => String(el.dataset.turnIndex || "") === targetNum);
  if (matchEl) scrollToReviewElement(matchEl, 66);
});

document.getElementById("btn-rev-nav-order")?.addEventListener("click", () => {
  toggleReviewTurnOrder();
});

document.getElementById("btn-rev-nav-collapse")?.addEventListener("click", () => {
  const info = getActiveExpandedReviewInfo();
  if (info) collapseReviewSessionAndReturn(info.sid);
});

document.getElementById("btn-rev-nav-page-top")?.addEventListener("click", () => {
  window.scrollTo({ top: 0, behavior: "smooth" });
});

// Window & Document Lifecycle Handlers
document.addEventListener("visibilitychange", () => {
  scheduleRefresh();
  if (state.page === "mcp-bridge") bridgeVisibility();
  if (state.page === "fingerprint") fingerprintVisibility();
  if (!document.hidden && state.refreshMs > 0) {
    const staleMs = Math.min(state.refreshMs, 5000);
    if (Date.now() - state.lastStatsFetchAt >= staleMs) {
      fetchStats(false);
      if (state.page === "review") {
        fetchReview(false);
      }
    }
  }
});

window.addEventListener(
  "scroll",
  () => {
    hideChartTooltip();
    hideRevNodeTooltip();
    if (state.page !== "review" || state.revScrollRafPending) return;
    state.revScrollRafPending = true;
    requestAnimationFrame(() => {
      state.revScrollRafPending = false;
      updateReviewFloatNav();
    });
  },
  { passive: true }
);

window.addEventListener("resize", () => {
  renderActiveChart();
});

window.addEventListener("beforeunload", closeEventSource);
window.addEventListener("pagehide", closeEventSource);

// Initial boot
syncControlsFromPrefs();
switchPage(state.page, false);
fetchStats(false);
scheduleRefresh();
