import { state, actions } from "./state.js";
import {
  bindInteractiveRow,
  escHtml,
  fmtAgo,
  fmtHkd,
  fmtPct,
  fmtTok,
  provBadgeHtml,
  updatePillCounts,
} from "./utils.js";

export function projMetric(p, prefix) {
  if (state.metric === "billable") return Number(p[`${prefix}_billable_tokens`] || 0);
  if (state.metric === "gross") return Number(p[`${prefix}_gross_tokens`] || 0);
  return Number(p[`${prefix}_weighted`] || 0);
}

export function renderProjects(d) {
  const tbody = document.getElementById("proj-tbody");
  if (!tbody) return;
  const projects = d.projects || [];
  const nowSec = d.generated_at;

  const crossCnt = projects.filter((p) => (p.providers || []).length >= 2).length;
  const activeCnt = projects.filter((p) => p.is_active).length;

  const totalSub = projects.reduce((acc, p) => acc + projMetric(p, "sub"), 0);
  const totalVtx = projects.reduce((acc, p) => acc + projMetric(p, "vtx"), 0);
  const totalAis = projects.reduce((acc, p) => acc + projMetric(p, "ais"), 0);
  const totalCdx = projects.reduce((acc, p) => acc + projMetric(p, "cdx"), 0);
  const totalDsh = projects.reduce((acc, p) => acc + projMetric(p, "dsh"), 0);
  const totalComb = totalSub + totalVtx + totalAis + totalCdx + totalDsh;

  const totalVtxWinUsd = projects.reduce((acc, p) => acc + Number(p.vtx_cost_usd || 0), 0);
  const totalVtxAllUsd = projects.reduce((acc, p) => acc + Number(p.vtx_all_cost_usd || 0), 0);
  const totalAisWinUsd = projects.reduce((acc, p) => acc + Number(p.ais_cost_usd || 0), 0);
  const totalAisAllUsd = projects.reduce((acc, p) => acc + Number(p.ais_all_cost_usd || 0), 0);
  const totalCdxWinUsd = projects.reduce((acc, p) => acc + Number(p.cdx_cost_usd || 0), 0);
  const totalDshWinUsd = projects.reduce((acc, p) => acc + Number(p.dsh_cost_usd || 0), 0);
  const totalDshAllUsd = projects.reduce((acc, p) => acc + Number(p.dsh_all_cost_usd || 0), 0);
  const totalDshWinCny = projects.reduce((acc, p) => acc + Number(p.dsh_cost_cny || 0), 0);
  const totalPaidWinUsd = totalVtxWinUsd + totalAisWinUsd + totalDshWinUsd;
  const totalPaidAllUsd = totalVtxAllUsd + totalAisAllUsd + totalDshAllUsd;
  const totalWinCcu = projects.reduce((acc, p) => acc + Number(p.colab_win_ccu || 0), 0);
  const totalAllCcu = projects.reduce((acc, p) => acc + Number(p.colab_all_ccu || 0), 0);
  const totalBurnRate = projects.reduce((acc, p) => acc + Number(p.colab_burn_rate_hourly || 0), 0);

  const metaEl = document.getElementById("proj-meta");
  if (metaEl) {
    metaEl.textContent = `共汇总 ${projects.length} 个工作区项目 · ${crossCnt} 个跨多通道 · 按窗口统计全 5 渠道算力消耗`;
  }
  document.getElementById("proj-kpi-count").textContent = `${projects.length} 个`;
  document.getElementById("proj-kpi-cross").textContent = `跨通道 ${crossCnt} 个 · 在线 ${activeCnt} 个`;
  document.getElementById("proj-kpi-tokens").textContent = fmtTok(totalComb);
  document.getElementById("proj-kpi-tokens-sub").textContent =
    `订阅 ${fmtTok(totalSub)} · Vertex ${fmtTok(totalVtx)} · AIS ${fmtTok(totalAis)} · Codex ${fmtTok(totalCdx)} · DS ${fmtTok(totalDsh)}`;
  document.getElementById("proj-kpi-usd").textContent = `$${totalPaidWinUsd.toFixed(2)}`;
  document.getElementById("proj-kpi-usd-all").textContent =
    `≈${fmtHkd(totalPaidWinUsd)} (Vtx $${totalVtxWinUsd.toFixed(2)} + AIS $${totalAisWinUsd.toFixed(2)} + DS ¥${totalDshWinCny.toFixed(2)}) · Codex ~$${totalCdxWinUsd.toFixed(2)} · 累 $${totalPaidAllUsd.toFixed(2)}`;
  document.getElementById("proj-kpi-ccu").textContent = `${totalWinCcu.toFixed(1)} CCU`;
  document.getElementById("proj-kpi-ccu-sub").textContent =
    `项目累计 ${totalAllCcu.toFixed(1)} CCU · 在跑 ${totalBurnRate.toFixed(1)} CCU/h`;

  const counts = {
    all: projects.length,
    cross: crossCnt,
    active: activeCnt,
    gpu: projects.filter((p) => p.colab_active_gpus > 0 || p.colab_win_ccu > 0 || p.colab_all_ccu > 0).length,
  };
  updatePillCounts(
    "#proj-filter-pills .pill",
    "projFilter",
    {
      all: "全部项目",
      cross: "跨通道 (>=2 通道)",
      active: "当前活跃",
      gpu: "关联 Colab GPU",
    },
    counts
  );

  const pq = state.projSearch.trim().toLowerCase();
  const filtered = projects.filter((p) => {
    if (state.projFilter === "cross" && (p.providers || []).length < 2) return false;
    if (state.projFilter === "active" && !p.is_active) return false;
    if (state.projFilter === "gpu" && !(p.colab_active_gpus > 0 || p.colab_win_ccu > 0 || p.colab_all_ccu > 0)) {
      return false;
    }
    if (!pq) return true;
    const hay = [
      p.workspace_short,
      p.workspace_path,
      ...(p.quota_projects || []),
      ...(p.providers || []),
      ...(p.members || []).map((m) => m.title),
    ]
      .join(" ")
      .toLowerCase();
    return hay.includes(pq);
  });

  const dir = state.projSortDesc ? -1 : 1;
  const projComb = (p) =>
    projMetric(p, "sub") +
    projMetric(p, "vtx") +
    projMetric(p, "ais") +
    projMetric(p, "cdx") +
    projMetric(p, "dsh");
  filtered.sort((a, b) => {
    let va = 0,
      vb = 0;
    switch (state.projSortBy) {
      case "workspace":
        return dir * (a.workspace_short || "").localeCompare(b.workspace_short || "");
      case "share":
        va = totalComb > 0 ? projComb(a) / totalComb : a.token_share;
        vb = totalComb > 0 ? projComb(b) / totalComb : b.token_share;
        break;
      case "combined":
        va = projComb(a);
        vb = projComb(b);
        break;
      case "sub_weighted":
        va = projMetric(a, "sub");
        vb = projMetric(b, "sub");
        break;
      case "vtx_weighted":
        va = projMetric(a, "vtx");
        vb = projMetric(b, "vtx");
        break;
      case "ais_weighted":
        va = projMetric(a, "ais");
        vb = projMetric(b, "ais");
        break;
      case "cdx_weighted":
        va = projMetric(a, "cdx");
        vb = projMetric(b, "cdx");
        break;
      case "dsh_weighted":
        va = projMetric(a, "dsh");
        vb = projMetric(b, "dsh");
        break;
      case "colab_ccu":
        va = a.colab_win_ccu;
        vb = b.colab_win_ccu;
        break;
      case "last_active":
        va = a.last_active_epoch;
        vb = b.last_active_epoch;
        break;
      default:
        va = a.token_share;
        vb = b.token_share;
    }
    if (va !== vb) return dir * (va - vb);
    return b.combined_all_weighted + b.colab_all_ccu * 100000 - (a.combined_all_weighted + a.colab_all_ccu * 100000);
  });

  if (filtered.length === 0) {
    tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;padding:28px;color:var(--text-muted);">没有匹配当前筛选条件的项目记录</td></tr>`;
    return;
  }

  const rowsHtml = [];
  for (const p of filtered) {
    const isExp = state.projExpandedKeys.has(p.workspace_key);
    const comb = projComb(p);
    const sh = totalComb > 0 ? comb / totalComb : Number(p.token_share || 0);
    const shareColor = sh >= 0.3 ? "var(--red)" : sh >= 0.15 ? "var(--amber)" : "var(--accent)";
    const hasSub = (p.providers || []).includes("subscription");
    const hasVtx = (p.providers || []).includes("vertex");
    const hasAis = (p.providers || []).includes("aistudio");
    const hasCdx = (p.providers || []).includes("codex");
    const hasDsh = (p.providers || []).includes("deepseek");
    const chanBadges = [
      hasSub ? provBadgeHtml("subscription") : "",
      hasVtx ? provBadgeHtml("vertex") : "",
      hasAis ? provBadgeHtml("aistudio") : "",
      hasCdx ? provBadgeHtml("codex") : "",
      hasDsh ? provBadgeHtml("deepseek") : "",
      p.colab_active_gpus > 0
        ? `<span class="badge badge-gpu">${p.colab_active_gpus} GPU · ${Number(p.colab_burn_rate_hourly || 0).toFixed(1)}/h</span>`
        : "",
    ]
      .filter(Boolean)
      .join(" ");

    const gcpNote = p.quota_projects && p.quota_projects.length > 0 ? `GCP: ${p.quota_projects.join(", ")}` : "";

    rowsHtml.push(`
      <tr class="thread-row proj-row ${isExp ? "expanded" : ""}" tabindex="0" role="button" aria-expanded="${isExp ? "true" : "false"}" data-pkey="${escHtml(p.workspace_key)}">
        <td>
          <div class="thread-cell">
            <span class="status-dot ${p.is_active ? "active" : "idle"}"></span>
            <div>
              <div class="thread-title-line">
                <span class="thread-name">${escHtml(p.workspace_short)}</span>
                <span class="badge badge-sub">${(p.members || []).length} 个终端</span>
              </div>
              <div class="thread-sub" title="${escHtml(p.workspace_path || "")}">${escHtml(p.workspace_path || "未绑定工作区目录")}${gcpNote ? " · " + escHtml(gcpNote) : ""}</div>
            </div>
          </div>
        </td>
        <td><div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">${chanBadges}</div></td>
        <td class="share-cell">
          <div class="share-wrap">
            <div class="share-track">
              <div class="share-fill" style="width:${Math.min(100, sh * 100).toFixed(1)}%;background:${shareColor}"></div>
            </div>
            <span class="share-pct">${fmtPct(sh, 1)}</span>
          </div>
        </td>
        <td class="num">
          <div class="mono-val">${fmtTok(comb)}</div>
          <div class="cell-sub">累计 ${fmtTok(p.combined_all_weighted)}</div>
        </td>
        <td class="num" title="${hasSub ? `订阅 Token 按 API 单价折算等值：窗口 ≈${escHtml(fmtHkd(p.sub_cost_usd))} · 累计 ≈${escHtml(fmtHkd(p.sub_all_cost_usd))}` : ""}">
          <div class="mono-val" style="color:#38bdf8">${hasSub ? `${fmtTok(projMetric(p, "sub"))} · ~$${Number(p.sub_cost_usd || 0).toFixed(2)}` : "—"}</div>
          <div class="cell-sub">${hasSub ? `累计 ~$${Number(p.sub_all_cost_usd || 0).toFixed(2)} (${p.sub_threads}会话/${p.sub_calls}步)` : "无订阅调用"}</div>
        </td>
        <td class="num">
          <div class="mono-val" style="color:var(--amber)">${hasVtx ? `${fmtTok(projMetric(p, "vtx"))} · $${Number(p.vtx_cost_usd || 0).toFixed(2)}` : "—"}</div>
          <div class="cell-sub">${hasVtx ? `累计 $${Number(p.vtx_all_cost_usd || 0).toFixed(2)} (${p.vtx_calls}步)` : "无 Vertex 调用"}</div>
        </td>
        <td class="num" title="${hasAis ? `Google AI Studio API Key Paid Tier 参考费用：窗口 ≈${escHtml(fmtHkd(p.ais_cost_usd))} · 累计 ≈${escHtml(fmtHkd(p.ais_all_cost_usd))}` : ""}">
          <div class="mono-val" style="color:#2dd4bf">${hasAis ? `${fmtTok(projMetric(p, "ais"))} · $${Number(p.ais_cost_usd || 0).toFixed(2)}` : "—"}</div>
          <div class="cell-sub">${hasAis ? `累计 $${Number(p.ais_all_cost_usd || 0).toFixed(2)} (${p.ais_calls || 0}步)` : "无 AI Studio 调用"}</div>
        </td>
        <td class="num" title="${hasCdx ? `Codex CLI API 等值参考：窗口 ≈${escHtml(fmtHkd(p.cdx_cost_usd))} · 累计 ≈${escHtml(fmtHkd(p.cdx_all_cost_usd))}` : ""}">
          <div class="mono-val" style="color:#a5b4fc">${hasCdx ? `${fmtTok(projMetric(p, "cdx"))} · ~$${Number(p.cdx_cost_usd || 0).toFixed(2)}` : "—"}</div>
          <div class="cell-sub">${hasCdx ? `累计 ~$${Number(p.cdx_all_cost_usd || 0).toFixed(2)} (${p.cdx_threads || 0}会话/${p.cdx_calls || 0}步)` : "无 Codex 调用"}</div>
        </td>
        <td class="num" title="${hasDsh ? `DeepSeek Harness 峰谷参考费用：窗口 ¥${Number(p.dsh_cost_cny || 0).toFixed(2)} ($${Number(p.dsh_cost_usd || 0).toFixed(2)}) · 累计 ¥${Number(p.dsh_all_cost_cny || 0).toFixed(2)}` : ""}">
          <div class="mono-val" style="color:#22d3ee">${hasDsh ? `${fmtTok(projMetric(p, "dsh"))} · ¥${Number(p.dsh_cost_cny || 0).toFixed(2)}` : "—"}</div>
          <div class="cell-sub">${hasDsh ? `累计 ¥${Number(p.dsh_all_cost_cny || 0).toFixed(2)} (${p.dsh_threads || 0}会话/${p.dsh_calls || 0}步)` : "无 DeepSeek 调用"}</div>
        </td>
        <td class="num">
          <div class="mono-val" style="color:#c084fc">${p.colab_win_ccu > 0 || p.colab_all_ccu > 0 ? `${Number(p.colab_win_ccu).toFixed(1)} CCU` : "—"}</div>
          <div class="cell-sub">${p.colab_all_ccu > 0 ? `累计 ${Number(p.colab_all_ccu).toFixed(1)} CCU` : "无 GPU 记录"}</div>
        </td>
        <td class="num">
          <div class="mono-val" style="color:var(--text-muted)">${fmtAgo(p.last_active_epoch, nowSec)}</div>
        </td>
      </tr>
    `);

    if (isExp) {
      const mRows = (p.members || [])
        .map((m) => {
          const mColor =
            m.provider === "vertex"
              ? "var(--amber)"
              : m.provider === "aistudio"
              ? "#2dd4bf"
              : m.provider === "codex"
              ? "#a5b4fc"
              : m.provider === "deepseek"
              ? "#22d3ee"
              : "#34d399";
          const mPrefix =
            m.provider === "vertex" || m.provider === "aistudio" || m.provider === "deepseek"
              ? ""
              : "等值 ~";
          const mTitle =
            m.provider === "vertex"
              ? "Vertex AI 实付估算"
              : m.provider === "aistudio"
              ? "Google AI Studio Paid Tier 参考估算"
              : m.provider === "deepseek"
              ? "DeepSeek 峰谷按量参考估算"
              : m.provider === "codex"
              ? "Codex CLI API 等值参考"
              : "订阅额度 API 等值参考（非扣费）";
          const mCostCell =
            m.provider === "deepseek"
              ? `¥${Number(m.est_cost_cny || 0).toFixed(2)} ($${Number(m.est_cost_usd || 0).toFixed(2)}) / ¥${Number(m.all_est_cost_cny || 0).toFixed(2)}`
              : `${mPrefix}$${Number(m.est_cost_usd || 0).toFixed(2)} / $${Number(m.all_est_cost_usd || 0).toFixed(2)}`;
          return `
          <tr>
            <td>
              <span class="status-dot ${m.is_active ? "active" : "idle"}" style="display:inline-block;margin-right:6px;"></span>
              ${provBadgeHtml(m.provider)}
              <button class="thread-jump-btn proj-jump-btn" data-jump-tid="${escHtml(m.id)}" data-jump-prov="${escHtml(m.provider)}" title="跳转查看该终端详情">${escHtml(m.title)}</button>
              <span style="color:var(--text-dim)"> · ${escHtml(m.short_id)}</span>
            </td>
            <td>${m.active_gpus > 0 ? `<span class="badge badge-gpu">${escHtml(m.active_gpu_summary)} (${Number(m.burn_rate_hourly || 0).toFixed(1)}/h)</span>` : `<span style="color:var(--text-dim)">—</span>`}</td>
            <td style="text-align:right">${fmtTok(m.win_weighted)} / ${fmtTok(m.all_weighted)}</td>
            <td style="text-align:right">${m.calls} / ${m.all_calls}</td>
            <td style="text-align:right;color:${mColor}" title="${mTitle}">${mCostCell}</td>
            <td style="text-align:right;color:#c084fc">${m.win_ccu > 0 || m.all_ccu > 0 ? `${Number(m.win_ccu).toFixed(1)} / ${Number(m.all_ccu).toFixed(1)} CCU` : "—"}</td>
            <td style="text-align:right">${fmtAgo(m.last_active_epoch, nowSec)}</td>
          </tr>`;
        })
        .join("");
      rowsHtml.push(`
        <tr class="drawer-row">
          <td colspan="11">
            <div class="drawer-box">
              <div class="drawer-card">
                <h4>工作区关联成员终端明细（点击终端名直接跳转并展开明细）</h4>
                <table class="sub-table">
                  <thead>
                    <tr>
                      <th>终端 (通道)</th>
                      <th>在线 GPU</th>
                      <th style="text-align:right">等效消耗 (窗 / 累)</th>
                      <th style="text-align:right">步数 (窗 / 累)</th>
                      <th style="text-align:right">API 费用 / 等值 (窗 / 累)</th>
                      <th style="text-align:right">Colab CCU (窗 / 累)</th>
                      <th style="text-align:right">最近活跃</th>
                    </tr>
                  </thead>
                  <tbody>${mRows}</tbody>
                </table>
              </div>
            </div>
          </td>
        </tr>
      `);
    }
  }

  tbody.innerHTML = rowsHtml.join("");

  tbody.querySelectorAll(".proj-row").forEach((tr) => {
    bindInteractiveRow(tr, () => {
      const key = tr.dataset.pkey;
      if (state.projExpandedKeys.has(key)) state.projExpandedKeys.delete(key);
      else state.projExpandedKeys.add(key);
      renderProjects(state.data);
    });
  });

  tbody.querySelectorAll(".proj-jump-btn").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      actions.jumpToThreadOnTokenPage(btn.dataset.jumpTid, btn.dataset.jumpProv || "");
    });
  });
}
