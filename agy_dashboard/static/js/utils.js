import { PALETTE, DEFAULT_USD_TO_HKD, state, actions } from "./state.js";

export async function copyTextSafe(text) {
  const str = String(text ?? "");
  if (!str) return false;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(str);
      return true;
    } catch (_) {
      // Fallback below
    }
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = str;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return Boolean(ok);
  } catch (_) {
    return false;
  }
}

export function debounce(fn, waitMs = 180) {
  let timer = null;
  return (...args) => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      fn(...args);
    }, waitMs);
  };
}

export function hideChartTooltip() {
  const tip = document.getElementById("chart-tooltip");
  if (tip) tip.hidden = true;
}

export function bindInteractiveRow(el, onActivate) {
  if (!el) return;
  el.addEventListener("click", (ev) => {
    if (ev.target !== el && ev.target.closest("a, button, input, select, textarea")) {
      return;
    }
    onActivate();
  });
  el.addEventListener("keydown", (ev) => {
    if (ev.key !== "Enter" && ev.key !== " ") return;
    if (ev.target !== el && ev.target.closest("a, button, input, select, textarea")) {
      return;
    }
    ev.preventDefault();
    onActivate();
  });
}

export function bindCopyButtons(container, selector = ".copy-btn", failLabel = "复制失败") {
  if (!container) return;
  container.querySelectorAll(selector).forEach((btn) => {
    btn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const ok = await copyTextSafe(btn.dataset.copy || "");
      const orig = btn.textContent;
      btn.textContent = ok ? "✓ 已复制" : failLabel;
      setTimeout(() => (btn.textContent = orig), 1200);
    });
  });
}

export function bindColabJumpButtons(container) {
  if (!container) return;
  container.querySelectorAll(".goto-colab-btn").forEach((el) => {
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      actions.switchPage("colab");
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  });
}

export function updatePillCounts(selector, datasetKey, labelMap, counts) {
  document.querySelectorAll(selector).forEach((btn) => {
    const f = btn.dataset[datasetKey];
    const baseText = labelMap[f];
    if (baseText !== undefined) {
      btn.textContent = `${baseText} (${counts[f] ?? 0})`;
    }
  });
}

export function safePortalHref(raw) {
  const u = String(raw || "").trim();
  if (u.startsWith("https://") || u.startsWith("http://")) return u;
  return "";
}

export function fmtTok(n) {
  const v = Number(n || 0);
  if (v >= 1e9) return (v / 1e9).toFixed(2) + "B";
  if (v >= 1e6) return (v / 1e6).toFixed(2) + "M";
  if (v >= 1e3) return (v / 1e3).toFixed(1) + "K";
  return Math.round(v).toString();
}

export function fmtPct(frac, digits = 1) {
  return (Number(frac || 0) * 100).toFixed(digits) + "%";
}

export function fmtHkd(usd) {
  const rate =
    (state.data &&
      state.data.vertex &&
      state.data.vertex.summary &&
      Number(state.data.vertex.summary.usd_to_hkd)) ||
    DEFAULT_USD_TO_HKD;
  return `HK$${Math.round(Number(usd || 0) * rate).toLocaleString()}`;
}

export function fmtDur(sec) {
  const s = Math.max(0, Math.floor(Number(sec || 0)));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h >= 24) {
    const d = Math.floor(h / 24);
    return `${d}d ${h % 24}h`;
  }
  return `${h}h ${m}m`;
}

export function fmtAgo(epoch, nowSec) {
  if (!epoch || epoch <= 0) return "—";
  const diff = Math.max(0, nowSec - epoch);
  if (diff < 60) return `${diff}s 前`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m 前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h 前`;
  return `${Math.floor(diff / 86400)}d 前`;
}

export function fmtResetCountdown(isoStr) {
  if (!isoStr || isoStr.startsWith("1970-")) return "未激活窗口";
  const target = new Date(isoStr).getTime();
  const diffMs = target - Date.now();
  if (isNaN(target) || diffMs <= 0) return "即将重置";
  const mins = Math.floor(diffMs / 60000);
  const d = Math.floor(mins / 1440);
  const h = Math.floor((mins % 1440) / 60);
  const m = mins % 60;
  if (d > 0) return `${d}d ${h}h 后重置`;
  if (h > 0) return `${h}h ${m}m 后重置`;
  return `${m}m 后重置`;
}

export function escHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export function provBadgeHtml(prov) {
  if (prov === "subscription") {
    return `<span class="prov-badge prov-sub">订阅</span>`;
  }
  if (prov === "vertex") {
    return `<span class="prov-badge prov-vtx">Vertex</span>`;
  }
  if (prov === "aistudio") {
    return `<span class="prov-badge prov-ais">AI Studio</span>`;
  }
  if (prov === "codex") {
    return `<span class="prov-badge prov-cdx">Codex</span>`;
  }
  if (prov === "deepseek") {
    return `<span class="prov-badge prov-dsh">DeepSeek</span>`;
  }
  if (prov === "mixed") {
    return `<span class="prov-badge prov-mix">混合</span>`;
  }
  return "";
}

export function gpuBadgeHtml(t) {
  if (!t.active_gpu_summary) return "";
  const gpus = Array.isArray(t.colab_gpus) ? t.colab_gpus : [];
  const tipLines = gpus.map(
    (g) =>
      `${g.name || "?"} (${g.accelerator || "GPU"} ${g.shape || ""}): ${Number(
        g.est_ccu_per_hr || 0
      ).toFixed(2)} CCU/h`
  );
  const tip =
    (tipLines.length ? tipLines.join("\n") + "\n" : "") +
    "点击切换至 Colab GPU 分页查看实例详情";
  const totalRate = gpus.reduce(
    (acc, g) => acc + Number(g.est_ccu_per_hr || 0),
    0
  );
  const rateSuffix = totalRate > 0 ? ` · ${totalRate.toFixed(2)} CCU/h` : "";
  return `<span class="badge badge-gpu goto-colab-btn" title="${escHtml(tip)}">🖥️ ${escHtml(
    t.active_gpu_summary
  )}${escHtml(rateSuffix)}</span>`;
}

export function metricVal(winObj) {
  if (!winObj) return 0;
  if (state.metric === "billable") return winObj.billable_tokens || 0;
  if (state.metric === "gross") return winObj.gross_tokens || 0;
  return winObj.weighted || 0;
}

export function buildSparklineSvg(points, width = 64, height = 18) {
  if (!points || points.length < 2) return "";
  const maxP = Math.max(1, ...points);
  const minP = Math.min(...points);
  const span = Math.max(0.01, maxP - minP);
  const coords = points
    .map((v, idx) => {
      const x = (idx / (points.length - 1)) * width;
      const y = height - 2 - ((v - minP) / span) * (height - 4);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  const stroke = maxP >= 180000 ? "#ef4444" : maxP >= 100000 ? "#f59e0b" : "#38bdf8";
  return `<svg width="${width}" height="${height}" style="vertical-align:middle;margin-left:5px;"><polyline fill="none" stroke="${stroke}" stroke-width="1.5" points="${coords}" /></svg>`;
}

export function pendingApprovalBadgeHtml(pa) {
  if (!pa) return "";
  const surfaced = Number(pa.surfaced_at || 0);
  const liveWait = surfaced > 0 ? Math.max(0, Math.floor(Date.now() / 1000) - surfaced) : 0;
  const waitS = Math.max(Number(pa.wait_sec || 0), liveWait);
  const stepStr = Number(pa.step_idx || 0) > 0 ? ` · Step ${Number(pa.step_idx)}` : "";
  const tip = `检测到终端暂停在 Surfacing tool confirmation: ${pa.tool_name || "Tool"}${stepStr}，已等待 ${fmtDur(waitS)}；请在终端确认工具权限`;
  return `<span class="badge badge-approval" title="${escHtml(tip)}">⏳ 待审批 (${escHtml(pa.tool_name || "Tool")})</span>`;
}

export function pad2(n) {
  return String(n).padStart(2, "0");
}

export function isSameLocalDay(epA, epB) {
  if (!epA || !epB) return false;
  const da = new Date(Number(epA) * 1000);
  const db = new Date(Number(epB) * 1000);
  return (
    da.getFullYear() === db.getFullYear() &&
    da.getMonth() === db.getMonth() &&
    da.getDate() === db.getDate()
  );
}

export function fmtClockSec(epoch, withDate = false) {
  if (!epoch || Number(epoch) <= 0) return "";
  const d = new Date(Number(epoch) * 1000);
  if (isNaN(d.getTime())) return "";
  const hms = `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  if (!withDate) return hms;
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${hms}`;
}

export function fmtFullDateTime(epoch) {
  if (!epoch || Number(epoch) <= 0) return "";
  const d = new Date(Number(epoch) * 1000);
  if (isNaN(d.getTime())) return "";
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

export function formatLcStepTimeText(st, job, nowSec) {
  const sEp = Number(st && st.started_epoch ? st.started_epoch : 0);
  const eEp = Number(st && st.ended_epoch ? st.ended_epoch : 0);
  const refNow = Number(nowSec || 0) || Math.floor(Date.now() / 1000);
  const isLiveStep =
    st &&
    (st.status === "active" ||
      st.status === "hold" ||
      (Boolean(job && job.is_live) && (st.key === "exp_finish" || st.status === "warn")));
  if (sEp > 0 && eEp > 0) {
    const sameDayEnd = isSameLocalDay(sEp, eEp);
    const needStartDate = !isSameLocalDay(sEp, refNow) || !sameDayEnd;
    const sTxt = fmtClockSec(sEp, needStartDate);
    const eTxt = fmtClockSec(eEp, !sameDayEnd);
    return `${sTxt} → ${eTxt}`;
  }
  if (sEp > 0) {
    const needDate = !isSameLocalDay(sEp, refNow);
    const sTxt = fmtClockSec(sEp, needDate);
    if (isLiveStep) {
      return st.status === "hold" ? `${sTxt} → 暖保留中` : `${sTxt} → 进行中`;
    }
    return `始 ${sTxt}`;
  }
  if (eEp > 0) {
    const needDate = !isSameLocalDay(eEp, refNow);
    return `止 ${fmtClockSec(eEp, needDate)}`;
  }
  return "";
}

export function fmtDateTimeShort(epoch) {
  if (!epoch || epoch <= 0) return "—";
  return new Date(epoch * 1000).toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function fmtBytesCompact(b) {
  const n = Number(b || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GiB`;
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MiB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KiB`;
  return `${Math.round(n)} B`;
}

export function renderDiagnostics(elemId, list) {
  const sec = document.getElementById(elemId);
  if (!sec) return;
  if (!list || list.length === 0) {
    sec.hidden = true;
    sec.innerHTML = "";
    return;
  }
  sec.hidden = false;
  sec.innerHTML = list
    .map((item) => {
      const icon =
        item.severity === "high"
          ? "🚨"
          : item.severity === "medium"
          ? "⚠️"
          : "💡";
      return `
        <div class="diag-card sev-${escHtml(item.severity)}">
          <div class="diag-icon">${icon}</div>
          <div>
            <div class="diag-title">${escHtml(item.title)}</div>
            <div class="diag-detail">${escHtml(item.detail)}</div>
          </div>
        </div>
      `;
    })
    .join("");
}

export function renderTimeline(
  tl,
  winKey,
  chartId = "timeline-chart",
  legId = "timeline-legend"
) {
  const wrap = document.getElementById(chartId);
  const legEl = document.getElementById(legId);
  if (!wrap || !legEl) return;
  const buckets = (tl && tl.buckets) || [];
  const series = [...((tl && tl.series) || []), { id: "__other__", title: "其他会话" }];
  const colorMap = {};
  series.forEach((s, idx) => {
    colorMap[s.id] = PALETTE[idx % PALETTE.length];
  });

  legEl.innerHTML = series
    .filter((s) =>
      buckets.some((b) => b.by_thread && b.by_thread[s.id] > 0)
    )
    .map(
      (s) => `
      <span class="legend-item">
        <span class="legend-swatch" style="background:${colorMap[s.id]}"></span>
        ${escHtml(s.title.length > 16 ? s.title.slice(0, 15) + "…" : s.title)}
      </span>`
    )
    .join("");

  const W = Math.max(480, wrap.clientWidth || 680);
  const H = 220;
  const padL = 48;
  const padR = 12;
  const padT = 10;
  const padB = 28;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const getBucketMetric = (b) => {
    if (state.metric === "billable") return (b.in_tokens || 0) + (b.out_tokens || 0);
    if (state.metric === "gross")
      return (b.in_tokens || 0) + (b.cache_tokens || 0) + (b.out_tokens || 0);
    return b.weighted || 0;
  };

  const maxVal = Math.max(1, ...buckets.map(getBucketMetric));
  const n = Math.max(1, buckets.length);
  const stepW = plotW / n;
  const barW = Math.max(4, stepW * 0.72);

  let gridSvg = "";
  for (let g = 0; g <= 3; g++) {
    const frac = g / 3;
    const y = padT + plotH * (1 - frac);
    const val = maxVal * frac;
    gridSvg += `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="rgba(255,255,255,0.06)" />
      <text x="${padL - 6}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#5d6d87" font-size="10.5" font-family="monospace">${fmtTok(val)}</text>
    `;
  }

  let barsSvg = "";
  let xLabelsSvg = "";
  const labelStride = Math.max(1, Math.ceil(n / 6));

  buckets.forEach((b, i) => {
    const x = padL + i * stepW + (stepW - barW) / 2;
    const totalMetric = getBucketMetric(b);

    if (totalMetric > 0) {
      if (state.metric === "weighted" && b.by_thread) {
        let yCursor = padT + plotH;
        series.forEach((s) => {
          const v = b.by_thread[s.id] || 0;
          if (v <= 0) return;
          const h = (v / maxVal) * plotH;
          yCursor -= h;
          barsSvg += `<rect class="tl-bar" data-idx="${i}" x="${x.toFixed(1)}" y="${yCursor.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1, h).toFixed(1)}" fill="${colorMap[s.id]}" rx="1.5" />`;
        });
      } else {
        const h = (totalMetric / maxVal) * plotH;
        barsSvg += `<rect class="tl-bar" data-idx="${i}" x="${x.toFixed(1)}" y="${(padT + plotH - h).toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1, h).toFixed(1)}" fill="#38bdf8" rx="2" />`;
      }
    }

    barsSvg += `<rect class="tl-hit" data-idx="${i}" x="${(padL + i * stepW).toFixed(1)}" y="${padT}" width="${stepW.toFixed(1)}" height="${plotH}" fill="transparent" />`;

    if (i % labelStride === 0 || i === n - 1) {
      const dObj = new Date(b.ts * 1000);
      const lbl =
        winKey === "7d" || winKey === "all"
          ? `${dObj.getMonth() + 1}/${dObj.getDate()} ${String(dObj.getHours()).padStart(2, "0")}:00`
          : `${String(dObj.getHours()).padStart(2, "0")}:${String(dObj.getMinutes()).padStart(2, "0")}`;
      xLabelsSvg += `<text x="${(x + barW / 2).toFixed(1)}" y="${H - 8}" text-anchor="middle" fill="#5d6d87" font-size="10.5" font-family="monospace">${lbl}</text>`;
    }
  });

  wrap.innerHTML = `<svg width="100%" height="${H}" viewBox="0 0 ${W} ${H}">${gridSvg}${barsSvg}${xLabelsSvg}</svg>`;

  const tip = document.getElementById("chart-tooltip");
  wrap.querySelectorAll(".tl-hit").forEach((el) => {
    el.addEventListener("mousemove", (ev) => {
      const idx = Number(el.dataset.idx);
      const b = buckets[idx];
      if (!b) return;
      const tStart = new Date(b.ts * 1000).toLocaleString("zh-CN", {
        month: "numeric",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      });
      const topBreak = series
        .filter((s) => b.by_thread && b.by_thread[s.id] > 0)
        .sort((a, c) => (b.by_thread[c.id] || 0) - (b.by_thread[a.id] || 0))
        .slice(0, 5)
        .map(
          (s) =>
            `<div style="display:flex;justify-content:space-between;gap:12px;margin-top:2px;">
              <span style="color:${colorMap[s.id]}">● ${escHtml(s.title)}</span>
              <span style="font-family:monospace">${fmtTok(b.by_thread[s.id])}</span>
            </div>`
        )
        .join("");

      tip.innerHTML = `
        <div style="font-weight:600;margin-bottom:4px;">${tStart} (${b.calls} 步)</div>
        <div style="color:var(--text-muted);font-size:11px;margin-bottom:4px;">
          等效: <b>${fmtTok(b.weighted)}</b> · 未缓存: ${fmtTok(b.in_tokens)} · 输出: ${fmtTok(b.out_tokens)}
        </div>
        ${topBreak}
      `;
      tip.hidden = false;
      tip.style.left = Math.min(window.innerWidth - 240, ev.clientX + 14) + "px";
      tip.style.top = Math.max(12, ev.clientY - 20) + "px";
    });
    el.addEventListener("mouseleave", () => {
      tip.hidden = true;
    });
  });
}

export function renderModels(models, targetId = "model-list", showCost = false) {
  const el = document.getElementById(targetId);
  if (!el) return;
  if (!models || models.length === 0) {
    el.innerHTML = `<div style="color:var(--text-muted);padding:16px 0;">当前时间窗口内无模型调用记录</div>`;
    return;
  }

  el.innerHTML = models
    .map((m) => {
      const isClaude = m.group === "claude_gpt";
      const badge = isClaude
        ? `<span class="pool-tag pool-claude">Claude/GPT</span>`
        : `<span class="pool-tag pool-gemini">Gemini</span>`;
      const fill = isClaude ? "#a855f7" : "#38bdf8";
      const costStr =
        showCost && m.est_cost_usd != null
          ? ` · ~$${Number(m.est_cost_usd).toFixed(2)} (${fmtHkd(m.est_cost_usd)})`
          : "";
      return `
        <div class="model-row">
          <div class="model-row-top">
            <span class="model-name">${badge} ${escHtml(m.model)}</span>
            <span class="model-stats">${fmtPct(m.share, 1)} · 等效 ${fmtTok(m.weighted)} (${m.calls}步${costStr})</span>
          </div>
          <div class="model-bar-track">
            <div class="model-bar-fill" style="width:${Math.max(1.5, m.share * 100).toFixed(1)}%;background:${fill}"></div>
          </div>
        </div>
      `;
    })
    .join("");
}
