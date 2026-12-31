import { PALETTE, state, actions } from "./state.js";
import {
  bindColabJumpButtons,
  bindCopyButtons,
  bindInteractiveRow,
  buildSparklineSvg,
  escHtml,
  fmtAgo,
  fmtDateTimeShort,
  fmtHkd,
  fmtPct,
  fmtResetCountdown,
  fmtTok,
  gpuBadgeHtml,
  metricVal,
  pendingApprovalBadgeHtml,
  renderDiagnostics,
  renderModels,
  renderTimeline,
  updatePillCounts,
} from "./utils.js";

export function threadShare(t) {
  if (state.sharePool === "gemini") return t.win.gemini_share || 0;
  if (state.sharePool === "claude") return t.win.claude_share || 0;
  if (state.metric === "weighted") return t.win.share || 0;
  const sum = state.data ? state.data.threads.reduce((acc, item) => acc + metricVal(item.win), 0) : 0;
  return sum > 0 ? metricVal(t.win) / sum : 0;
}

export function renderQuota(quota, nowSec) {
  const metaEl = document.getElementById("quota-meta");
  const gridEl = document.getElementById("quota-grid");
  const capGridEl = document.getElementById("quota-capacity-grid");

  if (quota.fetching) {
    metaEl.textContent = "正在后台执行 agy usage --json 同步配额…";
  } else if (quota.fetched_at) {
    metaEl.textContent = `配额同步于 ${fmtAgo(quota.fetched_at, nowSec)}`;
  } else if (quota.error) {
    metaEl.textContent = `配额获取提示: ${quota.error}`;
  }

  if (!quota.available || !quota.groups || quota.groups.length === 0) {
    gridEl.innerHTML = `<div class="quota-card" style="grid-column: 1 / -1; color: var(--text-muted);">
      ${quota.fetching ? "⏳ 首次后台拉取账户限额中（约需 10-15 秒，不影响下方本地 Token 实时统计）…" : "未获取到账户限额数据，可点击右上角「立即同步云端」重试。"}
    </div>`;
    if (capGridEl) {
      capGridEl.hidden = true;
      capGridEl.innerHTML = "";
    }
    return;
  }

  const cards = [];
  for (const grp of quota.groups) {
    const isGemini = (grp.name || "").toLowerCase().includes("gemini");
    const poolBadge = isGemini
      ? `<span class="pool-tag pool-gemini">Gemini</span>`
      : `<span class="pool-tag pool-claude">Claude/GPT</span>`;

    for (const b of grp.buckets || []) {
      const rem = Math.max(0, Math.min(1, Number(b.remaining_fraction ?? 0)));
      const used = 1 - rem;
      const winLabel = b.window === "5h" ? "5 小时滚动限额" : "周限额 (Weekly)";
      const barColor = rem < 0.25 ? "var(--red)" : rem < 0.45 ? "var(--amber)" : "var(--green)";
      const est = b.estimate || null;
      let capHintHtml = "";
      if (est && est.total) {
        capHintHtml = `<div class="quota-cap-hint">
          <span>100% ≈ ${fmtTok(est.total.gross_tokens)} 总 (${fmtTok(est.total.weighted)} 等效)</span>
          <span>余量 ≈ ${fmtTok(est.remaining.gross_tokens)}</span>
        </div>`;
      } else if (est && est.status === "idle" && est.hist_peak_5h && est.hist_peak_5h.calls > 0) {
        capHintHtml = `<div class="quota-cap-hint">
          <span>5h 窗口满额待机</span>
          <span>历史 5h 峰值 ≈ ${fmtTok(est.hist_peak_5h.gross_tokens)} 总</span>
        </div>`;
      } else if (est && est.status === "quota_stale") {
        capHintHtml = `<div class="quota-cap-hint">
          <span>配额重置时间已过</span>
          <span>同步云端后重算容量</span>
        </div>`;
      }
      cards.push(`
        <div class="quota-card">
          <div class="quota-card-top">
            <div class="quota-title">${poolBadge} ${escHtml(winLabel)}</div>
            <div class="quota-pct" style="color:${barColor}">${(rem * 100).toFixed(1)}% <span style="font-size:11px;font-weight:400;color:var(--text-muted)">剩余</span></div>
          </div>
          <div class="quota-bar-track">
            <div class="quota-bar-fill" style="width:${(rem * 100).toFixed(1)}%;background:${barColor}"></div>
          </div>
          <div class="quota-foot">
            <span>已用 ${(used * 100).toFixed(1)}%</span>
            <span>${escHtml(fmtResetCountdown(b.reset_time))}</span>
          </div>
          ${capHintHtml}
        </div>
      `);
    }
  }
  gridEl.innerHTML = cards.join("");

  if (!capGridEl) return;
  const capMap = quota.capacity_summary || {};
  const poolKeys = ["gemini", "claude_gpt"].filter((k) => capMap[k]);
  if (poolKeys.length === 0) {
    capGridEl.hidden = true;
    capGridEl.innerHTML = "";
    return;
  }

  capGridEl.hidden = false;
  capGridEl.innerHTML = poolKeys
    .map((pk) => {
      const cap = capMap[pk];
      const isGemini = pk === "gemini";
      const poolBadge = isGemini
        ? `<span class="pool-tag pool-gemini">Gemini</span>`
        : `<span class="pool-tag pool-claude">Claude/GPT</span>`;
      const wk = cap.weekly || null;
      const w5 = cap.window_5h || null;
      const pk5 = cap.hist_peak_5h || null;

      let pillText = "等待样本";
      let pillCls = "";
      if (wk) {
        if (wk.status === "calibrated") {
          pillText = `完整周实测校准 (${wk.used.calls}步)`;
          pillCls = "is-calibrated";
        } else if (wk.status === "partial_window") {
          pillText = `部分周期样本校准 (自 ${fmtDateTimeShort(cap.earliest_local_epoch)})`;
          pillCls = "is-partial";
        } else if (wk.status === "estimated_sliding") {
          pillText = `近7天滑窗校准 (${wk.used.calls}步)`;
          pillCls = "is-partial";
        } else if (wk.status === "quota_stale") {
          pillText = "配额快照已过期 · 需同步云端";
          pillCls = "is-warn";
        } else if (wk.status === "idle") {
          pillText = "本周期 0% 已用 (满额待机)";
        } else if (wk.status === "insufficient_samples") {
          pillText = `本周期样本不足 (${wk.used.calls}步)`;
          pillCls = "is-warn";
        }
      }

      let metricsHtml = "";
      if (wk && wk.total) {
        metricsHtml = `
          <div class="cap-metrics">
            <div class="cap-metric-box">
              <div class="cap-metric-k">100% 周配额总量 (总吞吐)</div>
              <div class="cap-metric-v">${fmtTok(wk.total.gross_tokens)}</div>
              <div class="cap-metric-sub">计费(未缓存+出) ${fmtTok(wk.total.billable_tokens)} · 等效 ${fmtTok(wk.total.weighted)}</div>
            </div>
            <div class="cap-metric-box">
              <div class="cap-metric-k">当前剩余可用 (${(wk.remaining_fraction * 100).toFixed(1)}%)</div>
              <div class="cap-metric-v" style="color:var(--green)">${fmtTok(wk.remaining.gross_tokens)}</div>
              <div class="cap-metric-sub">计费 ${fmtTok(wk.remaining.billable_tokens)} · 等效 ${fmtTok(wk.remaining.weighted)}</div>
            </div>
            <div class="cap-metric-box">
              <div class="cap-metric-k">100% 周配额 API 等值</div>
              <div class="cap-metric-v" style="color:#34d399">~$${Number(wk.total.est_cost_usd || 0).toFixed(0)} <span style="font-size:11.5px;font-weight:500;color:var(--text-muted)">(${fmtHkd(wk.total.est_cost_usd)})</span></div>
              <div class="cap-metric-sub">每 1% ≈ ${fmtTok(wk.per_1pct.gross_tokens)} 总 / ${fmtTok(wk.per_1pct.weighted)} 等效 · ~$${Number(wk.per_1pct.est_cost_usd || 0).toFixed(2)}</div>
            </div>
          </div>
        `;
      } else {
        const reasonMsg =
          wk && wk.status === "quota_stale"
            ? "上次配额重置时间已过，请点击右上角「立即同步云端」获取新周期剩余比例。"
            : wk && wk.status === "idle"
            ? "本周期当前已用 <1%，需产生实际订阅调用后再按百分比反推总量。"
            : "当前周期内匹配到的订阅调用少于 3 步（已剔除 Vertex AI 调用），暂无法稳定外推 100% 总量。";
        metricsHtml = `<div class="cap-metric-box" style="color:var(--text-muted);font-size:11.5px;">${escHtml(reasonMsg)}</div>`;
      }

      const footLines = [];
      if (wk && wk.used && wk.used.calls > 0) {
        footLines.push(
          `<div>周周期已用 ${(wk.used_fraction * 100).toFixed(1)}% (${wk.used.calls} 步订阅调用): 总 ${fmtTok(wk.used.gross_tokens)} = 未缓存 ${fmtTok(wk.used.in_tokens)} + 缓存读 ${fmtTok(wk.used.cache_tokens)} + 输出 ${fmtTok(wk.used.out_tokens)} (缓存命中 ${fmtPct(wk.used.cache_hit_rate, 1)})</div>`
        );
      }
      if (w5 && w5.total) {
        footLines.push(
          `<div>5h 滚动配额推算: 100% ≈ ${fmtTok(w5.total.gross_tokens)} 总 (${fmtTok(w5.total.billable_tokens)} 计费 / ${fmtTok(w5.total.weighted)} 等效, ~$${Number(w5.total.est_cost_usd || 0).toFixed(1)}) · 当前余量 ${(w5.remaining_fraction * 100).toFixed(1)}% ≈ ${fmtTok(w5.remaining.gross_tokens)}</div>`
        );
      } else if (pk5 && pk5.calls > 0) {
        footLines.push(
          `<div>5h 当前满额待机 · 历史单次 5h 最高峰值 (${fmtDateTimeShort(pk5.start_epoch)} 起, ${pk5.calls} 步): ${fmtTok(pk5.gross_tokens)} 总 (${fmtTok(pk5.billable_tokens)} 计费 / ${fmtTok(pk5.weighted)} 等效 / ~$${Number(pk5.est_cost_usd || 0).toFixed(1)})</div>`
        );
      }
      if (wk && wk.status === "partial_window" && wk.used.calls > 0) {
        footLines.push(
          `<div style="color:var(--text-dim)">ⓘ 本周周期始于 ${fmtDateTimeShort(wk.window_start_epoch)}，本地最早日志始于 ${fmtDateTimeShort(cap.earliest_local_epoch)}；若早期另有未留存会话，真实 100% 容量 ≥ 上述反推值。</div>`
        );
      }

      return `
        <div class="cap-card">
          <div class="cap-head">
            <div class="cap-title">${poolBadge} <span>订阅配额 → Token 总容量换算</span></div>
            <span class="cap-status-pill ${pillCls}">${escHtml(pillText)}</span>
          </div>
          ${metricsHtml}
          ${footLines.length ? `<div class="cap-foot">${footLines.join("")}</div>` : ""}
        </div>
      `;
    })
    .join("");
}

export function renderKpis(s, winKey = "5h") {
  document.getElementById("kpi-weighted").textContent = fmtTok(s.weighted_tokens);
  const gemPct = s.weighted_tokens > 0 ? ((s.gemini_weighted / s.weighted_tokens) * 100).toFixed(0) : 0;
  const cldPct = s.weighted_tokens > 0 ? ((s.claude_weighted / s.weighted_tokens) * 100).toFixed(0) : 0;
  document.getElementById("kpi-pool-split").textContent =
    `Gemini 池 ${gemPct}% · Claude/GPT 池 ${cldPct}% · API 等值 ~$${Number(s.est_cost_usd || 0).toFixed(2)} (${fmtHkd(s.est_cost_usd)})`;

  const valBar = document.getElementById("sub-value-bar");
  if (valBar) {
    const winUsd = Number(s.est_cost_usd || 0);
    const allUsd = Number(s.all_est_cost_usd || 0);
    const winGemUsd = Number(s.gemini_est_cost_usd || 0);
    const winCldUsd = Number(s.claude_est_cost_usd || 0);
    const allGemUsd = Number(s.all_gemini_est_cost_usd || 0);
    const allCldUsd = Number(s.all_claude_est_cost_usd || 0);
    const winLbl = { "1h": "1h", "5h": "5h", "24h": "24h", "7d": "7d 周窗口", all: "全部" }[winKey] || winKey;
    valBar.hidden = false;
    valBar.innerHTML = `
      <div class="sub-value-item">
        <span class="pool-tag pool-colab">API 等值参考</span>
        <span class="sub-value-lbl">订阅 ${escHtml(winLbl)} Token 按 API 单价折算:</span>
        <span class="sub-value-num">~$${winUsd.toFixed(2)} (≈${fmtHkd(winUsd)})</span>
        <span class="sub-value-sub">Gemini $${winGemUsd.toFixed(2)} + Claude/GPT $${winCldUsd.toFixed(2)}</span>
      </div>
      <div class="sub-value-item">
        <span class="sub-value-lbl">历史累计订阅总等值:</span>
        <span class="sub-value-num">~$${allUsd.toFixed(2)} (≈${fmtHkd(allUsd)})</span>
        <span class="sub-value-sub">Gemini $${allGemUsd.toFixed(2)} + Claude/GPT $${allCldUsd.toFixed(2)} · 订阅已包含，对比 Vertex/Anthropic 按量付费节省</span>
      </div>
    `;
  }

  document.getElementById("kpi-in").textContent = fmtTok(s.in_tokens);
  document.getElementById("kpi-in-sub").textContent = `未缓存+输出合计: ${fmtTok(s.billable_tokens)}`;

  document.getElementById("kpi-cache").textContent = fmtTok(s.cache_tokens);
  document.getElementById("kpi-cache-hit").textContent =
    `Prompt 缓存命中率: ${fmtPct(s.cache_hit_rate, 1)} · 总吞吐 ${fmtTok(s.gross_tokens)}`;

  document.getElementById("kpi-out").textContent = fmtTok(s.out_tokens);
  document.getElementById("kpi-calls").textContent = `共 ${s.calls.toLocaleString()} 次模型推理步骤`;

  document.getElementById("kpi-active-ctx").textContent = fmtTok(s.active_context_sum);
  document.getElementById("kpi-active-cnt").textContent =
    `${s.active_terminal_count} 个活跃终端 · 单终端最高 ${fmtTok(s.max_active_context)}`;
}

export function renderDrawerRow(t, nowSec, mode = false) {
  const m = mode === true ? "vertex" : mode === false ? "subscription" : String(mode || "subscription");
  const isVertex = m === "vertex";
  const isAisPaid = m === "aistudio_paid";
  const isAisFree = m === "aistudio_free";
  const subSharePct = (t.subagent_all_share * 100).toFixed(1);
  const selfSharePct = (100 - t.subagent_all_share * 100).toFixed(1);
  const colSpan = 11;
  const costColor = isVertex ? "var(--amber)" : isAisPaid ? "#2dd4bf" : isAisFree ? "var(--text-muted)" : "#34d399";
  const costPrefix = isVertex || isAisPaid ? "" : "~";
  const costColHdr = isVertex ? "参考费用" : isAisPaid ? "参考费用 (Paid)" : isAisFree ? "Paid 等值 ($0 Free)" : "API 等值";
  const childCostColHdr = isVertex || isAisPaid ? "窗口费用" : "窗口等值";

  const modelsRows = (t.models || [])
    .map(
      (mod) => `
      <tr>
        <td>${escHtml(mod.model)}</td>
        <td style="text-align:right">${fmtTok(mod.weighted)}</td>
        <td style="text-align:right">${fmtTok(mod.in_tokens)}</td>
        <td style="text-align:right">${fmtTok(mod.cache_tokens)}</td>
        <td style="text-align:right">${fmtTok(mod.out_tokens)}</td>
        <td style="text-align:right;color:${costColor}">${costPrefix}$${Number(mod.est_cost_usd || 0).toFixed(2)}</td>
        <td style="text-align:right">${mod.calls}</td>
      </tr>`
    )
    .join("");

  const childrenRows = (t.children || [])
    .map(
      (c) => `
      <tr>
        <td>
          <span style="color:#c084fc">${escHtml(c.agent_name)}</span>
          <span style="color:var(--text-dim)"> · ${escHtml(c.id.slice(0, 8))}</span>
          ${pendingApprovalBadgeHtml(c.pending_approval)}
        </td>
        <td>L${c.nesting_depth}</td>
        <td>${escHtml(c.top_model)}</td>
        <td style="text-align:right">${fmtTok(c.win.weighted)}</td>
        <td style="text-align:right">${fmtTok(c.all.weighted)}</td>
        <td style="text-align:right;color:${costColor}">${costPrefix}$${Number((c.win && c.win.est_cost_usd) || 0).toFixed(2)}</td>
        <td style="text-align:right">${fmtTok(c.last_context_tokens)}</td>
        <td style="text-align:right">${c.win.calls} / ${c.all.calls}</td>
        <td style="text-align:right">${fmtAgo(c.last_active_epoch, nowSec)}</td>
      </tr>`
    )
    .join("");

  return `
    <tr class="drawer-row">
      <td colspan="${colSpan}">
        <div class="drawer-box">
          <div class="drawer-top">
            <div>
              <strong>会话 ID:</strong> <code>${escHtml(t.id)}</code>
              ${isVertex && t.quota_project ? `<span style="margin-left:12px;color:var(--text-muted)">GCP Project: <code>${escHtml(t.quota_project)}</code></span>` : ""}
              ${isAisPaid || isAisFree ? `<span style="margin-left:12px;color:var(--text-muted)">通道: <code>authMethod=gemini_api_key</code></span>` : ""}
              ${t.workspace_path ? `<span style="margin-left:12px;color:var(--text-muted)">路径: <code>${escHtml(t.workspace_path)}</code></span>` : ""}
              <span style="margin-left:12px;color:var(--text-muted)">主会话占比 ${selfSharePct}% / 子代理占比 ${subSharePct}% (累计)</span>
            </div>
            <div class="drawer-actions">
              <button class="btn-mini rev-jump-btn" data-rev-id="${escHtml(t.id)}" title="切换至对话回顾页查看轮次级摘要与复制 Handoff">📝 查看对话回顾</button>
              <button class="btn-mini copy-btn" data-copy="agy -r ${escHtml(t.id)}">复制恢复命令: agy -r ${escHtml(t.short_id)}…</button>
              <button class="btn-mini copy-btn" data-copy="${escHtml(t.id)}">复制完整 UUID</button>
            </div>
          </div>

          <div class="drawer-grid">
            <div class="drawer-card">
              <h4>当前时间窗口内模型明细</h4>
              ${
                modelsRows
                  ? `<table class="sub-table">
                      <thead><tr><th>模型</th><th style="text-align:right">等效消耗</th><th style="text-align:right">未缓存</th><th style="text-align:right">缓存读</th><th style="text-align:right">输出</th><th style="text-align:right">${costColHdr}</th><th style="text-align:right">步数</th></tr></thead>
                      <tbody>${modelsRows}</tbody>
                    </table>`
                  : `<div style="color:var(--text-dim);font-size:12px;">该会话在当前时间窗口内暂无新模型步骤（切换至「全部」可查看历史模型分布）</div>`
              }
            </div>

            <div class="drawer-card">
              <h4>派生的 Subagent / Swarm 子代理明细 (${t.subagent_count})</h4>
              ${
                childrenRows
                  ? `<div class="sub-scroll">
                      <table class="sub-table">
                        <thead><tr><th>角色 (ID)</th><th>层级</th><th>主模型</th><th style="text-align:right">窗口等效</th><th style="text-align:right">累计等效</th><th style="text-align:right">${childCostColHdr}</th><th style="text-align:right">末步上下文</th><th style="text-align:right">步数(窗/总)</th><th style="text-align:right">活跃</th></tr></thead>
                        <tbody>${childrenRows}</tbody>
                      </table>
                    </div>`
                  : `<div style="color:var(--text-dim);font-size:12px;">无派生的子代理会话</div>`
              }
            </div>
          </div>
        </div>
      </td>
    </tr>
  `;
}

export function renderThreadsTable(threads, nowSec) {
  const tbody = document.getElementById("threads-tbody");
  const q = state.search.trim().toLowerCase();

  const counts = {
    all: threads.length,
    active: threads.filter((t) => t.is_active).length,
    subagents: threads.filter((t) => t.subagent_count > 0).length,
    bloated: threads.filter((t) => t.current_context_tokens >= 150000).length,
    gpu: threads.filter((t) => (t.active_gpu_count || 0) > 0).length,
  };
  updatePillCounts(
    "#filter-pills .pill",
    "filter",
    {
      all: "全部会话",
      active: "仅活跃终端",
      subagents: "含子代理/Swarm",
      bloated: "高上下文 (≥150K)",
      gpu: "绑定 GPU",
    },
    counts
  );

  const filtered = threads.filter((t) => {
    if (state.filter === "active" && !t.is_active) return false;
    if (state.filter === "subagents" && t.subagent_count === 0) return false;
    if (state.filter === "bloated" && t.current_context_tokens < 150000) return false;
    if (state.filter === "gpu" && !(t.active_gpu_count > 0)) return false;
    if (q) {
      const hay = [t.title, t.auto_title, t.preview, t.workspace_path, t.id, ...(t.models || []).map((m) => m.model)]
        .join(" ")
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const dir = state.sortDesc ? -1 : 1;
  filtered.sort((a, b) => {
    let va = 0,
      vb = 0;
    switch (state.sortBy) {
      case "title":
        return dir * a.title.localeCompare(b.title);
      case "workspace":
        return dir * (a.workspace_short || "").localeCompare(b.workspace_short || "");
      case "share":
        va = threadShare(a);
        vb = threadShare(b);
        break;
      case "weighted":
        va = metricVal(a.win);
        vb = metricVal(b.win);
        break;
      case "in_tokens":
        va = a.win.in_tokens;
        vb = b.win.in_tokens;
        break;
      case "cache_tokens":
        va = a.win.cache_tokens;
        vb = b.win.cache_tokens;
        break;
      case "out_tokens":
        va = a.win.out_tokens;
        vb = b.win.out_tokens;
        break;
      case "cost":
        va = a.win.est_cost_usd || 0;
        vb = b.win.est_cost_usd || 0;
        break;
      case "context":
        va = a.current_context_tokens;
        vb = b.current_context_tokens;
        break;
      case "calls":
        va = a.win.calls;
        vb = b.win.calls;
        break;
      case "last_active":
        va = a.last_active_epoch;
        vb = b.last_active_epoch;
        break;
      default:
        va = threadShare(a);
        vb = threadShare(b);
    }
    if (va !== vb) return dir * (va - vb);
    return (b.all.weighted || 0) - (a.all.weighted || 0);
  });

  if (filtered.length === 0) {
    tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;padding:28px;color:var(--text-muted);">没有匹配当前筛选条件的 AGY 会话</td></tr>`;
    return;
  }

  const rowsHtml = [];
  for (const t of filtered) {
    const isExp = state.expandedIds.has(t.id);
    const sh = threadShare(t);
    const shareColor = sh >= 0.3 ? "var(--red)" : sh >= 0.15 ? "var(--amber)" : "var(--accent)";
    const ctx = t.current_context_tokens || 0;
    const ctxCls = ctx >= 180000 ? "ctx-high" : ctx >= 100000 ? "ctx-med" : "ctx-ok";
    const subtitle = t.custom_title && t.auto_title && t.custom_title !== t.auto_title ? t.auto_title : t.preview || t.id;

    rowsHtml.push(`
      <tr class="thread-row ${isExp ? "expanded" : ""} ${t.pending_approval ? "row-pending-approval" : ""}" tabindex="0" role="button" aria-expanded="${isExp ? "true" : "false"}" data-tid="${escHtml(t.id)}">
        <td>
          <div class="thread-cell">
            <span class="status-dot ${t.is_active ? "active" : "idle"}" title="${t.is_active ? "终端进程在线 (Presence Lock 活跃)" : "空闲会话"}"></span>
            <div>
              <div class="thread-title-line">
                <span class="thread-name">${escHtml(t.title)}</span>
                ${pendingApprovalBadgeHtml(t.pending_approval)}
                ${t.surface === "desktop" ? `<span class="badge badge-desktop">Desktop</span>` : ""}
                ${gpuBadgeHtml(t)}
                ${t.subagent_count > 0 ? `<span class="badge badge-sub">+${t.subagent_count} 子代理</span>` : ""}
                ${ctx >= 180000 && t.is_active ? `<span class="badge badge-compact">建议 /compact</span>` : ""}
                ${t.burn_rate_per_min >= 20000 ? `<span class="badge badge-rate">🔥 ${fmtTok(t.burn_rate_per_min)}/m</span>` : ""}
              </div>
              <div class="thread-sub" title="${escHtml(subtitle)}">${escHtml(t.short_id)} · ${escHtml(subtitle)}</div>
            </div>
          </div>
        </td>
        <td>
          ${t.workspace_short ? `<span class="ws-badge" title="${escHtml(t.workspace_path)}">${escHtml(t.workspace_short)}</span>` : `<span style="color:var(--text-dim)">—</span>`}
        </td>
        <td class="share-cell">
          <div class="share-wrap">
            <div class="share-track">
              <div class="share-fill" style="width:${Math.min(100, sh * 100).toFixed(1)}%;background:${shareColor}"></div>
            </div>
            <span class="share-pct">${fmtPct(sh, 1)}</span>
          </div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(metricVal(t.win))}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.weighted)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.in_tokens)}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.in_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.cache_tokens)}</div>
          <div class="cell-sub">命中 ${fmtPct(t.cache_hit_rate, 0)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.out_tokens)}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.out_tokens)}</div>
        </td>
        <td class="num" title="同模型按 API 单价估算等值（订阅包月包含）：窗口 ≈${escHtml(fmtHkd(t.win.est_cost_usd))} · 累计 ≈${escHtml(fmtHkd(t.all.est_cost_usd))}">
          <div class="mono-val" style="color:#34d399">~$${Number(t.win.est_cost_usd || 0).toFixed(2)}</div>
          <div class="cell-sub">累计 ~$${Number(t.all.est_cost_usd || 0).toFixed(2)}</div>
        </td>
        <td class="num">
          <div class="mono-val ${ctxCls}">
            ${ctx > 0 ? fmtTok(ctx) : "—"}${buildSparklineSvg(t.context_sparkline)}
          </div>
          <div class="cell-sub">峰值 ${fmtTok(t.peak_context_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${t.win.calls}</div>
          <div class="cell-sub">累计 ${t.all.calls}</div>
        </td>
        <td class="num">
          <div class="mono-val" style="color:var(--text-muted)">${fmtAgo(t.last_active_epoch, nowSec)}</div>
        </td>
      </tr>
    `);

    if (isExp) {
      rowsHtml.push(renderDrawerRow(t, nowSec));
    }
  }

  tbody.innerHTML = rowsHtml.join("");

  bindColabJumpButtons(tbody);

  tbody.querySelectorAll(".thread-row").forEach((tr) => {
    bindInteractiveRow(tr, () => {
      const tid = tr.dataset.tid;
      if (state.expandedIds.has(tid)) state.expandedIds.delete(tid);
      else state.expandedIds.add(tid);
      renderThreadsTable(state.data.threads, state.data.generated_at);
    });
  });

  bindCopyButtons(tbody, ".copy-btn");

  tbody.querySelectorAll(".rev-jump-btn").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      actions.jumpToReviewSession(btn.dataset.revId || "");
    });
  });
}

export function vtxThreadShare(t, threads) {
  if (state.vtxSharePool === "gemini") return t.win.gemini_share || 0;
  if (state.vtxSharePool === "claude") return t.win.claude_share || 0;
  if (state.metric === "weighted") return t.win.share || 0;
  const sum = (threads || []).reduce((acc, item) => acc + metricVal(item.win), 0);
  return sum > 0 ? metricVal(t.win) / sum : 0;
}

export function renderVertex(vtx, nowSec, winKey) {
  const s = vtx.summary || {};
  const threads = vtx.threads || [];
  const projs = s.quota_projects || [];
  const projStr = projs.length > 0 ? projs.join(", ") : "未检测到 ADC 会话";
  const allCostSum = threads.reduce((acc, t) => acc + Number((t.all && t.all.est_cost_usd) || 0), 0);
  const allCallsSum = threads.reduce((acc, t) => acc + Number((t.all && t.all.calls) || 0), 0);

  const metaEl = document.getElementById("vtx-project-meta");
  if (metaEl) {
    if (projs.length > 0 && Number(s.calls || 0) === 0 && allCallsSum > 0 && winKey !== "all") {
      metaEl.innerHTML =
        `GCP Quota Project: ${escHtml(projStr)} · 当前 <code>${escHtml(winKey)}</code> 窗口无新增调用（历史共 ${allCallsSum.toLocaleString()} 步 / $${allCostSum.toFixed(2)}）` +
        `<button type="button" class="btn-mini" id="vtx-jump-all-win" style="margin-left:8px;padding:2px 8px;font-size:11px;">查看「全部」历史窗口</button>`;
      const jumpBtn = document.getElementById("vtx-jump-all-win");
      if (jumpBtn) {
        jumpBtn.addEventListener("click", () => {
          const allWinBtn = document.querySelector('#window-tabs .seg-btn[data-win="all"]');
          if (allWinBtn) allWinBtn.click();
        });
      }
    } else {
      metaEl.textContent =
        projs.length > 0
          ? `GCP Quota Project: ${projStr} · 按认证时段与持久化归属账本精准剥离`
          : "当前未检测到 Vertex AI (ADC) 调用记录";
    }
  }

  const sharePct = Number(s.share_of_total_weighted || 0) * 100;
  document.getElementById("vtx-billing-grid").innerHTML = `
    <div class="quota-card">
      <div class="quota-card-top">
        <div class="quota-title"><span class="pool-tag pool-gemini">ADC</span> GCP 计费项目</div>
        <div class="quota-pct" style="color:var(--accent)">${escHtml(projs[0] || "—")}</div>
      </div>
      <div class="quota-foot" style="margin-top:8px">
        <span>认证方式: <code>authMethod=adc</code></span>
        <span>不占用订阅 5h / 周限额</span>
      </div>
    </div>
    <div class="quota-card">
      <div class="quota-card-top">
        <div class="quota-title"><span class="pool-tag pool-claude">USD / HKD</span> 窗口参考估算费用</div>
        <div class="quota-pct" style="color:var(--amber)">$${Number(s.est_cost_usd || 0).toFixed(2)} <span style="font-size:12px;font-weight:500;color:var(--text-muted)">(≈${fmtHkd(s.est_cost_usd)})</span></div>
      </div>
      <div class="quota-foot" style="margin-top:8px">
        <span>累计总估算: $${allCostSum.toFixed(2)} (≈${fmtHkd(allCostSum)})</span>
        <span>窗口 ${Number(s.calls || 0)} 步 / 累计 ${allCallsSum} 步</span>
      </div>
    </div>
    <div class="quota-card">
      <div class="quota-card-top">
        <div class="quota-title"><span class="pool-tag pool-gemini">分流</span> 占全局 AGY 消耗比例</div>
        <div class="quota-pct">${sharePct.toFixed(1)}%</div>
      </div>
      <div class="quota-bar-track">
        <div class="quota-bar-fill" style="width:${Math.min(100, sharePct).toFixed(1)}%;background:var(--amber)"></div>
      </div>
      <div class="quota-foot">
        <span>Vertex AI ${sharePct.toFixed(1)}%</span>
        <span>订阅通道 ${(100 - sharePct).toFixed(1)}%</span>
      </div>
    </div>
  `;

  renderDiagnostics("diag-vertex-section", vtx.diagnostics || []);

  document.getElementById("vtx-kpi-weighted").textContent = fmtTok(
    state.metric === "billable" ? s.billable_tokens : state.metric === "gross" ? s.gross_tokens : s.weighted_tokens
  );
  const gemPct = s.weighted_tokens > 0 ? ((s.gemini_weighted / s.weighted_tokens) * 100).toFixed(0) : 0;
  const cldPct = s.weighted_tokens > 0 ? ((s.claude_weighted / s.weighted_tokens) * 100).toFixed(0) : 0;
  document.getElementById("vtx-kpi-pool-split").textContent =
    `Gemini ${gemPct}% · Claude/GPT ${cldPct}% · ~$${Number(s.est_cost_usd || 0).toFixed(2)} (${fmtHkd(s.est_cost_usd)})`;

  document.getElementById("vtx-kpi-in").textContent = fmtTok(s.in_tokens);
  document.getElementById("vtx-kpi-in-sub").textContent = `未缓存+输出合计: ${fmtTok(s.billable_tokens)}`;

  document.getElementById("vtx-kpi-cache").textContent = fmtTok(s.cache_tokens);
  document.getElementById("vtx-kpi-cache-hit").textContent =
    `Prompt 缓存命中率: ${fmtPct(s.cache_hit_rate, 1)} · 总吞吐 ${fmtTok(s.gross_tokens)}`;

  document.getElementById("vtx-kpi-out").textContent = fmtTok(s.out_tokens);
  document.getElementById("vtx-kpi-calls").textContent = `共 ${Number(s.calls || 0).toLocaleString()} 次模型推理步骤`;

  document.getElementById("vtx-kpi-active-ctx").textContent = fmtTok(s.active_context_sum);
  document.getElementById("vtx-kpi-active-cnt").textContent =
    `${s.active_terminal_count || 0} 个活跃终端 · 单终端最高 ${fmtTok(s.max_active_context)}`;

  if (state.page === "vertex") {
    renderTimeline(vtx.timeline, winKey, "vtx-timeline-chart", "vtx-timeline-legend");
  }
  renderModels(vtx.models || [], "vtx-model-list", true);
  if ((!vtx.models || vtx.models.length === 0) && allCallsSum > 0 && winKey !== "all") {
    const mlEl = document.getElementById("vtx-model-list");
    if (mlEl) {
      mlEl.innerHTML = `<div style="color:var(--text-muted);padding:16px 0;line-height:1.6;">当前 <code>${escHtml(winKey)}</code> 时间窗口内无新增 Vertex AI 调用；历史累计 <b>${allCallsSum.toLocaleString()}</b> 步（约 <b>$${allCostSum.toFixed(2)}</b> / ${escHtml(fmtHkd(allCostSum))}）。点击右上角「全部」可查看历史模型与趋势拆解，下方列表已保留全部历史会话累计明细。</div>`;
    }
  }
  renderVertexTable(threads, nowSec);
}

export function renderVertexTable(threads, nowSec) {
  const tbody = document.getElementById("vtx-threads-tbody");
  const q = state.vtxSearch.trim().toLowerCase();

  const counts = {
    all: threads.length,
    active: threads.filter((t) => t.is_active).length,
    subagents: threads.filter((t) => t.subagent_count > 0).length,
    bloated: threads.filter((t) => t.current_context_tokens >= 150000).length,
    gpu: threads.filter((t) => (t.active_gpu_count || 0) > 0).length,
  };
  updatePillCounts(
    "#vtx-filter-pills .pill",
    "vtxFilter",
    {
      all: "全部会话",
      active: "仅活跃终端",
      subagents: "含子代理/Swarm",
      bloated: "高上下文 (≥150K)",
      gpu: "绑定 GPU",
    },
    counts
  );

  const filtered = threads.filter((t) => {
    if (state.vtxFilter === "active" && !t.is_active) return false;
    if (state.vtxFilter === "subagents" && t.subagent_count === 0) return false;
    if (state.vtxFilter === "bloated" && t.current_context_tokens < 150000) return false;
    if (state.vtxFilter === "gpu" && !(t.active_gpu_count > 0)) return false;
    if (q) {
      const hay = [
        t.title,
        t.auto_title,
        t.preview,
        t.quota_project,
        t.workspace_path,
        t.id,
        ...(t.models || []).map((m) => m.model),
      ]
        .join(" ")
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const dir = state.vtxSortDesc ? -1 : 1;
  filtered.sort((a, b) => {
    let va = 0,
      vb = 0;
    switch (state.vtxSortBy) {
      case "title":
        return dir * a.title.localeCompare(b.title);
      case "workspace":
        return dir * `${a.quota_project || ""} ${a.workspace_short || ""}`.localeCompare(`${b.quota_project || ""} ${b.workspace_short || ""}`);
      case "share":
        va = vtxThreadShare(a, threads);
        vb = vtxThreadShare(b, threads);
        break;
      case "weighted":
        va = metricVal(a.win);
        vb = metricVal(b.win);
        break;
      case "in_tokens":
        va = a.win.in_tokens;
        vb = b.win.in_tokens;
        break;
      case "cache_tokens":
        va = a.win.cache_tokens;
        vb = b.win.cache_tokens;
        break;
      case "out_tokens":
        va = a.win.out_tokens;
        vb = b.win.out_tokens;
        break;
      case "cost":
        va = a.win.est_cost_usd || 0;
        vb = b.win.est_cost_usd || 0;
        break;
      case "context":
        va = a.current_context_tokens;
        vb = b.current_context_tokens;
        break;
      case "calls":
        va = a.win.calls;
        vb = b.win.calls;
        break;
      case "last_active":
        va = a.last_active_epoch;
        vb = b.last_active_epoch;
        break;
      default:
        va = vtxThreadShare(a, threads);
        vb = vtxThreadShare(b, threads);
    }
    if (va !== vb) return dir * (va - vb);
    return (b.all.weighted || 0) - (a.all.weighted || 0);
  });

  if (filtered.length === 0) {
    tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;padding:28px;color:var(--text-muted);">没有匹配当前筛选条件的 Vertex AI 会话</td></tr>`;
    return;
  }

  const rowsHtml = [];
  for (const t of filtered) {
    const isExp = state.vtxExpandedIds.has(t.id);
    const sh = vtxThreadShare(t, threads);
    const shareColor = sh >= 0.3 ? "var(--red)" : sh >= 0.15 ? "var(--amber)" : "var(--accent)";
    const ctx = t.current_context_tokens || 0;
    const ctxCls = ctx >= 180000 ? "ctx-high" : ctx >= 100000 ? "ctx-med" : "ctx-ok";
    const subtitle = t.custom_title && t.auto_title && t.custom_title !== t.auto_title ? t.auto_title : t.preview || t.id;

    rowsHtml.push(`
      <tr class="thread-row ${isExp ? "expanded" : ""} ${t.pending_approval ? "row-pending-approval" : ""}" tabindex="0" role="button" aria-expanded="${isExp ? "true" : "false"}" data-tid="${escHtml(t.id)}">
        <td>
          <div class="thread-cell">
            <span class="status-dot ${t.is_active ? "active" : "idle"}" title="${t.is_active ? "Vertex AI 终端在线 (Presence Lock 活跃)" : "空闲会话"}"></span>
            <div>
              <div class="thread-title-line">
                <span class="thread-name">${escHtml(t.title)}</span>
                ${pendingApprovalBadgeHtml(t.pending_approval)}
                ${t.surface === "desktop" ? `<span class="badge badge-desktop">Desktop</span>` : ""}
                ${gpuBadgeHtml(t)}
                ${t.subagent_count > 0 ? `<span class="badge badge-sub">+${t.subagent_count} 子代理</span>` : ""}
                ${ctx >= 180000 && t.is_active ? `<span class="badge badge-compact">建议 /compact</span>` : ""}
                ${t.burn_rate_per_min >= 20000 ? `<span class="badge badge-rate">🔥 ${fmtTok(t.burn_rate_per_min)}/m</span>` : ""}
              </div>
              <div class="thread-sub" title="${escHtml(subtitle)}">${escHtml(t.short_id)} · ${escHtml(subtitle)}</div>
            </div>
          </div>
        </td>
        <td>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span class="pool-tag pool-gemini" title="GCP Quota Project">${escHtml(t.quota_project || "adc")}</span>
            ${t.workspace_short ? `<span class="ws-badge" title="${escHtml(t.workspace_path)}">${escHtml(t.workspace_short)}</span>` : ""}
          </div>
        </td>
        <td class="share-cell">
          <div class="share-wrap">
            <div class="share-track">
              <div class="share-fill" style="width:${Math.min(100, sh * 100).toFixed(1)}%;background:${shareColor}"></div>
            </div>
            <span class="share-pct">${fmtPct(sh, 1)}</span>
          </div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(metricVal(t.win))}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.weighted)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.in_tokens)}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.in_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.cache_tokens)}</div>
          <div class="cell-sub">命中 ${fmtPct(t.cache_hit_rate, 0)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.out_tokens)}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.out_tokens)}</div>
        </td>
        <td class="num" title="窗口 ≈${escHtml(fmtHkd(t.win.est_cost_usd))} · 累计 ≈${escHtml(fmtHkd(t.all.est_cost_usd))}">
          <div class="mono-val" style="color:var(--amber)">$${Number(t.win.est_cost_usd || 0).toFixed(2)}</div>
          <div class="cell-sub">累计 $${Number(t.all.est_cost_usd || 0).toFixed(2)}</div>
        </td>
        <td class="num">
          <div class="mono-val ${ctxCls}">
            ${ctx > 0 ? fmtTok(ctx) : "—"}${buildSparklineSvg(t.context_sparkline)}
          </div>
          <div class="cell-sub">峰值 ${fmtTok(t.peak_context_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${t.win.calls}</div>
          <div class="cell-sub">累计 ${t.all.calls}</div>
        </td>
        <td class="num">
          <div class="mono-val" style="color:var(--text-muted)">${fmtAgo(t.last_active_epoch, nowSec)}</div>
        </td>
      </tr>
    `);

    if (isExp) {
      rowsHtml.push(renderDrawerRow(t, nowSec, true));
    }
  }

  tbody.innerHTML = rowsHtml.join("");

  bindColabJumpButtons(tbody);

  tbody.querySelectorAll(".thread-row").forEach((tr) => {
    bindInteractiveRow(tr, () => {
      const tid = tr.dataset.tid;
      if (state.vtxExpandedIds.has(tid)) state.vtxExpandedIds.delete(tid);
      else state.vtxExpandedIds.add(tid);
      renderVertexTable((state.data.vertex && state.data.vertex.threads) || [], state.data.generated_at);
    });
  });

  bindCopyButtons(tbody, ".copy-btn");

  tbody.querySelectorAll(".rev-jump-btn").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      actions.jumpToReviewSession(btn.dataset.revId || "");
    });
  });
}

export function aisThreadShare(t, threads) {
  if (state.metric === "weighted") return t.win.share || 0;
  const sum = (threads || []).reduce((acc, item) => acc + metricVal(item.win), 0);
  return sum > 0 ? metricVal(t.win) / sum : 0;
}

export function renderAIStudioModels(models, isFreeTier) {
  const el = document.getElementById("ais-model-list");
  if (!el) return;
  if (!models || models.length === 0) {
    el.innerHTML = `<div style="color:var(--text-muted);padding:16px 0;">当前时间窗口内无 AI Studio (API Key) 模型调用记录</div>`;
    return;
  }

  el.innerHTML = models
    .map((m) => {
      const cost = Number(m.est_cost_usd || 0);
      const costStr = isFreeTier
        ? ` · $0 Free (Paid等值 ~$${cost.toFixed(2)})`
        : ` · $${cost.toFixed(2)} (${fmtHkd(cost)})`;
      return `
        <div class="model-row">
          <div class="model-row-top">
            <span class="model-name"><span class="pool-tag pool-aistudio">Gemini API</span> ${escHtml(m.model)}</span>
            <span class="model-stats">${fmtPct(m.share, 1)} · 等效 ${fmtTok(m.weighted)} (${m.calls}步${costStr})</span>
          </div>
          <div class="model-bar-track">
            <div class="model-bar-fill" style="width:${Math.max(1.5, Number(m.share || 0) * 100).toFixed(1)}%;background:#14b8a6"></div>
          </div>
        </div>
      `;
    })
    .join("");
}

export function renderAIStudio(ais, nowSec, winKey) {
  const s = ais.summary || {};
  const cfg = ais.config || {};
  const threads = ais.threads || [];
  const isFree = state.aisBillingTier === "free";

  const pillEl = document.getElementById("ais-status-pill");
  if (pillEl) {
    if (cfg.status === "active") {
      pillEl.className = "tunnel-pill ais-status-pill is-active";
      pillEl.textContent = `🟢 运行中 (${s.active_terminal_count || 0} 活跃)`;
    } else if (cfg.status === "ready") {
      pillEl.className = "tunnel-pill ais-status-pill is-ready";
      pillEl.textContent = "🔵 已配置就绪";
    } else {
      pillEl.className = "tunnel-pill ais-status-pill is-standby";
      pillEl.textContent = "⚪ 待命 (等待首个 gemini_api_key 会话)";
    }
  }

  const metaEl = document.getElementById("ais-meta");
  if (metaEl) {
    if (Number(s.all_calls || 0) > 0) {
      metaEl.textContent = `已识别 ${s.root_thread_count || 0} 个 AI Studio 主会话 · 实时按 cli-*.log authMethod=gemini_api_key 与 gemini-api: 模型剥离`;
    } else if (cfg.status === "ready") {
      metaEl.textContent = `settings.json 已就绪 (${cfg.model_provider || "gemini"}${cfg.active_model ? " / " + cfg.active_model : ""}) · 等待首次 AI Studio API Key 调用`;
    } else {
      metaEl.textContent = "已部署采集与看板（支持 gemini_api_key / ChainedAuth / gemini-api: 模型）；发起 AGY CLI AI Studio 调用后自动展示";
    }
  }

  const winCost = Number(s.est_cost_usd || 0);
  const allCost = Number(s.all_est_cost_usd || 0);
  const sharePct = Number(s.share_of_total_weighted || 0) * 100;
  const customCnt = Array.isArray(cfg.custom_models) ? cfg.custom_models.length : 0;
  const statusLabel =
    cfg.status === "active"
      ? `运行中 (${s.active_terminal_count || 0} 活跃)`
      : cfg.status === "ready"
      ? "已配置就绪"
      : "待命就绪 (0 次调用)";
  const statusColor = cfg.status === "active" ? "var(--green)" : cfg.status === "ready" ? "#2dd4bf" : "var(--text-muted)";

  const statusGrid = document.getElementById("ais-status-grid");
  if (statusGrid) {
    const envNames = Array.isArray(cfg.env_var_names) ? cfg.env_var_names.join(" / ") : "GEMINI_API_KEY / GOOGLE_API_KEY";
    statusGrid.innerHTML = `
      <div class="quota-card">
        <div class="quota-card-top">
          <div class="quota-title"><span class="pool-tag pool-aistudio">API Key</span> CLI Auth 与就绪状态</div>
          <div class="quota-pct" style="color:${statusColor}">${escHtml(statusLabel)}</div>
        </div>
        <div class="quota-foot" style="margin-top:8px">
          <span>配置 provider: <code>${escHtml(cfg.model_provider || "未设置")}</code>${cfg.active_model ? ` · 模型: <code>${escHtml(cfg.active_model)}</code>` : ""}</span>
          <span>环境变量: <code>${escHtml(envNames)}</code>${customCnt > 0 ? ` · 自定义 ${customCnt} 项` : ""} (密钥不入库)</span>
        </div>
      </div>
      <div class="quota-card">
        <div class="quota-card-top">
          <div class="quota-title"><span class="pool-tag pool-aistudio">${isFree ? "Free Tier" : "Paid Tier"}</span> ${isFree ? "免费额度模式 ($0)" : "窗口参考估算费用"}</div>
          <div class="quota-pct" style="color:${isFree ? "var(--text)" : "#2dd4bf"}">${
            isFree
              ? `$0.00 <span style="font-size:12px;font-weight:500;color:var(--text-muted)">(Paid 等值 $${winCost.toFixed(2)})</span>`
              : `$${winCost.toFixed(2)} <span style="font-size:12px;font-weight:500;color:var(--text-muted)">(≈${fmtHkd(winCost)})</span>`
          }</div>
        </div>
        <div class="quota-foot" style="margin-top:8px">
          <span>${
            isFree
              ? `Free Tier 按 $0 计 · 同量 Paid 累计等值: $${allCost.toFixed(2)} (≈${fmtHkd(allCost)})`
              : `累计总估算: $${allCost.toFixed(2)} (≈${fmtHkd(allCost)})`
          }</span>
          <span>窗口 ${Number(s.calls || 0)} 步 / 累计 ${Number(s.all_calls || 0)} 步</span>
        </div>
      </div>
      <div class="quota-card">
        <div class="quota-card-top">
          <div class="quota-title"><span class="pool-tag pool-aistudio">分流</span> 占全局 AGY 消耗比例</div>
          <div class="quota-pct">${sharePct.toFixed(1)}%</div>
        </div>
        <div class="quota-bar-track">
          <div class="quota-bar-fill" style="width:${Math.min(100, sharePct).toFixed(1)}%;background:#14b8a6"></div>
        </div>
        <div class="quota-foot">
          <span>AI Studio ${sharePct.toFixed(1)}%</span>
          <span>订阅 + Vertex ${(100 - sharePct).toFixed(1)}% · 不占订阅配额</span>
        </div>
      </div>
    `;
  }

  renderDiagnostics("diag-aistudio-section", ais.diagnostics || []);

  document.getElementById("ais-kpi-weighted").textContent = fmtTok(
    state.metric === "billable" ? s.billable_tokens : state.metric === "gross" ? s.gross_tokens : s.weighted_tokens
  );
  document.getElementById("ais-kpi-pool-split").textContent = isFree
    ? `Free Tier $0 · Paid 同量等值 ~$${winCost.toFixed(2)} (${fmtHkd(winCost)})`
    : `Paid 参考 ~$${winCost.toFixed(2)} (${fmtHkd(winCost)}) · 累计 $${allCost.toFixed(2)}`;

  document.getElementById("ais-kpi-in").textContent = fmtTok(s.in_tokens);
  document.getElementById("ais-kpi-in-sub").textContent = `未缓存+输出合计: ${fmtTok(s.billable_tokens)}`;

  document.getElementById("ais-kpi-cache").textContent = fmtTok(s.cache_tokens);
  document.getElementById("ais-kpi-cache-hit").textContent =
    `Prompt 缓存命中率: ${fmtPct(s.cache_hit_rate, 1)} · 总吞吐 ${fmtTok(s.gross_tokens)}`;

  document.getElementById("ais-kpi-out").textContent = fmtTok(s.out_tokens);
  document.getElementById("ais-kpi-calls").textContent = `共 ${Number(s.calls || 0).toLocaleString()} 次模型推理步骤`;

  document.getElementById("ais-kpi-active-ctx").textContent = fmtTok(s.active_context_sum);
  document.getElementById("ais-kpi-active-cnt").textContent =
    `${s.active_terminal_count || 0} 个活跃终端 · 单终端最高 ${fmtTok(s.max_active_context)}`;

  const modelSubEl = document.getElementById("ais-model-sub");
  if (modelSubEl) {
    modelSubEl.textContent = isFree
      ? "当前切换为 Free Tier ($0)：受 RPM / TPM / RPD 免费额度限制，括号内保留同量 Paid Tier 等值参考"
      : "Paid Tier 标准单价：Pro $2/$0.2/$12 (>200K $4/$0.4/$18) · Flash $0.5/$0.05/$3 · Flash-Lite $0.25/$0.025/$1.5 (/1M)";
  }

  const costHdrEl = document.getElementById("ais-cost-col-hdr");
  if (costHdrEl) {
    const arrow = state.aisSortBy === "cost" ? (state.aisSortDesc ? " ↓" : " ↑") : "";
    costHdrEl.textContent = (isFree ? "$0 Free (Paid等值)" : "参考费用 (Paid)") + arrow;
  }

  if (state.page === "aistudio") {
    renderTimeline(ais.timeline, winKey, "ais-timeline-chart", "ais-timeline-legend");
  }
  renderAIStudioModels(ais.models || [], isFree);
  renderAIStudioTable(threads, nowSec);
}

export function renderAIStudioTable(threads, nowSec) {
  const tbody = document.getElementById("ais-threads-tbody");
  if (!tbody) return;
  const q = state.aisSearch.trim().toLowerCase();
  const isFree = state.aisBillingTier === "free";

  const counts = {
    all: threads.length,
    active: threads.filter((t) => t.is_active).length,
    subagents: threads.filter((t) => t.subagent_count > 0).length,
    bloated: threads.filter((t) => t.current_context_tokens >= 150000).length,
    gpu: threads.filter((t) => (t.active_gpu_count || 0) > 0).length,
  };
  updatePillCounts(
    "#ais-filter-pills .pill",
    "aisFilter",
    {
      all: "全部会话",
      active: "仅活跃终端",
      subagents: "含子代理/Swarm",
      bloated: "高上下文 (≥150K)",
      gpu: "绑定 GPU",
    },
    counts
  );

  const filtered = threads.filter((t) => {
    if (state.aisFilter === "active" && !t.is_active) return false;
    if (state.aisFilter === "subagents" && t.subagent_count === 0) return false;
    if (state.aisFilter === "bloated" && t.current_context_tokens < 150000) return false;
    if (state.aisFilter === "gpu" && !(t.active_gpu_count > 0)) return false;
    if (q) {
      const hay = [t.title, t.auto_title, t.preview, t.workspace_path, t.id, ...(t.models || []).map((m) => m.model)]
        .join(" ")
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const dir = state.aisSortDesc ? -1 : 1;
  filtered.sort((a, b) => {
    let va = 0,
      vb = 0;
    switch (state.aisSortBy) {
      case "title":
        return dir * (a.title || "").localeCompare(b.title || "");
      case "workspace":
        return dir * (a.workspace_short || "").localeCompare(b.workspace_short || "");
      case "share":
        va = aisThreadShare(a, threads);
        vb = aisThreadShare(b, threads);
        break;
      case "weighted":
        va = metricVal(a.win);
        vb = metricVal(b.win);
        break;
      case "in_tokens":
        va = a.win.in_tokens;
        vb = b.win.in_tokens;
        break;
      case "cache_tokens":
        va = a.win.cache_tokens;
        vb = b.win.cache_tokens;
        break;
      case "out_tokens":
        va = a.win.out_tokens;
        vb = b.win.out_tokens;
        break;
      case "cost":
        va = a.win.est_cost_usd || 0;
        vb = b.win.est_cost_usd || 0;
        break;
      case "context":
        va = a.current_context_tokens;
        vb = b.current_context_tokens;
        break;
      case "calls":
        va = a.win.calls;
        vb = b.win.calls;
        break;
      case "last_active":
        va = a.last_active_epoch;
        vb = b.last_active_epoch;
        break;
      default:
        va = aisThreadShare(a, threads);
        vb = aisThreadShare(b, threads);
    }
    if (va !== vb) return dir * (va - vb);
    return (b.all.weighted || 0) - (a.all.weighted || 0);
  });

  if (filtered.length === 0) {
    const emptyMsg =
      threads.length === 0
        ? "当前尚未检测到 AGY CLI Google AI Studio (authMethod=gemini_api_key / gemini-api:) 会话；统计采集器与看板已就绪，开启 API Key 会话后将自动实时展示。"
        : "没有匹配当前筛选条件的 AI Studio 会话";
    tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;padding:28px;color:var(--text-muted);">${escHtml(emptyMsg)}</td></tr>`;
    return;
  }

  const rowsHtml = [];
  for (const t of filtered) {
    const isExp = state.aisExpandedIds.has(t.id);
    const sh = aisThreadShare(t, threads);
    const shareColor = sh >= 0.3 ? "var(--red)" : sh >= 0.15 ? "var(--amber)" : "#14b8a6";
    const ctx = t.current_context_tokens || 0;
    const ctxCls = ctx >= 180000 ? "ctx-high" : ctx >= 100000 ? "ctx-med" : "ctx-ok";
    const subtitle = t.custom_title && t.auto_title && t.custom_title !== t.auto_title ? t.auto_title : t.preview || t.id;
    const winUsd = Number(t.win.est_cost_usd || 0);
    const allUsd = Number(t.all.est_cost_usd || 0);

    rowsHtml.push(`
      <tr class="thread-row ${isExp ? "expanded" : ""} ${t.pending_approval ? "row-pending-approval" : ""}" tabindex="0" role="button" aria-expanded="${isExp ? "true" : "false"}" data-tid="${escHtml(t.id)}">
        <td>
          <div class="thread-cell">
            <span class="status-dot ${t.is_active ? "active" : "idle"}" title="${t.is_active ? "AI Studio 终端在线 (Presence Lock 活跃)" : "空闲会话"}"></span>
            <div>
              <div class="thread-title-line">
                <span class="thread-name">${escHtml(t.title)}</span>
                ${pendingApprovalBadgeHtml(t.pending_approval)}
                ${t.surface === "desktop" ? `<span class="badge badge-desktop">Desktop</span>` : ""}
                ${gpuBadgeHtml(t)}
                ${t.subagent_count > 0 ? `<span class="badge badge-sub">+${t.subagent_count} 子代理</span>` : ""}
                ${ctx >= 180000 && t.is_active ? `<span class="badge badge-compact">建议 /compact</span>` : ""}
                ${t.burn_rate_per_min >= 20000 ? `<span class="badge badge-rate">🔥 ${fmtTok(t.burn_rate_per_min)}/m</span>` : ""}
              </div>
              <div class="thread-sub" title="${escHtml(subtitle)}">${escHtml(t.short_id)} · ${escHtml(subtitle)}</div>
            </div>
          </div>
        </td>
        <td>
          ${t.workspace_short ? `<span class="ws-badge" title="${escHtml(t.workspace_path)}">${escHtml(t.workspace_short)}</span>` : `<span style="color:var(--text-dim)">—</span>`}
        </td>
        <td class="share-cell">
          <div class="share-wrap">
            <div class="share-track">
              <div class="share-fill" style="width:${Math.min(100, sh * 100).toFixed(1)}%;background:${shareColor}"></div>
            </div>
            <span class="share-pct">${fmtPct(sh, 1)}</span>
          </div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(metricVal(t.win))}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.weighted)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.in_tokens)}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.in_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.cache_tokens)}</div>
          <div class="cell-sub">命中 ${fmtPct(t.cache_hit_rate, 0)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.out_tokens)}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.out_tokens)}</div>
        </td>
        <td class="num" title="${isFree ? `Free Tier $0 · Paid 等值 窗口 $${winUsd.toFixed(2)} (${escHtml(fmtHkd(winUsd))}) · 累计 $${allUsd.toFixed(2)}` : `Paid Tier 估算 窗口 ≈${escHtml(fmtHkd(winUsd))} · 累计 ≈${escHtml(fmtHkd(allUsd))}`}">
          ${
            isFree
              ? `<div class="mono-val" style="color:var(--text)">$0.00</div><div class="cell-sub">Paid $${winUsd.toFixed(2)} / $${allUsd.toFixed(2)}</div>`
              : `<div class="mono-val" style="color:#2dd4bf">$${winUsd.toFixed(2)}</div><div class="cell-sub">累计 $${allUsd.toFixed(2)}</div>`
          }
        </td>
        <td class="num">
          <div class="mono-val ${ctxCls}">
            ${ctx > 0 ? fmtTok(ctx) : "—"}${buildSparklineSvg(t.context_sparkline)}
          </div>
          <div class="cell-sub">峰值 ${fmtTok(t.peak_context_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${t.win.calls}</div>
          <div class="cell-sub">累计 ${t.all.calls}</div>
        </td>
        <td class="num">
          <div class="mono-val" style="color:var(--text-muted)">${fmtAgo(t.last_active_epoch, nowSec)}</div>
        </td>
      </tr>
    `);

    if (isExp) {
      rowsHtml.push(renderDrawerRow(t, nowSec, isFree ? "aistudio_free" : "aistudio_paid"));
    }
  }

  tbody.innerHTML = rowsHtml.join("");

  bindColabJumpButtons(tbody);

  tbody.querySelectorAll(".thread-row").forEach((tr) => {
    bindInteractiveRow(tr, () => {
      const tid = tr.dataset.tid;
      if (state.aisExpandedIds.has(tid)) state.aisExpandedIds.delete(tid);
      else state.aisExpandedIds.add(tid);
      renderAIStudioTable((state.data.aistudio && state.data.aistudio.threads) || [], state.data.generated_at);
    });
  });

  bindCopyButtons(tbody, ".copy-btn");

  tbody.querySelectorAll(".rev-jump-btn").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      actions.jumpToReviewSession(btn.dataset.revId || "");
    });
  });
}

export function cdxThreadShare(t, threads) {
  if (state.metric === "weighted") return t.win.share || 0;
  const sum = (threads || []).reduce((acc, item) => acc + metricVal(item.win), 0);
  return sum > 0 ? metricVal(t.win) / sum : 0;
}

export function renderCodexModels(models) {
  const el = document.getElementById("cdx-model-list");
  if (!el) return;
  if (!models || models.length === 0) {
    el.innerHTML = `<div style="color:var(--text-muted);padding:16px 0;">当前时间窗口内无 Codex 模型调用记录</div>`;
    return;
  }
  el.innerHTML = models
    .map((m, idx) => {
      const color = PALETTE[idx % PALETTE.length];
      const reasonStr = Number(m.reasoning_tokens || 0) > 0 ? ` · 推理 ${fmtTok(m.reasoning_tokens)}` : "";
      return `
        <div class="model-row">
          <div class="model-row-top">
            <span class="model-name"><span class="pool-tag pool-codex">Codex</span> ${escHtml(m.model)}</span>
            <span class="model-stats">${fmtPct(m.share, 1)} · 等效 ${fmtTok(m.weighted)} (${m.calls}步${reasonStr} · ~$${Number(m.est_cost_usd || 0).toFixed(2)} / ${fmtHkd(m.est_cost_usd)})</span>
          </div>
          <div class="model-bar-track">
            <div class="model-bar-fill" style="width:${Math.max(1.5, Number(m.share || 0) * 100).toFixed(1)}%;background:${color}"></div>
          </div>
        </div>
      `;
    })
    .join("");
}

function safeNum(val, fallback = 0) {
  const n = Number(val);
  return Number.isFinite(n) ? n : fallback;
}

function safeInt(val, fallback = 0) {
  return Math.trunc(safeNum(val, fallback));
}

export function renderCodex(cdx, nowSec, winKey) {
  const s = cdx.summary || {};
  const threads = cdx.threads || [];
  const dbArch = cdx.archived_db_only || {};
  const q = cdx.quota || {};
  const qBuckets = Array.isArray(q.buckets) ? q.buckets : [];
  const planBadgeText = q.plan_label || (q.plan_type && q.plan_type !== "custom" ? String(q.plan_type).toUpperCase() : "OpenAI");

  const metaEl = document.getElementById("cdx-meta");
  if (metaEl) {
    if (!cdx.available) {
      metaEl.textContent = "未检测到 ~/.codex 本地会话日志";
    } else {
      const qSyncStr =
        q.available && q.observed_at
          ? `${planBadgeText} · 配额采集于 ${fmtAgo(q.observed_at, nowSec)} · `
          : "";
      metaEl.textContent = `${qSyncStr}Provider: ${cdx.model_provider || "openai"} · 默认模型: ${cdx.default_model || "—"} · ${safeInt(s.root_thread_count)} 个主会话 / ${safeInt(s.total_subagent_runs)} 个子代理`;
    }
  }

  const quotaGridEl = document.getElementById("cdx-quota-grid");
  const capGridEl = document.getElementById("cdx-capacity-grid");

  if (quotaGridEl) {
    if (q.available && qBuckets.length > 0) {
      const cardsHtml = qBuckets.map((b) => {
        const isStale = Boolean(b.is_stale_reset || b.remaining_fraction == null || b.remaining_percent == null);
        const rem = isStale ? 0 : Math.max(0, Math.min(1, safeNum(b.remaining_fraction, 0)));
        const remPct = (rem * 100).toFixed(1);
        const usedPct = safeNum(b.used_percent, (1 - rem) * 100).toFixed(1);
        const barColor = isStale
          ? "var(--amber)"
          : rem < 0.25
          ? "var(--red)"
          : rem < 0.45
          ? "var(--amber)"
          : "var(--green)";
        const est = b.estimate || null;
        const limitReached = Boolean(b.bucket_limit_reached || (b.is_main_pool !== false && q.rate_limit_reached));
        const staleTag =
          !q.is_official_provider
            ? ` <span style="font-size:10.5px;color:var(--amber)">(历史官方快照)</span>`
            : limitReached && !isStale
            ? ` <span style="font-size:10.5px;color:var(--red)">(触发限流)</span>`
            : "";

        let pctRightHtml = `<div class="quota-pct" style="color:${barColor}">${remPct}% <span style="font-size:11px;font-weight:400;color:var(--text-muted)">剩余</span></div>`;
        let barWidthPct = remPct;
        let leftFoot = `已用 ${usedPct}%`;
        let rightFoot = b.reset_time ? fmtResetCountdown(b.reset_time) : "未激活窗口";
        if (b.resets_at && !isStale) {
          rightFoot += ` (${fmtDateTimeShort(b.resets_at)})`;
        }
        if (isStale) {
          pctRightHtml = `<div class="quota-pct" style="color:var(--amber);font-size:13px">已重置 · 待刷新</div>`;
          barWidthPct = "0.0";
          leftFoot = `上周期末已用 ${safeNum(b.recorded_used_percent).toFixed(1)}%`;
          rightFoot = "重置时间已过 · 待新调用同步余量";
        }

        let capHintHtml = "";
        if (est && est.total) {
          capHintHtml = `<div class="quota-cap-hint">
            <span>100% ≈ ${fmtTok(est.total.gross_tokens)} 总 (${fmtTok(est.total.weighted)} 等效 · ~$${safeNum(est.total.est_cost_usd).toFixed(0)})</span>
            <span>余量 ≈ ${fmtTok(est.remaining.gross_tokens)} (~$${safeNum(est.remaining.est_cost_usd).toFixed(0)})</span>
          </div>`;
        } else if (isStale) {
          capHintHtml = `<div class="quota-cap-hint">
            <span>配额重置时间已过</span>
            <span>发起一次官方 Codex 调用后自动刷新快照</span>
          </div>`;
        } else if (est && est.status === "sublimit_unattributed") {
          capHintHtml = `<div class="quota-cap-hint">
            <span>子模型专项独立限额</span>
            <span>不与主订阅池混合反推容量</span>
          </div>`;
        } else if (est && est.status === "idle") {
          capHintHtml = `<div class="quota-cap-hint">
            <span>当前周期已用 &lt;1% (满额待机)</span>
            <span>累计 ≥1% 且 ≥3 步调用后自动反推 100% 容量</span>
          </div>`;
        } else if (q.credits && (q.credits.unlimited || q.credits.has_credits)) {
          const crDesc = q.credits.unlimited
            ? "Credits: Unlimited"
            : `Credits 余额: ${q.credits.balance || "已启用"}`;
          capHintHtml = `<div class="quota-cap-hint"><span>${escHtml(crDesc)}</span></div>`;
        }

        return `
          <div class="quota-card">
            <div class="quota-card-top">
              <div class="quota-title"><span class="pool-tag pool-codex">${escHtml(planBadgeText)}</span> ${escHtml(b.label || "订阅限额")}${staleTag}</div>
              ${pctRightHtml}
            </div>
            <div class="quota-bar-track">
              <div class="quota-bar-fill" style="width:${barWidthPct}%;background:${barColor}"></div>
            </div>
            <div class="quota-foot">
              <span>${escHtml(leftFoot)}</span>
              <span>${escHtml(rightFoot)}</span>
            </div>
            ${capHintHtml}
          </div>
        `;
      });
      quotaGridEl.hidden = false;
      quotaGridEl.innerHTML = cardsHtml.join("");
    } else if (q.available && q.credits && (q.credits.unlimited || q.credits.has_credits)) {
      const crText = q.credits.unlimited
        ? "无限制点数 (Unlimited Credits)"
        : `Credits 余额: ${q.credits.balance || "可用"}`;
      quotaGridEl.hidden = false;
      quotaGridEl.innerHTML = `
        <div class="quota-card">
          <div class="quota-card-top">
            <div class="quota-title"><span class="pool-tag pool-codex">${escHtml(planBadgeText)}</span> 账户额度状态</div>
            <div class="quota-pct" style="color:var(--green)">${escHtml(crText)}</div>
          </div>
        </div>
      `;
    } else {
      const isOfficial = q.is_official_provider !== false;
      const hintMsg = isOfficial
        ? "尚未在本地 ~/.codex/sessions 日志中检测到 OpenAI 订阅 rate_limits 快照；使用官方登录发起一次 Codex 对话后将自动采集并显示剩余配额。"
        : `当前默认 Provider 为第三方自定义接口 (${cdx.model_provider || "custom"})，不返回 ChatGPT 订阅 rate_limits 配额；切换至官方 OpenAI 登录调用后将自动显示剩余百分比。`;
      quotaGridEl.hidden = false;
      quotaGridEl.innerHTML = `<div class="quota-card" style="grid-column: 1 / -1; color: var(--text-muted);">${escHtml(hintMsg)}</div>`;
    }
  }

  if (capGridEl) {
    const pEst = q.available ? q.primary_estimate : null;
    const sEst = q.available ? q.secondary_estimate : null;
    if (!pEst) {
      capGridEl.hidden = true;
      capGridEl.innerHTML = "";
    } else {
      const isWeekly = pEst.window === "weekly";
      const winShort = isWeekly ? "周" : pEst.window === "5h" ? "5h " : "周期";
      const usedCalls = safeInt(pEst.used && pEst.used.calls);
      let pillText = "等待样本";
      let pillCls = "";
      if (pEst.status === "calibrated") {
        pillText = `完整${winShort}实测校准 (${usedCalls}步)`;
        pillCls = "is-calibrated";
      } else if (pEst.status === "partial_window") {
        pillText = `部分周期本地样本校准 (自 ${fmtDateTimeShort(pEst.earliest_openai_epoch)})`;
        pillCls = "is-partial";
      } else if (pEst.status === "quota_stale") {
        pillText = "配额重置点已过 · 待新调用刷新";
        pillCls = "is-warn";
      } else if (pEst.status === "idle") {
        pillText = `本周期 <1% 已用 (满额待机)`;
      } else if (pEst.status === "insufficient_samples") {
        pillText = `本周期样本不足 (${usedCalls}步)`;
        pillCls = "is-warn";
      }

      let metricsHtml = "";
      if (pEst.total) {
        metricsHtml = `
          <div class="cap-metrics">
            <div class="cap-metric-box">
              <div class="cap-metric-k">100% ${escHtml(winShort)}配额总量 (总吞吐)</div>
              <div class="cap-metric-v">${fmtTok(pEst.total.gross_tokens)}</div>
              <div class="cap-metric-sub">计费(未缓存+出) ${fmtTok(pEst.total.billable_tokens)} · 等效 ${fmtTok(pEst.total.weighted)}</div>
            </div>
            <div class="cap-metric-box">
              <div class="cap-metric-k">当前剩余可用 (${(safeNum(pEst.remaining_fraction) * 100).toFixed(1)}%)</div>
              <div class="cap-metric-v" style="color:var(--green)">${fmtTok(pEst.remaining.gross_tokens)}</div>
              <div class="cap-metric-sub">计费 ${fmtTok(pEst.remaining.billable_tokens)} · 等效 ${fmtTok(pEst.remaining.weighted)}</div>
            </div>
            <div class="cap-metric-box">
              <div class="cap-metric-k">100% ${escHtml(winShort)}配额 API 等值</div>
              <div class="cap-metric-v" style="color:#34d399">~$${safeNum(pEst.total.est_cost_usd).toFixed(0)} <span style="font-size:11.5px;font-weight:500;color:var(--text-muted)">(${fmtHkd(pEst.total.est_cost_usd)})</span></div>
              <div class="cap-metric-sub">每 1% ≈ ${fmtTok(pEst.per_1pct.gross_tokens)} 总 / ${fmtTok(pEst.per_1pct.weighted)} 等效 · ~$${safeNum(pEst.per_1pct.est_cost_usd).toFixed(2)}</div>
            </div>
          </div>
        `;
      } else {
        const reasonMsg =
          pEst.status === "quota_stale"
            ? "上次记录的配额重置时间已过，发起一次新的官方 Codex 调用后即可同步新周期实际剩余比例。"
            : pEst.status === "idle"
            ? "本周期当前已用 <1%，产生 ≥1% 订阅消耗后再按百分比反推 100% 总量。"
            : "当前周期内匹配到的已确认官方 OpenAI 订阅调用少于 3 步（已剔除第三方中转及未知来源会话），暂无法稳定外推 100% 总量。";
        metricsHtml = `<div class="cap-metric-box" style="color:var(--text-muted);font-size:11.5px;">${escHtml(reasonMsg)}</div>`;
      }

      const footLines = [];
      if (pEst.used && usedCalls > 0) {
        footLines.push(
          `<div>${escHtml(winShort)}周期截至快照已用 ${(safeNum(pEst.used_fraction) * 100).toFixed(1)}% (${usedCalls} 步官方订阅调用): 总 ${fmtTok(pEst.used.gross_tokens)} = 未缓存 ${fmtTok(pEst.used.in_tokens)} + 缓存读 ${fmtTok(pEst.used.cache_tokens)} + 输出 ${fmtTok(pEst.used.out_tokens)} (缓存命中 ${fmtPct(pEst.used.cache_hit_rate, 1)} · API 等值 ~$${safeNum(pEst.used.est_cost_usd).toFixed(2)})</div>`
        );
      }
      const postCalls = safeInt(pEst.used && pEst.used.post_snapshot_calls);
      if (postCalls > 0) {
        footLines.push(
          `<div style="color:var(--text-dim)">ⓘ 配额快照 (${fmtDateTimeShort(q.observed_at)}) 之后另有 ${postCalls} 步新增调用 (${fmtTok(pEst.used.post_snapshot_gross_tokens)}) 尚未刷新百分比分母，已保持历史校准容量不变。</div>`
        );
      }
      if (sEst && sEst.total) {
        const sName = sEst.window === "5h" ? "5h 滚动配额" : sEst.label || "次级窗口";
        footLines.push(
          `<div>${escHtml(sName)}推算: 100% ≈ ${fmtTok(sEst.total.gross_tokens)} 总 (${fmtTok(sEst.total.billable_tokens)} 计费 / ${fmtTok(sEst.total.weighted)} 等效, ~$${safeNum(sEst.total.est_cost_usd).toFixed(1)}) · 当前余量 ${(safeNum(sEst.remaining_fraction) * 100).toFixed(1)}% ≈ ${fmtTok(sEst.remaining.gross_tokens)}</div>`
        );
      }
      if (pEst.status === "partial_window" && pEst.used && usedCalls > 0) {
        footLines.push(
          `<div style="color:var(--text-dim)">ⓘ 本周期始于 ${fmtDateTimeShort(pEst.window_start_epoch)}，本地最早 OpenAI 会话日志始于 ${fmtDateTimeShort(pEst.earliest_openai_epoch)}（已自动剔除第三方中转调用）；若早期另有云端或已清理调用，真实 100% 容量 ≥ 上述反推值。</div>`
        );
      }

      capGridEl.hidden = false;
      capGridEl.innerHTML = `
        <div class="cap-card">
          <div class="cap-head">
            <div class="cap-title"><span class="pool-tag pool-codex">${escHtml(planBadgeText)}</span> <span>Codex 订阅配额 → Token 总容量与 API 等值换算</span></div>
            <span class="cap-status-pill ${pillCls}">${escHtml(pillText)}</span>
          </div>
          ${metricsHtml}
          ${footLines.length ? `<div class="cap-foot">${footLines.join("")}</div>` : ""}
        </div>
      `;
    }
  }

  const infoEl = document.getElementById("cdx-info-grid");
  if (infoEl) {
    const winUsd = safeNum(s.est_cost_usd);
    const allUsd = safeNum(s.all_est_cost_usd);
    infoEl.innerHTML = `
      <div class="quota-card">
        <div class="quota-card-top">
          <div class="quota-title"><span class="pool-tag pool-codex">${escHtml(cdx.model_provider || "Codex")}</span> 默认配置与进程</div>
          <div class="quota-pct" style="color:#a5b4fc">${safeInt(s.active_terminal_count)} <span style="font-size:11px;font-weight:400;color:var(--text-muted)">活跃 / ${safeInt(s.root_thread_count)}</span></div>
        </div>
        <div class="quota-foot" style="margin-top:8px">
          <span>默认模型: <code>${escHtml(cdx.default_model || "—")}</code></span>
          <span>交互 CLI 进程: ${safeInt(cdx.ps_running_processes)} · 子代理: ${safeInt(s.total_subagent_runs)}</span>
        </div>
      </div>
      <div class="quota-card">
        <div class="quota-card-top">
          <div class="quota-title"><span class="pool-tag pool-codex">USD / HKD</span> 窗口 API 参考等值</div>
          <div class="quota-pct" style="color:#34d399">~$${winUsd.toFixed(2)} <span style="font-size:12px;font-weight:500;color:var(--text-muted)">(${fmtHkd(winUsd)})</span></div>
        </div>
        <div class="quota-foot" style="margin-top:8px">
          <span>累计等值: ~$${allUsd.toFixed(2)} (${fmtHkd(allUsd)})</span>
          <span>按 GPT-6.3/6.2/6.1/5.4 官方价 (&gt;272K 自动加价)</span>
        </div>
      </div>
      <div class="quota-card">
        <div class="quota-card-top">
          <div class="quota-title"><span class="pool-tag pool-codex">SQLite 滚存</span> 已清理历史目录</div>
          <div class="quota-pct">${safeInt(dbArch.count)} <span style="font-size:11px;font-weight:400;color:var(--text-muted)">条 DB 摘要</span></div>
        </div>
        <div class="quota-foot" style="margin-top:8px">
          <span>已清理 JSONL 合计: ${fmtTok(dbArch.total_tokens || 0)} Token</span>
          <span>累计调用: ${safeInt(s.all_calls).toLocaleString()} 步 (${fmtTok(s.all_gross_tokens || 0)})</span>
        </div>
      </div>
    `;
  }

  renderDiagnostics("diag-codex-section", cdx.diagnostics || []);

  const cdxKpiEl = document.getElementById("cdx-kpi-weighted");
  if (cdxKpiEl) {
    cdxKpiEl.textContent = fmtTok(
      state.metric === "billable" ? s.billable_tokens : state.metric === "gross" ? s.gross_tokens : s.weighted_tokens
    );
  }
  const cdxCostSub = document.getElementById("cdx-kpi-cost-sub");
  if (cdxCostSub) {
    cdxCostSub.textContent = `API 等值 ~$${Number(s.est_cost_usd || 0).toFixed(2)} (${fmtHkd(s.est_cost_usd)}) · 累计 ~$${Number(s.all_est_cost_usd || 0).toFixed(2)}`;
  }
  document.getElementById("cdx-kpi-in").textContent = fmtTok(s.in_tokens);
  document.getElementById("cdx-kpi-in-sub").textContent = `未缓存+输出合计: ${fmtTok(s.billable_tokens)}`;
  document.getElementById("cdx-kpi-cache").textContent = fmtTok(s.cache_tokens);
  document.getElementById("cdx-kpi-cache-hit").textContent =
    `缓存命中率: ${fmtPct(s.cache_hit_rate, 1)} · 总吞吐 ${fmtTok(s.gross_tokens)}`;

  document.getElementById("cdx-kpi-out").textContent = fmtTok(s.out_tokens);
  const rTok = Number(s.reasoning_tokens || 0);
  const rPct = Number(s.out_tokens || 0) > 0 ? ((rTok / Number(s.out_tokens)) * 100).toFixed(0) : "0";
  document.getElementById("cdx-kpi-calls").textContent =
    `其中推理 ${fmtTok(rTok)} (${rPct}%) · 共 ${Number(s.calls || 0).toLocaleString()} 步`;

  document.getElementById("cdx-kpi-active-ctx").textContent = fmtTok(s.active_context_sum);
  document.getElementById("cdx-kpi-active-cnt").textContent =
    `${s.active_terminal_count || 0} 个活跃会话 · 单步最高 ${fmtTok(s.max_active_context)}`;

  if (state.page === "codex") {
    renderTimeline(cdx.timeline, winKey, "cdx-timeline-chart", "cdx-timeline-legend");
  }
  renderCodexModels(cdx.models || []);
  renderCodexTable(threads, nowSec);

  const dbEl = document.getElementById("cdx-db-archived");
  if (dbEl) {
    if (Number(dbArch.count || 0) > 0) {
      const modParts = Object.entries(dbArch.by_model || {})
        .sort((a, b) => b[1] - a[1])
        .slice(0, 6)
        .map(([m, tok]) => `${escHtml(m)}: ${fmtTok(tok)}`)
        .join(" · ");
      const topItems = (dbArch.top_threads || [])
        .slice(0, 5)
        .map((x) => `<code>${escHtml(x.id.slice(0, 8))}</code> ${escHtml(x.title)} (${fmtTok(x.tokens_used)}, ${escHtml(x.model)})`)
        .join("  |  ");
      dbEl.hidden = false;
      dbEl.innerHTML = `
        <div><strong>📦 SQLite 早期已清理 JSONL 会话汇总（仅保留 <code>state_5.sqlite</code> 摘要）：</strong>共 ${dbArch.count} 个会话 · 合计 <b>${fmtTok(dbArch.total_tokens)}</b> Token · 最近更新 ${fmtAgo(dbArch.latest_epoch, nowSec)}</div>
        ${modParts ? `<div style="font-family:var(--font-mono);font-size:11px;">模型分布: ${modParts}</div>` : ""}
        ${topItems ? `<div style="font-size:11px;color:var(--text-dim);">高用量历史会话 Top 5: ${topItems}</div>` : ""}
      `;
    } else {
      dbEl.hidden = true;
      dbEl.innerHTML = "";
    }
  }
}

export function renderCodexDrawerRow(t, nowSec) {
  const subSharePct = (Number(t.subagent_all_share || 0) * 100).toFixed(1);
  const selfSharePct = (100 - Number(t.subagent_all_share || 0) * 100).toFixed(1);
  const modelsRows = (t.models || [])
    .map(
      (m) => `
      <tr>
        <td>${escHtml(m.model)}</td>
        <td style="text-align:right">${fmtTok(m.weighted)}</td>
        <td style="text-align:right">${fmtTok(m.in_tokens)}</td>
        <td style="text-align:right">${fmtTok(m.cache_tokens)}</td>
        <td style="text-align:right">${fmtTok(m.out_tokens)}${Number(m.reasoning_tokens || 0) > 0 ? ` (${fmtTok(m.reasoning_tokens)}推)` : ""}</td>
        <td style="text-align:right;color:#34d399">~$${Number(m.est_cost_usd || 0).toFixed(2)}</td>
        <td style="text-align:right">${m.calls}</td>
      </tr>`
    )
    .join("");

  const childrenRows = (t.children || [])
    .map(
      (c) => `
      <tr>
        <td>
          <span style="color:#a5b4fc">${escHtml(c.agent_name)}</span>
          <span style="color:var(--text-dim)"> · ${escHtml(c.id.slice(0, 8))}</span>
        </td>
        <td>L${c.nesting_depth}</td>
        <td>${escHtml(c.top_model)}</td>
        <td style="text-align:right">${fmtTok(c.win.weighted)}</td>
        <td style="text-align:right">${fmtTok(c.all.weighted)}</td>
        <td style="text-align:right;color:#34d399">~$${Number((c.win && c.win.est_cost_usd) || 0).toFixed(2)}</td>
        <td style="text-align:right">${fmtTok(c.last_context_tokens)}</td>
        <td style="text-align:right">${c.win.calls} / ${c.all.calls}</td>
        <td style="text-align:right">${fmtAgo(c.last_active_epoch, nowSec)}</td>
      </tr>`
    )
    .join("");

  return `
    <tr class="drawer-row">
      <td colspan="11">
        <div class="drawer-box">
          <div class="drawer-top">
            <div>
              <strong>Codex 会话 ID:</strong> <code>${escHtml(t.id)}</code>
              ${t.model_provider ? `<span style="margin-left:12px;color:var(--text-muted)">Provider: <code>${escHtml(t.model_provider)}</code></span>` : ""}
              ${t.workspace_path ? `<span style="margin-left:12px;color:var(--text-muted)">路径: <code>${escHtml(t.workspace_path)}</code></span>` : ""}
              <span style="margin-left:12px;color:var(--text-muted)">主会话占比 ${selfSharePct}% / 子代理占比 ${subSharePct}% (累计)</span>
            </div>
            <div class="drawer-actions">
              <button class="btn-mini copy-btn" data-copy="${escHtml(t.resume_cmd || `codex resume ${t.id}`)}">复制恢复命令: codex resume ${escHtml(t.short_id)}…</button>
              <button class="btn-mini copy-btn" data-copy="${escHtml(t.id)}">复制完整 UUID</button>
            </div>
          </div>
          <div class="drawer-grid">
            <div class="drawer-card">
              <h4>当前时间窗口内 Codex 模型明细</h4>
              ${
                modelsRows
                  ? `<table class="sub-table">
                      <thead><tr><th>模型</th><th style="text-align:right">等效</th><th style="text-align:right">未缓存</th><th style="text-align:right">缓存读</th><th style="text-align:right">输出(含推理)</th><th style="text-align:right">API 估算</th><th style="text-align:right">步数</th></tr></thead>
                      <tbody>${modelsRows}</tbody>
                    </table>`
                  : `<div style="color:var(--text-dim);font-size:12px;">该会话在当前时间窗口内暂无新模型步骤（切换至「全部」可查看历史明细）</div>`
              }
            </div>
            <div class="drawer-card">
              <h4>派生的 Subagent 子代理明细 (${t.subagent_count})</h4>
              ${
                childrenRows
                  ? `<div class="sub-scroll">
                      <table class="sub-table">
                        <thead><tr><th>角色 (ID)</th><th>层级</th><th>主模型</th><th style="text-align:right">窗口等效</th><th style="text-align:right">累计等效</th><th style="text-align:right">窗口等值</th><th style="text-align:right">末步上下文</th><th style="text-align:right">步数(窗/总)</th><th style="text-align:right">活跃</th></tr></thead>
                        <tbody>${childrenRows}</tbody>
                      </table>
                    </div>`
                  : `<div style="color:var(--text-dim);font-size:12px;">无派生的子代理会话</div>`
              }
            </div>
          </div>
        </div>
      </td>
    </tr>
  `;
}

export function renderCodexTable(threads, nowSec) {
  const tbody = document.getElementById("cdx-threads-tbody");
  if (!tbody) return;
  const q = state.cdxSearch.trim().toLowerCase();

  const counts = {
    all: threads.length,
    active: threads.filter((t) => t.is_active).length,
    subagents: threads.filter((t) => t.subagent_count > 0).length,
    bloated: threads.filter((t) => t.current_context_tokens >= 180000).length,
    archived: threads.filter((t) => t.archived).length,
  };
  updatePillCounts(
    "#cdx-filter-pills .pill",
    "cdxFilter",
    {
      all: "全部会话",
      active: "活跃会话",
      subagents: "含子代理",
      bloated: "高上下文 (≥180K)",
      archived: "已归档",
    },
    counts
  );

  const filtered = threads.filter((t) => {
    if (state.cdxFilter === "active" && !t.is_active) return false;
    if (state.cdxFilter === "subagents" && t.subagent_count === 0) return false;
    if (state.cdxFilter === "bloated" && t.current_context_tokens < 180000) return false;
    if (state.cdxFilter === "archived" && !t.archived) return false;
    if (q) {
      const hay = [t.title, t.preview, t.workspace_path, t.model_provider, t.id, ...(t.models || []).map((m) => m.model)]
        .join(" ")
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const dir = state.cdxSortDesc ? -1 : 1;
  filtered.sort((a, b) => {
    let va = 0,
      vb = 0;
    switch (state.cdxSortBy) {
      case "title":
        return dir * (a.title || "").localeCompare(b.title || "");
      case "workspace":
        return dir * (a.workspace_short || "").localeCompare(b.workspace_short || "");
      case "share":
        va = cdxThreadShare(a, threads);
        vb = cdxThreadShare(b, threads);
        break;
      case "weighted":
        va = metricVal(a.win);
        vb = metricVal(b.win);
        break;
      case "in_tokens":
        va = a.win.in_tokens;
        vb = b.win.in_tokens;
        break;
      case "cache_tokens":
        va = a.win.cache_tokens;
        vb = b.win.cache_tokens;
        break;
      case "out_tokens":
        va = a.win.out_tokens;
        vb = b.win.out_tokens;
        break;
      case "cost":
        va = a.win.est_cost_usd || 0;
        vb = b.win.est_cost_usd || 0;
        break;
      case "context":
        va = a.current_context_tokens;
        vb = b.current_context_tokens;
        break;
      case "calls":
        va = a.win.calls;
        vb = b.win.calls;
        break;
      case "last_active":
        va = a.last_active_epoch;
        vb = b.last_active_epoch;
        break;
      default:
        va = cdxThreadShare(a, threads);
        vb = cdxThreadShare(b, threads);
    }
    if (va !== vb) return dir * (va - vb);
    return (b.all.weighted || 0) - (a.all.weighted || 0);
  });

  if (filtered.length === 0) {
    tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;padding:28px;color:var(--text-muted);">没有匹配当前筛选条件的 Codex 会话</td></tr>`;
    return;
  }

  const rowsHtml = [];
  for (const t of filtered) {
    const isExp = state.cdxExpandedIds.has(t.id);
    const sh = cdxThreadShare(t, threads);
    const shareColor = sh >= 0.3 ? "var(--red)" : sh >= 0.15 ? "var(--amber)" : "#818cf8";
    const ctx = t.current_context_tokens || 0;
    const ctxCls = ctx >= 272000 ? "ctx-high" : ctx >= 180000 ? "ctx-med" : "ctx-ok";

    rowsHtml.push(`
      <tr class="thread-row ${isExp ? "expanded" : ""}" tabindex="0" role="button" aria-expanded="${isExp ? "true" : "false"}" data-cdx-id="${escHtml(t.id)}">
        <td>
          <div class="thread-cell">
            <span class="status-dot ${t.is_active ? "active" : "idle"}" title="${t.is_active ? "Codex writer lock 活跃或近期写入" : "空闲会话"}"></span>
            <div>
              <div class="thread-title-line">
                <span class="thread-name">${escHtml(t.title)}</span>
                ${t.model_provider ? `<span class="badge badge-desktop">${escHtml(t.model_provider)}</span>` : ""}
                ${gpuBadgeHtml(t)}
                ${t.archived ? `<span class="badge badge-desktop">已归档</span>` : ""}
                ${t.subagent_count > 0 ? `<span class="badge badge-sub">+${t.subagent_count} 子代理</span>` : ""}
                ${t.peak_context_tokens > 272000 ? `<span class="badge badge-compact" title="单步 Prompt 超过 GPT-6 272K 长上下文阈值">&gt;272K 长上下文</span>` : ""}
                ${t.burn_rate_per_min >= 20000 ? `<span class="badge badge-rate">🔥 ${fmtTok(t.burn_rate_per_min)}/m</span>` : ""}
              </div>
              <div class="thread-sub" title="${escHtml(t.preview || t.id)}">${escHtml(t.short_id)} · ${escHtml(t.preview || t.id)}</div>
            </div>
          </div>
        </td>
        <td>
          ${t.workspace_short ? `<span class="ws-badge" title="${escHtml(t.workspace_path)}">${escHtml(t.workspace_short)}</span>` : `<span style="color:var(--text-dim)">—</span>`}
        </td>
        <td class="share-cell">
          <div class="share-wrap">
            <div class="share-track">
              <div class="share-fill" style="width:${Math.min(100, sh * 100).toFixed(1)}%;background:${shareColor}"></div>
            </div>
            <span class="share-pct">${fmtPct(sh, 1)}</span>
          </div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(metricVal(t.win))}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.weighted)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.in_tokens)}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.in_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.cache_tokens)}</div>
          <div class="cell-sub">命中 ${fmtPct(t.cache_hit_rate, 0)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.out_tokens)}</div>
          <div class="cell-sub">${Number(t.win.reasoning_tokens || 0) > 0 ? `推理 ${fmtTok(t.win.reasoning_tokens)}` : `累计 ${fmtTok(t.all.out_tokens)}`}</div>
        </td>
        <td class="num" title="窗口 ≈${escHtml(fmtHkd(t.win.est_cost_usd))} · 累计 ≈${escHtml(fmtHkd(t.all.est_cost_usd))}">
          <div class="mono-val" style="color:#34d399">~$${Number(t.win.est_cost_usd || 0).toFixed(2)}</div>
          <div class="cell-sub">累计 ~$${Number(t.all.est_cost_usd || 0).toFixed(2)}</div>
        </td>
        <td class="num">
          <div class="mono-val ${ctxCls}">
            ${ctx > 0 ? fmtTok(ctx) : "—"}${buildSparklineSvg(t.context_sparkline)}
          </div>
          <div class="cell-sub">峰值 ${fmtTok(t.peak_context_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${t.win.calls}</div>
          <div class="cell-sub">累计 ${t.all.calls}</div>
        </td>
        <td class="num">
          <div class="mono-val" style="color:var(--text-muted)">${fmtAgo(t.last_active_epoch, nowSec)}</div>
        </td>
      </tr>
    `);

    if (isExp) {
      rowsHtml.push(renderCodexDrawerRow(t, nowSec));
    }
  }

  tbody.innerHTML = rowsHtml.join("");

  tbody.querySelectorAll(".thread-row").forEach((tr) => {
    bindInteractiveRow(tr, () => {
      const sid = tr.dataset.cdxId;
      if (state.cdxExpandedIds.has(sid)) state.cdxExpandedIds.delete(sid);
      else state.cdxExpandedIds.add(sid);
      renderCodexTable((state.data.codex && state.data.codex.threads) || [], state.data.generated_at);
    });
  });

  bindColabJumpButtons(tbody);
  bindCopyButtons(tbody, ".copy-btn");
}

export function dshThreadShare(t, threads) {
  if (state.metric === "weighted") return t.win.share || 0;
  const sum = (threads || []).reduce((acc, item) => acc + metricVal(item.win), 0);
  return sum > 0 ? metricVal(t.win) / sum : 0;
}

export function renderDeepSeekModels(models) {
  const el = document.getElementById("dsh-model-list");
  if (!el) return;
  if (!models || models.length === 0) {
    el.innerHTML = `<div style="color:var(--text-muted);padding:16px 0;">当前时间窗口内无 DeepSeek 模型调用记录</div>`;
    return;
  }
  el.innerHTML = models
    .map((m) => {
      const isPro = m.tier === "pro";
      const tag = isPro ? `<span class="pool-tag pool-claude">V4-Pro</span>` : `<span class="pool-tag pool-deepseek">Flash</span>`;
      const fill = isPro ? "#a855f7" : "#06b6d4";
      const splitStr = `峰${m.peak_calls || 0}/谷${m.offpeak_calls || 0}`;
      return `
        <div class="model-row">
          <div class="model-row-top">
            <span class="model-name">${tag} ${escHtml(m.model)}</span>
            <span class="model-stats">${fmtPct(m.share, 1)} · ¥${Number(m.est_cost_cny || 0).toFixed(2)} ($${Number(m.est_cost_usd || 0).toFixed(2)}) · ${m.calls}步 [${splitStr}]</span>
          </div>
          <div class="model-bar-track">
            <div class="model-bar-fill" style="width:${Math.max(1.5, Number(m.share || 0) * 100).toFixed(1)}%;background:${fill}"></div>
          </div>
        </div>
      `;
    })
    .join("");
}

export function renderDeepSeek(dsh, nowSec, winKey) {
  const s = dsh.summary || {};
  const threads = dsh.threads || [];
  const isPeak = Boolean(dsh.is_peak_now);

  const metaEl = document.getElementById("dsh-meta");
  if (metaEl) {
    metaEl.textContent = dsh.available
      ? `已解析 ${s.root_thread_count || 0} 个主会话 / ${s.total_subagent_runs || 0} 个子代理 · 当前北京时间处于${isPeak ? "峰值标准价时段" : "错峰 50% OFF 时段"}`
      : "未检测到 ~/.dsh 本地会话";
  }

  const infoEl = document.getElementById("dsh-info-grid");
  if (infoEl) {
    const winCny = Number(s.est_cost_cny || 0);
    const winUsd = Number(s.est_cost_usd || 0);
    const allCny = Number(s.all_est_cost_cny || 0);
    const allUsd = Number(s.all_est_cost_usd || 0);
    const pkCny = Number(s.peak_cost_cny || 0);
    const offCny = Number(s.offpeak_cost_cny || 0);
    const modelBrief = (dsh.models || []).slice(0, 2).map((m) => `${m.model}: ${m.calls}步`).join(" · ");

    infoEl.innerHTML = `
      <div class="quota-card">
        <div class="quota-card-top">
          <div class="quota-title"><span class="pool-tag pool-deepseek">实时峰谷状态</span> 北京时间电价时段</div>
          <span class="peak-pill ${isPeak ? "is-peak" : "is-offpeak"}">${isPeak ? "🔥 峰值 100% 标准价" : "🌙 错峰 50% OFF 半价"}</span>
        </div>
        <div class="quota-foot" style="margin-top:8px">
          <span>峰值: 周一至五 09:00-12:00 &amp; 14:00-18:00</span>
          <span>${s.active_terminal_count || 0} 活跃 / ${s.root_thread_count || 0} 主 · ${s.total_subagent_runs || 0} 子</span>
        </div>
      </div>
      <div class="quota-card">
        <div class="quota-card-top">
          <div class="quota-title"><span class="pool-tag pool-deepseek">CNY / USD</span> 窗口与历史账单</div>
          <div class="quota-pct" style="color:var(--accent)">¥${winCny.toFixed(2)} <span style="font-size:12px;font-weight:500;color:var(--text-muted)">($${winUsd.toFixed(2)})</span></div>
        </div>
        <div class="quota-foot" style="margin-top:8px">
          <span>峰值 ¥${pkCny.toFixed(2)} (${s.peak_calls || 0}步) · 错峰 ¥${offCny.toFixed(2)} (${s.offpeak_calls || 0}步)</span>
          <span>累计: ¥${allCny.toFixed(2)} ($${allUsd.toFixed(2)})</span>
        </div>
      </div>
      <div class="quota-card">
        <div class="quota-card-top">
          <div class="quota-title"><span class="pool-tag pool-deepseek">Harness</span> 存储与缓存效率</div>
          <div class="quota-pct">${fmtPct(s.cache_hit_rate, 1)} <span style="font-size:11px;font-weight:400;color:var(--text-muted)">缓存命中</span></div>
        </div>
        <div class="quota-foot" style="margin-top:8px">
          <span>累计步数: ${Number(s.all_calls || 0).toLocaleString()} (${fmtTok(s.all_gross_tokens || 0)})</span>
          <span>${escHtml(modelBrief || "暂无调用")}</span>
        </div>
      </div>
    `;
  }

  const winCny = Number(s.est_cost_cny || 0);
  const winUsd = Number(s.est_cost_usd || 0);
  const allCny = Number(s.all_est_cost_cny || 0);
  document.getElementById("dsh-kpi-cost").textContent = `¥${winCny.toFixed(2)}`;
  document.getElementById("dsh-kpi-cost-sub").textContent = `≈$${winUsd.toFixed(2)} (${fmtHkd(winUsd)}) · 累计 ¥${allCny.toFixed(2)}`;

  document.getElementById("dsh-kpi-in").textContent = fmtTok(s.in_tokens);
  document.getElementById("dsh-kpi-in-sub").textContent =
    `计费(未缓存+出): ${fmtTok(s.billable_tokens)} · 等效 ${fmtTok(s.weighted_tokens)}`;

  document.getElementById("dsh-kpi-cache").textContent = fmtTok(s.cache_tokens);
  document.getElementById("dsh-kpi-cache-hit").textContent =
    `缓存命中率: ${fmtPct(s.cache_hit_rate, 1)} · 总吞吐 ${fmtTok(s.gross_tokens)}`;

  document.getElementById("dsh-kpi-out").textContent = fmtTok(s.out_tokens);
  document.getElementById("dsh-kpi-calls").textContent =
    `共 ${Number(s.calls || 0).toLocaleString()} 步 (峰 ${s.peak_calls || 0} · 谷 ${s.offpeak_calls || 0})`;

  document.getElementById("dsh-kpi-active-ctx").textContent = fmtTok(s.active_context_sum);
  document.getElementById("dsh-kpi-active-cnt").textContent =
    `${s.active_terminal_count || 0} 个活跃会话 · 单步最高 ${fmtTok(s.max_active_context)}`;

  if (state.page === "deepseek") {
    renderTimeline(dsh.timeline, winKey, "dsh-timeline-chart", "dsh-timeline-legend");
  }
  renderDeepSeekModels(dsh.models || []);
  renderDeepSeekTable(threads, nowSec);
}

export function renderDeepSeekDrawerRow(t, nowSec) {
  const subSharePct = (Number(t.subagent_all_share || 0) * 100).toFixed(1);
  const selfSharePct = (100 - Number(t.subagent_all_share || 0) * 100).toFixed(1);
  const modelsRows = (t.models || [])
    .map(
      (m) => `
      <tr>
        <td>${escHtml(m.model)}</td>
        <td style="text-align:right">${fmtTok(m.in_tokens)}</td>
        <td style="text-align:right">${fmtTok(m.cache_tokens)}</td>
        <td style="text-align:right">${fmtTok(m.out_tokens)}</td>
        <td style="text-align:right;color:#22d3ee">¥${Number(m.est_cost_cny || 0).toFixed(2)} / $${Number(m.est_cost_usd || 0).toFixed(2)}</td>
        <td style="text-align:right">${m.peak_calls || 0}峰 / ${m.offpeak_calls || 0}谷</td>
      </tr>`
    )
    .join("");

  const childrenRows = (t.children || [])
    .map(
      (c) => `
      <tr>
        <td>
          <span style="color:#22d3ee">${escHtml(c.agent_name)}</span>
          <span style="color:var(--text-dim)"> · ${escHtml(c.id.slice(0, 8))}</span>
        </td>
        <td>L${c.nesting_depth}</td>
        <td>${escHtml(c.top_model)}</td>
        <td style="text-align:right">${fmtTok(c.win.weighted)}</td>
        <td style="text-align:right;color:#22d3ee">¥${Number((c.win && c.win.est_cost_cny) || 0).toFixed(2)}</td>
        <td style="text-align:right">${fmtTok(c.last_context_tokens)}</td>
        <td style="text-align:right">${c.win.calls} / ${c.all.calls}</td>
        <td style="text-align:right">${fmtAgo(c.last_active_epoch, nowSec)}</td>
      </tr>`
    )
    .join("");

  return `
    <tr class="drawer-row">
      <td colspan="11">
        <div class="drawer-box">
          <div class="drawer-top">
            <div>
              <strong>DeepSeek 会话 ID:</strong> <code>${escHtml(t.id)}</code>
              ${t.provider ? `<span style="margin-left:12px;color:var(--text-muted)">Provider: <code>${escHtml(t.provider)}</code></span>` : ""}
              ${t.workspace_path ? `<span style="margin-left:12px;color:var(--text-muted)">路径: <code>${escHtml(t.workspace_path)}</code></span>` : ""}
              <span style="margin-left:12px;color:var(--text-muted)">主会话占比 ${selfSharePct}% / 子代理占比 ${subSharePct}% (累计)</span>
            </div>
            <div class="drawer-actions">
              <button class="btn-mini copy-btn" data-copy="${escHtml(t.resume_cmd || `dsh tui --resume ${t.id}`)}">复制恢复命令: ${escHtml(t.resume_cmd || `dsh tui --resume ${t.short_id}`)}</button>
              <button class="btn-mini copy-btn" data-copy="${escHtml(t.id)}">复制 UUID</button>
            </div>
          </div>
          <div class="drawer-grid">
            <div class="drawer-card">
              <h4>当前时间窗口内 DeepSeek 模型与峰谷费用明细</h4>
              ${
                modelsRows
                  ? `<table class="sub-table">
                      <thead><tr><th>模型</th><th style="text-align:right">未缓存</th><th style="text-align:right">缓存读</th><th style="text-align:right">输出</th><th style="text-align:right">费用 (CNY/USD)</th><th style="text-align:right">峰 / 谷步数</th></tr></thead>
                      <tbody>${modelsRows}</tbody>
                    </table>`
                  : `<div style="color:var(--text-dim);font-size:12px;">该会话在当前时间窗口内暂无新模型步骤（切换至「全部」可查看历史明细）</div>`
              }
            </div>
            <div class="drawer-card">
              <h4>派生的 Subagent 子代理明细 (${t.subagent_count})</h4>
              ${
                childrenRows
                  ? `<div class="sub-scroll">
                      <table class="sub-table">
                        <thead><tr><th>角色 (ID)</th><th>层级</th><th>主模型</th><th style="text-align:right">窗口等效</th><th style="text-align:right">窗口费用</th><th style="text-align:right">末步上下文</th><th style="text-align:right">步数(窗/总)</th><th style="text-align:right">活跃</th></tr></thead>
                        <tbody>${childrenRows}</tbody>
                      </table>
                    </div>`
                  : `<div style="color:var(--text-dim);font-size:12px;">无派生的子代理会话</div>`
              }
            </div>
          </div>
        </div>
      </td>
    </tr>
  `;
}

export function renderDeepSeekTable(threads, nowSec) {
  const tbody = document.getElementById("dsh-threads-tbody");
  if (!tbody) return;
  const q = state.dshSearch.trim().toLowerCase();

  const counts = {
    all: threads.length,
    active: threads.filter((t) => t.is_active).length,
    subagents: threads.filter((t) => t.subagent_count > 0).length,
    archived: threads.filter((t) => t.archived).length,
  };
  updatePillCounts(
    "#dsh-filter-pills .pill",
    "dshFilter",
    {
      all: "全部会话",
      active: "活跃会话",
      subagents: "含子代理",
      archived: "已归档",
    },
    counts
  );

  const filtered = threads.filter((t) => {
    if (state.dshFilter === "active" && !t.is_active) return false;
    if (state.dshFilter === "subagents" && t.subagent_count === 0) return false;
    if (state.dshFilter === "archived" && !t.archived) return false;
    if (q) {
      const hay = [t.title, t.workspace_path, t.provider, t.id, ...(t.models || []).map((m) => m.model)]
        .join(" ")
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const dir = state.dshSortDesc ? -1 : 1;
  filtered.sort((a, b) => {
    let va = 0,
      vb = 0;
    switch (state.dshSortBy) {
      case "title":
        return dir * (a.title || "").localeCompare(b.title || "");
      case "workspace":
        return dir * (a.workspace_short || "").localeCompare(b.workspace_short || "");
      case "share":
        va = dshThreadShare(a, threads);
        vb = dshThreadShare(b, threads);
        break;
      case "weighted":
        va = metricVal(a.win);
        vb = metricVal(b.win);
        break;
      case "in_tokens":
        va = a.win.in_tokens;
        vb = b.win.in_tokens;
        break;
      case "cache_tokens":
        va = a.win.cache_tokens;
        vb = b.win.cache_tokens;
        break;
      case "out_tokens":
        va = a.win.out_tokens;
        vb = b.win.out_tokens;
        break;
      case "cost":
        va = a.win.est_cost_cny || a.win.est_cost_usd || 0;
        vb = b.win.est_cost_cny || b.win.est_cost_usd || 0;
        break;
      case "context":
        va = a.current_context_tokens;
        vb = b.current_context_tokens;
        break;
      case "calls":
        va = a.win.calls;
        vb = b.win.calls;
        break;
      case "last_active":
        va = a.last_active_epoch;
        vb = b.last_active_epoch;
        break;
      default:
        va = dshThreadShare(a, threads);
        vb = dshThreadShare(b, threads);
    }
    if (va !== vb) return dir * (va - vb);
    return (b.all.weighted || 0) - (a.all.weighted || 0);
  });

  if (filtered.length === 0) {
    tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;padding:28px;color:var(--text-muted);">没有匹配当前筛选条件的 DeepSeek 会话</td></tr>`;
    return;
  }

  const rowsHtml = [];
  for (const t of filtered) {
    const isExp = state.dshExpandedIds.has(t.id);
    const sh = dshThreadShare(t, threads);
    const shareColor = sh >= 0.3 ? "var(--red)" : sh >= 0.15 ? "var(--amber)" : "#22d3ee";
    const ctx = t.current_context_tokens || 0;
    const ctxCls = ctx >= 100000 ? "ctx-high" : ctx >= 64000 ? "ctx-med" : "ctx-ok";

    rowsHtml.push(`
      <tr class="thread-row ${isExp ? "expanded" : ""}" tabindex="0" role="button" aria-expanded="${isExp ? "true" : "false"}" data-dsh-id="${escHtml(t.id)}">
        <td>
          <div class="thread-cell">
            <span class="status-dot ${t.is_active ? "active" : "idle"}" title="${t.is_active ? "DeepSeek session.lock 活跃或近期写入" : "空闲会话"}"></span>
            <div>
              <div class="thread-title-line">
                <span class="thread-name">${escHtml(t.title)}</span>
                ${t.pinned ? `<span class="badge badge-sub">置顶</span>` : ""}
                ${gpuBadgeHtml(t)}
                ${t.archived ? `<span class="badge badge-desktop">已归档</span>` : ""}
                ${t.subagent_count > 0 ? `<span class="badge badge-sub">+${t.subagent_count} 子代理</span>` : ""}
                ${t.burn_rate_per_min >= 20000 ? `<span class="badge badge-rate">🔥 ${fmtTok(t.burn_rate_per_min)}/m</span>` : ""}
              </div>
              <div class="thread-sub" title="${escHtml(t.id)}">${escHtml(t.short_id)} · ${escHtml(t.provider || "deepseek-account")}</div>
            </div>
          </div>
        </td>
        <td>
          ${t.workspace_short ? `<span class="ws-badge" title="${escHtml(t.workspace_path)}">${escHtml(t.workspace_short)}</span>` : `<span style="color:var(--text-dim)">—</span>`}
        </td>
        <td class="share-cell">
          <div class="share-wrap">
            <div class="share-track">
              <div class="share-fill" style="width:${Math.min(100, sh * 100).toFixed(1)}%;background:${shareColor}"></div>
            </div>
            <span class="share-pct">${fmtPct(sh, 1)}</span>
          </div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(metricVal(t.win))}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.weighted)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.in_tokens)}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.in_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.cache_tokens)}</div>
          <div class="cell-sub">命中 ${fmtPct(t.cache_hit_rate, 0)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(t.win.out_tokens)}</div>
          <div class="cell-sub">累计 ${fmtTok(t.all.out_tokens)}</div>
        </td>
        <td class="num" title="窗口 ≈${escHtml(fmtHkd(t.win.est_cost_usd))} · 峰值 ¥${Number(t.win.peak_cost_cny || 0).toFixed(2)} · 错峰 ¥${Number(t.win.offpeak_cost_cny || 0).toFixed(2)}">
          <div class="mono-val" style="color:#22d3ee">¥${Number(t.win.est_cost_cny || 0).toFixed(2)} <span style="font-size:11px;color:var(--text-muted)">($${Number(t.win.est_cost_usd || 0).toFixed(2)})</span></div>
          <div class="cell-sub">累计 ¥${Number(t.all.est_cost_cny || 0).toFixed(2)}</div>
        </td>
        <td class="num">
          <div class="mono-val ${ctxCls}">
            ${ctx > 0 ? fmtTok(ctx) : "—"}${buildSparklineSvg(t.context_sparkline)}
          </div>
          <div class="cell-sub">峰值 ${fmtTok(t.peak_context_tokens)}</div>
        </td>
        <td class="num">
          <div class="mono-val">${t.win.calls}</div>
          <div class="cell-sub">峰 ${t.win.peak_calls || 0} / 谷 ${t.win.offpeak_calls || 0} · 累 ${t.all.calls}</div>
        </td>
        <td class="num">
          <div class="mono-val" style="color:var(--text-muted)">${fmtAgo(t.last_active_epoch, nowSec)}</div>
        </td>
      </tr>
    `);

    if (isExp) {
      rowsHtml.push(renderDeepSeekDrawerRow(t, nowSec));
    }
  }

  tbody.innerHTML = rowsHtml.join("");

  tbody.querySelectorAll(".thread-row").forEach((tr) => {
    bindInteractiveRow(tr, () => {
      const sid = tr.dataset.dshId;
      if (state.dshExpandedIds.has(sid)) state.dshExpandedIds.delete(sid);
      else state.dshExpandedIds.add(sid);
      renderDeepSeekTable((state.data.deepseek && state.data.deepseek.threads) || [], state.data.generated_at);
    });
  });

  bindColabJumpButtons(tbody);
  bindCopyButtons(tbody, ".copy-btn");
}
