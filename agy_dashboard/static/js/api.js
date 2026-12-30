import { state, actions } from "./state.js";
import { refresh as refreshBridge } from "./mcp_bridge.js";
import { refresh as refreshFingerprint } from "./fingerprint.js";

let currentRequest = null;

function showRefreshStatus(label) {
  const previous = state.data;
  const stamp = previous && new Date(previous.generated_at * 1000).toLocaleTimeString("zh-CN", { hour12: false });
  document.getElementById("stats-refresh-status").textContent = previous
    ? `${label} · 当前显示 ${previous.window} 快照 ${stamp}` : label;
}

export function fetchStats(refreshQuota = false) {
  if (currentRequest?.window === state.window) {
    if (refreshQuota && !currentRequest.quota) currentRequest.queueQuota = true;
    return currentRequest.promise;
  }
  if (currentRequest) currentRequest.ctrl.abort();
  const request = { window: state.window, quota: refreshQuota, ctrl: new AbortController(), queueQuota: false };
  currentRequest = request;
  state.lastStatsFetchAt = Date.now();
  showRefreshStatus(`正在刷新 ${request.window}`);
  request.promise = loadStats(request);
  return request.promise;
}

async function loadStats(request) {
  const { ctrl } = request;
  let timedOut = false;
  const timeoutId = setTimeout(() => {
    timedOut = true;
    try {
      ctrl.abort();
    } catch (_) {
      // ignore
    }
  }, 15000);

  const q = new URLSearchParams({
    window: request.window,
    refresh_quota: request.quota ? "1" : "0",
  });
  try {
    const resp = await fetch(`/api/stats?${q.toString()}`, { signal: ctrl.signal });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const payload = await resp.json();
    if (request !== currentRequest) return;
    state.data = payload;
    actions.renderAll();
    showRefreshStatus("刷新成功");
  } catch (err) {
    if (request !== currentRequest) return;
    showRefreshStatus(timedOut ? "读取超时 (>15s)" : `读取失败：${err.message}`);
  } finally {
    clearTimeout(timeoutId);
    if (currentRequest === request) {
      currentRequest = null;
      if (request.queueQuota) return fetchStats(true);
    }
  }
}

export function closeEventSource() {
  if (state.sseStatsTimer) {
    clearTimeout(state.sseStatsTimer);
    state.sseStatsTimer = null;
  }
  if (state.sseReviewTimer) {
    clearTimeout(state.sseReviewTimer);
    state.sseReviewTimer = null;
  }
  if (state.sse) {
    try {
      state.sse.close();
    } catch (_) {
      // ignore close error
    }
    state.sse = null;
  }
}

export function queueSseStatsRefresh() {
  if (document.hidden) return;
  if (state.sseStatsTimer) clearTimeout(state.sseStatsTimer);
  state.sseStatsTimer = setTimeout(() => {
    state.sseStatsTimer = null;
    if (!document.hidden) fetchStats(false);
  }, 180);
}

export function queueSseReviewRefresh() {
  if (document.hidden || state.page !== "review") return;
  if (state.sseReviewTimer) clearTimeout(state.sseReviewTimer);
  state.sseReviewTimer = setTimeout(() => {
    state.sseReviewTimer = null;
    if (!document.hidden && state.page === "review") actions.fetchReview(false);
  }, 180);
}

export function connectEventSource() {
  if (typeof EventSource !== "function" || state.refreshMs <= 0 || document.hidden) {
    closeEventSource();
    return;
  }
  if (state.sse && state.sse.readyState !== 2) {
    return;
  }
  closeEventSource();
  try {
    const es = new EventSource("/api/events");
    es.addEventListener("approvals.changed", () => {
      queueSseStatsRefresh();
      queueSseReviewRefresh();
    });
    es.addEventListener("control.changed", () => {
      queueSseStatsRefresh();
    });
    es.addEventListener("session.action", () => {
      queueSseStatsRefresh();
    });
    es.addEventListener("review.hook", () => {
      queueSseStatsRefresh();
      queueSseReviewRefresh();
    });
    es.addEventListener("review.changed", () => {
      queueSseReviewRefresh();
    });
    state.sse = es;
  } catch (_) {
    state.sse = null;
  }
}

export function scheduleRefresh() {
  if (state.timer) {
    clearInterval(state.timer);
    state.timer = null;
  }
  const pill = document.getElementById("live-pill");
  if (state.refreshMs > 0) {
    if (document.hidden) {
      closeEventSource();
      pill.classList.add("paused");
      pill.innerHTML = `<span class="pulse-dot"></span>PAUSED`;
      return;
    }
    pill.classList.remove("paused");
    pill.innerHTML = `<span class="pulse-dot"></span>LIVE · ${state.refreshMs / 1000}s`;
    connectEventSource();
    state.timer = setInterval(() => {
      if (document.hidden) return;
      fetchStats(false);
      if (state.page === "mcp-bridge") refreshBridge();
      if (state.page === "fingerprint") refreshFingerprint();
      if (state.page === "review") {
        actions.fetchReview(false);
      }
    }, state.refreshMs);
  } else {
    closeEventSource();
    pill.classList.add("paused");
    pill.innerHTML = `<span class="pulse-dot"></span>PAUSED`;
  }
}
