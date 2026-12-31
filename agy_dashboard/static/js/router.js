import { DATA_PAGES, state } from "./state.js";
import * as bridge from "./mcp_bridge.js";
import * as fingerprint from "./fingerprint.js";
import {
  fmtHkd,
  escHtml,
  fmtClockSec,
  hideChartTooltip,
  renderDiagnostics,
  renderModels,
  renderTimeline,
} from "./utils.js";
import {
  maybeFireNotifications,
  renderApprovalAlerts,
  renderAwayMode,
  renderFeishuBridge,
  renderRemoteControl,
} from "./controls.js";
import { renderCcuTimeline, renderColab } from "./colab.js";
import { renderProjects } from "./projects.js";
import {
  renderAIStudio,
  renderAIStudioTable,
  renderCodex,
  renderCodexTable,
  renderDeepSeek,
  renderDeepSeekTable,
  renderKpis,
  renderQuota,
  renderThreadsTable,
  renderVertex,
  renderVertexTable,
} from "./channels.js";
import { fetchReview, hideRevNodeTooltip, updateReviewFloatNav } from "./review.js";

const VALID_PAGES = new Set([
  "token",
  "vertex",
  "aistudio",
  "codex",
  "deepseek",
  "colab",
  "projects",
  "review",
  "mcp-bridge",
  "fingerprint",
]);

export function renderActiveChart() {
  if (!state.data) return;
  const page = state.page;
  if (page === "token") {
    renderTimeline(state.data.timeline, state.data.window);
  } else if (page === "vertex" && state.data.vertex) {
    renderTimeline(
      state.data.vertex.timeline,
      state.data.window,
      "vtx-timeline-chart",
      "vtx-timeline-legend"
    );
  } else if (page === "aistudio" && state.data.aistudio) {
    renderTimeline(
      state.data.aistudio.timeline,
      state.data.window,
      "ais-timeline-chart",
      "ais-timeline-legend"
    );
  } else if (page === "codex" && state.data.codex) {
    renderTimeline(
      state.data.codex.timeline,
      state.data.window,
      "cdx-timeline-chart",
      "cdx-timeline-legend"
    );
  } else if (page === "deepseek" && state.data.deepseek) {
    renderTimeline(
      state.data.deepseek.timeline,
      state.data.window,
      "dsh-timeline-chart",
      "dsh-timeline-legend"
    );
  } else if (page === "colab" && state.data.colab && state.data.colab.ccu) {
    renderCcuTimeline(state.data.colab.ccu.timeline || {}, state.data.window);
  }
}

export function renderActiveDataPage(page) {
  const d = state.data;
  if (!d) return;
  const allDiag = d.diagnostics || [];
  const tokenDiags = allDiag.filter(
    (x) => !String(x.kind || "").startsWith("colab_")
  );
  const colabDiags = allDiag.filter((x) =>
    String(x.kind || "").startsWith("colab_")
  );

  if (page === "token") {
    renderQuota(d.quota, d.generated_at);
    renderDiagnostics("diag-token-section", tokenDiags);
    renderKpis(d.summary, d.window);
    renderTimeline(d.timeline, d.window);
    renderModels(d.models, "model-list", true);
    renderThreadsTable(d.threads, d.generated_at);
  } else if (page === "vertex" && d.vertex) {
    renderVertex(d.vertex, d.generated_at, d.window);
  } else if (page === "aistudio" && d.aistudio) {
    renderAIStudio(d.aistudio, d.generated_at, d.window);
  } else if (page === "codex" && d.codex) {
    renderCodex(d.codex, d.generated_at, d.window);
  } else if (page === "deepseek" && d.deepseek) {
    renderDeepSeek(d.deepseek, d.generated_at, d.window);
  } else if (page === "colab") {
    renderDiagnostics("diag-colab-section", colabDiags);
    renderColab(d.colab, d.generated_at, d.window);
  } else if (page === "projects" && d.projects) {
    renderProjects(d);
  }
}

function renderActivity(activity) {
  const notes = {
    online: "主会话持有锁或已加载到 Codex daemon，不代表它正在工作。",
    workers: "AGY 依据执行状态与在线锁，Codex 依据 daemon（排除待审批、待输入），DeepSeek 依据会话锁与轮次事件。仅列已确认项。",
    commands: "仅统计本机 Codex daemon 管理的后台终端。AGY、DeepSeek、脱离终端的进程与远程作业未知。",
    approvals: "按会话去重，覆盖 AGY 工具确认和 Codex 等待审批，不含 DeepSeek。",
    recent: "Codex 近 180 秒或 DeepSeek 近 120 秒有日志写入，但未确认在线。",
  };
  for (const box of document.querySelectorAll("#activity-strip details")) {
    const key = box.dataset.activity;
    const rows = activity?.[key] || [];
    const partial = !activity || (key === "commands" ? !activity.codex_commands_complete
      : key !== "recent" && !activity.codex_threads_complete);
    box.querySelector("strong").textContent = partial ? (rows.length ? `≥${rows.length}` : "未知") : rows.length;
    box.querySelector("div").innerHTML = `<p>${notes[key]}${partial ? " 探测不完整。" : ""}</p>` + rows.map(row =>
      `<p><b>${escHtml(row.provider)} · ${escHtml(row.title)}</b><br>会话 ${escHtml(row.id)}${row.root_id !== row.id ? ` · 归属 ${escHtml(row.root_id)}` : ""}<br>${escHtml(row.event)} · ${row.at ? escHtml(fmtClockSec(row.at, true)) : "时间未知"}</p>`
    ).join("");
  }
}

export function renderAll() {
  const d = state.data;
  if (!d) return;

  renderActivity(d.activity);
  const gpuCnt = d.summary.active_colab_gpus || 0;
  const gpuRate = Number(d.summary.colab_burn_rate_hourly || 0);

  const vtxActiveCnt = Number(d.summary.vertex_active_count || 0);
  const aisActiveCnt = Number(d.summary.aistudio_active_count || 0);
  const cdxActiveCnt = Number(d.summary.codex_active_count || 0);
  const dshActiveCnt = Number(d.summary.deepseek_active_count || 0);
  document.getElementById("header-meta").textContent =
    `${gpuCnt} 台 Colab GPU (${gpuRate.toFixed(1)} CCU/h) · 采集耗时 ${d.elapsed_ms} ms`;

  // Update top-level tab badges
  const subTabEl = document.getElementById("tab-badge-token");
  subTabEl.textContent = `${d.summary.active_terminal_count} 活跃`;
  const subWinUsd = Number(d.summary.est_cost_usd || 0);
  const subAllUsd = Number(d.summary.all_est_cost_usd || 0);
  subTabEl.title = `订阅账号 Token API 等值参考：窗口 ~$${subWinUsd.toFixed(2)} (${fmtHkd(subWinUsd)}) · 累计 ~$${subAllUsd.toFixed(2)} (${fmtHkd(subAllUsd)})`;
  const vtxCalls = Number(d.summary.vertex_calls || 0);
  const vtxCost = Number(d.summary.vertex_est_cost_usd || 0);
  const vtxTabEl = document.getElementById("tab-badge-vertex");
  vtxTabEl.textContent =
    vtxActiveCnt > 0 || vtxCalls > 0
      ? `${vtxActiveCnt} 活跃 · $${vtxCost.toFixed(2)}`
      : "0 活跃";
  vtxTabEl.title = `当前窗口 Vertex AI 参考成本: $${vtxCost.toFixed(2)} (约合 ${fmtHkd(vtxCost)})`;

  const aisTabEl = document.getElementById("tab-badge-aistudio");
  if (aisTabEl) {
    const aisCalls = Number(d.summary.aistudio_calls || 0);
    const aisAllCalls = Number(d.summary.aistudio_all_calls || 0);
    const aisCost = Number(d.summary.aistudio_est_cost_usd || 0);
    const aisAllCost = Number(d.summary.aistudio_all_est_cost_usd || 0);
    const aisCfg = (d.aistudio && d.aistudio.config) || {};
    const aisStatus = aisCfg.status || "standby";
    const isFree = state.aisBillingTier === "free";
    if (aisActiveCnt > 0 || aisCalls > 0) {
      aisTabEl.textContent = isFree
        ? `${aisActiveCnt} 活跃 · $0`
        : `${aisActiveCnt} 活跃 · $${aisCost.toFixed(2)}`;
    } else if (aisAllCalls > 0) {
      aisTabEl.textContent = isFree
        ? "0 活跃 · $0"
        : `0 活跃 · 累$${aisAllCost.toFixed(2)}`;
    } else if (aisStatus === "ready") {
      aisTabEl.textContent = "已就绪";
    } else {
      aisTabEl.textContent = "待命";
    }
    aisTabEl.title = isFree
      ? `Google AI Studio (Free Tier 参考 $0 · 同量 Paid Tier 等值: 窗口 $${aisCost.toFixed(2)} / 累计 $${aisAllCost.toFixed(2)})`
      : `Google AI Studio (Paid Tier 参考费用: 窗口 $${aisCost.toFixed(2)} ≈${fmtHkd(aisCost)} · 累计 $${aisAllCost.toFixed(2)})`;
  }

  const cdxTabEl = document.getElementById("tab-badge-codex");
  if (cdxTabEl) {
    const cdxCost = Number(d.summary.codex_est_cost_usd || 0);
    const cdxAllCost = Number(d.summary.codex_all_est_cost_usd || 0);
    const cdxCalls = Number(d.summary.codex_calls || 0);
    const cq = (d.codex && d.codex.quota) || {};
    const cqBuckets = Array.isArray(cq.buckets) ? cq.buckets : [];
    const mainBuckets = cqBuckets.filter((b) => b && b.is_main_pool !== false);
    const poolBuckets = mainBuckets.length > 0 ? mainBuckets : cqBuckets;
    const freshBuckets = poolBuckets.filter(
      (b) => !b.is_stale_reset && b.remaining_percent != null && Number.isFinite(Number(b.remaining_percent))
    );
    if (cq.available && cq.is_official_provider !== false && freshBuckets.length > 0) {
      const minRem = freshBuckets.reduce(
        (acc, b) => Math.min(acc, Number(b.remaining_percent)),
        100
      );
      cdxTabEl.textContent = `${cdxActiveCnt} 活跃 · ${Math.round(minRem)}%`;
      cdxTabEl.title = `Codex ${cq.plan_label || "订阅"} 配额剩余 ${minRem.toFixed(1)}% · 窗口 API 等值 ~$${cdxCost.toFixed(2)} (${fmtHkd(cdxCost)}) · 累计 ~$${cdxAllCost.toFixed(2)}`;
    } else if (cq.available && cq.is_official_provider !== false && poolBuckets.some((b) => b.is_stale_reset)) {
      cdxTabEl.textContent = `${cdxActiveCnt} 活跃 · 待刷新`;
      cdxTabEl.title = `Codex ${cq.plan_label || "订阅"} 配额重置时间已过，待新调用同步余量 · 窗口 API 等值 ~$${cdxCost.toFixed(2)} (${fmtHkd(cdxCost)})`;
    } else if (cq.available && cq.is_official_provider !== false && cq.credits && cq.credits.unlimited) {
      cdxTabEl.textContent = `${cdxActiveCnt} 活跃 · ∞`;
      cdxTabEl.title = `Codex ${cq.plan_label || "订阅"} Unlimited Credits · 窗口 API 等值 ~$${cdxCost.toFixed(2)} (${fmtHkd(cdxCost)})`;
    } else {
      cdxTabEl.textContent =
        cdxActiveCnt > 0 || cdxCalls > 0
          ? `${cdxActiveCnt} 活跃 · $${cdxCost.toFixed(2)}`
          : "0 活跃";
      cdxTabEl.title = `Codex 本地会话 API 等值参考：窗口 ~$${cdxCost.toFixed(2)} (${fmtHkd(cdxCost)}) · 累计 ~$${cdxAllCost.toFixed(2)}`;
    }
  }

  const dshTabEl = document.getElementById("tab-badge-deepseek");
  if (dshTabEl) {
    const dshCny = Number(d.summary.deepseek_est_cost_cny || 0);
    const dshAllCny = Number(d.summary.deepseek_all_est_cost_cny || 0);
    const dshUsd = Number(d.summary.deepseek_est_cost_usd || 0);
    const dshCalls = Number(d.summary.deepseek_calls || 0);
    dshTabEl.textContent =
      dshActiveCnt > 0 || dshCalls > 0
        ? `${dshActiveCnt} 活跃 · ¥${dshCny.toFixed(2)}`
        : "0 活跃";
    dshTabEl.title = `DeepSeek Harness 峰谷参考费用：窗口 ¥${dshCny.toFixed(2)} ($${dshUsd.toFixed(2)}) · 累计 ¥${dshAllCny.toFixed(2)}`;
  }

  const colabFleet = (d.colab && d.colab.fleet) || {};
  const grabCnt = Number(d.summary.colab_grabbing_count || colabFleet.grabbing_count || 0);
  const holdCnt = Number(d.summary.colab_warm_hold_count || colabFleet.warm_hold_count || 0);
  const colabTabEl = document.getElementById("tab-badge-colab");
  if (colabTabEl) {
    if (gpuCnt > 0) {
      const extraParts = [];
      if (grabCnt > 0) extraParts.push(`${grabCnt} 抢卡`);
      if (holdCnt > 0) extraParts.push(`${holdCnt} 暖保留`);
      colabTabEl.textContent = extraParts.length
        ? `${gpuCnt} GPU · ${extraParts.join("/")}`
        : `${gpuCnt} GPU · ${gpuRate.toFixed(1)}/h`;
    } else if (grabCnt > 0) {
      colabTabEl.textContent = `${grabCnt} 抢卡排队`;
    } else {
      colabTabEl.textContent = "0 在线";
    }
    colabTabEl.title = `在线 Colab GPU: ${gpuCnt} 台 (${gpuRate.toFixed(2)} CCU/h) · 抢卡排队: ${grabCnt} · 暖保留: ${holdCnt}`;
  }
  const projs = d.projects || [];
  const crossCnt = Number(d.summary.cross_channel_project_count || 0);
  const projBadgeEl = document.getElementById("tab-badge-projects");
  if (projBadgeEl) {
    projBadgeEl.textContent =
      crossCnt > 0 ? `${projs.length} · ${crossCnt}跨` : `${projs.length} 个`;
  }

  const revTabEl = document.getElementById("tab-badge-review");
  const pendingCount = Number((d.pending_approvals || []).length || d.summary.pending_approval_count || 0);
  if (revTabEl) {
    const revTot = Number(d.summary.review_total_sessions || 0);
    const revRun = Number(d.summary.review_running_count || 0);
    const revErr = Number(d.summary.review_error_count || 0);
    const revTurns = Number(d.summary.review_total_turns || 0);
    revTabEl.textContent =
      pendingCount > 0
        ? `⏳ ${pendingCount} 审批 · ${revTot} 档`
        : revRun > 0
        ? `${revRun} 运行 · ${revTot} 档`
        : `${revTot} 档 · ${revTurns} 轮`;
    revTabEl.title = `对话历史归档: 主会话 ${revTot} 个（进行中 ${revRun} · 待审批 ${pendingCount} · 已完成 ${Number(d.summary.review_completed_count || 0)} · 异常 ${revErr}）· 共 ${revTurns} 轮对话`;
  }

  renderApprovalAlerts(d);

  for (const p of DATA_PAGES) {
    if (p === state.page) {
      state.dirtyPages.delete(p);
    } else {
      state.dirtyPages.add(p);
    }
  }
  if (DATA_PAGES.includes(state.page)) {
    renderActiveDataPage(state.page);
  }

  if (d.remote_control) {
    renderRemoteControl(d.remote_control);
  }
  if (d.feishu_bridge) {
    renderFeishuBridge(d.feishu_bridge);
  }
  if (d.away_mode) {
    renderAwayMode(d.away_mode);
  }

  maybeFireNotifications(d);
}

export function switchPage(targetPage, updateHash = true) {
  const page = VALID_PAGES.has(targetPage) ? targetPage : "token";
  if (state.page === "mcp-bridge" && page !== state.page) bridge.leave();
  if (state.page === "fingerprint" && page !== state.page) fingerprint.leave();
  state.page = page;
  if (updateHash) {
    const wantHash = `#${page}`;
    if (window.location.hash !== wantHash) {
      history.replaceState(null, "", wantHash);
    }
  }

  document.querySelectorAll("#page-nav .page-tab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.page === page);
  });
  document.getElementById("page-token").hidden = page !== "token";
  document.getElementById("page-vertex").hidden = page !== "vertex";
  const aisPage = document.getElementById("page-aistudio");
  if (aisPage) aisPage.hidden = page !== "aistudio";
  const cdxPage = document.getElementById("page-codex");
  if (cdxPage) cdxPage.hidden = page !== "codex";
  const dshPage = document.getElementById("page-deepseek");
  if (dshPage) dshPage.hidden = page !== "deepseek";
  document.getElementById("page-colab").hidden = page !== "colab";
  const projPage = document.getElementById("page-projects");
  if (projPage) projPage.hidden = page !== "projects";
  const revPage = document.getElementById("page-review");
  if (revPage) revPage.hidden = page !== "review";
  document.getElementById("page-mcp-bridge").hidden = page !== "mcp-bridge";
  const fpPage = document.getElementById("page-fingerprint");
  if (fpPage) fpPage.hidden = page !== "fingerprint";
  document.getElementById("metric-tabs").hidden = page === "colab" || !DATA_PAGES.includes(page);
  const winTabs = document.getElementById("window-tabs");
  if (winTabs) winTabs.hidden = !DATA_PAGES.includes(page);

  hideChartTooltip();
  if (page !== "review") {
    hideRevNodeTooltip();
  }

  if (page === "mcp-bridge") {
    bridge.enter();
  } else if (page === "fingerprint") {
    fingerprint.enter();
  } else if (page === "review") {
    fetchReview(!state.revData);
  } else if (state.data) {
    if (state.dirtyPages.has(page)) {
      state.dirtyPages.delete(page);
      renderActiveDataPage(page);
    } else {
      // Re-render SVG charts after container becomes visible so clientWidth is exact
      renderActiveChart();
    }
  }
  updateReviewFloatNav();
}

export function jumpToThreadOnTokenPage(tid, preferredProvider = "") {
  if (!tid || !state.data) return;
  const vtxThreads = (state.data.vertex && state.data.vertex.threads) || [];
  const aisThreads = (state.data.aistudio && state.data.aistudio.threads) || [];
  const cdxThreads = (state.data.codex && state.data.codex.threads) || [];
  const dshThreads = (state.data.deepseek && state.data.deepseek.threads) || [];
  const subThreads = state.data.threads || [];
  const inVtx = vtxThreads.find((t) => t.id === tid);
  const inAis = aisThreads.find((t) => t.id === tid);
  const inCdx = cdxThreads.find((t) => t.id === tid);
  const inDsh = dshThreads.find((t) => t.id === tid);
  const inSub = subThreads.find((t) => t.id === tid);

  let targetProv = "subscription";
  if (preferredProvider === "aistudio" && inAis) {
    targetProv = "aistudio";
  } else if (preferredProvider === "vertex" && inVtx) {
    targetProv = "vertex";
  } else if (preferredProvider === "codex" && inCdx) {
    targetProv = "codex";
  } else if (preferredProvider === "deepseek" && inDsh) {
    targetProv = "deepseek";
  } else if (preferredProvider === "subscription" && inSub) {
    targetProv = "subscription";
  } else if (inAis && (inAis.is_active || (!inSub && !inVtx && !inCdx && !inDsh))) {
    targetProv = "aistudio";
  } else if (inVtx && (inVtx.is_active || (!inSub && !inCdx && !inDsh))) {
    targetProv = "vertex";
  } else if (inCdx && (inCdx.is_active || (!inSub && !inDsh))) {
    targetProv = "codex";
  } else if (inDsh && (inDsh.is_active || !inSub)) {
    targetProv = "deepseek";
  }

  if (targetProv === "codex") {
    state.cdxFilter = "all";
    state.cdxSearch = "";
    const cdxInput = document.getElementById("cdx-search-input");
    if (cdxInput) cdxInput.value = "";
    document.querySelectorAll("#cdx-filter-pills .pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.cdxFilter === "all");
    });
    state.cdxExpandedIds.add(tid);
    switchPage("codex");
    renderCodexTable(cdxThreads, state.data.generated_at);
    const row = document.querySelector(
      `#cdx-threads-tbody .thread-row[data-cdx-id="${CSS.escape(tid)}"]`
    );
    row?.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }

  if (targetProv === "deepseek") {
    state.dshFilter = "all";
    state.dshSearch = "";
    const dshInput = document.getElementById("dsh-search-input");
    if (dshInput) dshInput.value = "";
    document.querySelectorAll("#dsh-filter-pills .pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.dshFilter === "all");
    });
    state.dshExpandedIds.add(tid);
    switchPage("deepseek");
    renderDeepSeekTable(dshThreads, state.data.generated_at);
    const row = document.querySelector(
      `#dsh-threads-tbody .thread-row[data-dsh-id="${CSS.escape(tid)}"]`
    );
    row?.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }

  if (targetProv === "aistudio") {
    state.aisFilter = "all";
    state.aisSearch = "";
    const aisInput = document.getElementById("ais-search-input");
    if (aisInput) aisInput.value = "";
    document.querySelectorAll("#ais-filter-pills .pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.aisFilter === "all");
    });
    state.aisExpandedIds.add(tid);
    switchPage("aistudio");
    renderAIStudioTable(aisThreads, state.data.generated_at);
    const row = document.querySelector(
      `#ais-threads-tbody .thread-row[data-tid="${CSS.escape(tid)}"]`
    );
    row?.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }

  if (targetProv === "vertex") {
    state.vtxFilter = "all";
    state.vtxSearch = "";
    document.getElementById("vtx-search-input").value = "";
    document.querySelectorAll("#vtx-filter-pills .pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.vtxFilter === "all");
    });
    state.vtxExpandedIds.add(tid);
    switchPage("vertex");
    renderVertexTable(vtxThreads, state.data.generated_at);
    const row = document.querySelector(
      `#vtx-threads-tbody .thread-row[data-tid="${CSS.escape(tid)}"]`
    );
    row?.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }

  state.filter = "all";
  state.search = "";
  document.getElementById("search-input").value = "";
  document.querySelectorAll("#filter-pills .pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.filter === "all");
  });
  state.expandedIds.add(tid);
  switchPage("token");
  renderThreadsTable(subThreads, state.data.generated_at);
  const row = document.querySelector(
    `#threads-tbody .thread-row[data-tid="${CSS.escape(tid)}"]`
  );
  row?.scrollIntoView({ behavior: "smooth", block: "center" });
}
