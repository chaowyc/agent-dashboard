import { state, savePrefs, actions } from "./state.js";
import {
  bindCopyButtons,
  bindInteractiveRow,
  copyTextSafe,
  escHtml,
  fmtAgo,
  fmtDateTimeShort,
  fmtDur,
  fmtTok,
  pendingApprovalBadgeHtml,
  provBadgeHtml,
} from "./utils.js";

export function revStatusClass(st) {
  const s = String(st || "Completed").toLowerCase();
  if (s === "running") return "st-running";
  if (s === "error") return "st-error";
  return "st-completed";
}

export function revStatusLabel(st) {
  if (st === "Running") return "Running · 进行中";
  if (st === "Error") return "Error · 异常中断";
  return "Completed · 已完成";
}

export function escapeRegExp(str) {
  return String(str || "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export function highlightTextHtml(text, query) {
  const raw = String(text ?? "");
  const q = String(query || "").trim();
  if (!q || !raw) return escHtml(raw);
  const tokens = Array.from(new Set(q.split(/\s+/).filter(Boolean))).slice(0, 6);
  if (tokens.length === 0) return escHtml(raw);
  tokens.sort((a, b) => b.length - a.length);
  let re;
  try {
    re = new RegExp(`(${tokens.map(escapeRegExp).join("|")})`, "gi");
  } catch (_) {
    return escHtml(raw);
  }
  const lowerSet = new Set(tokens.map((t) => t.toLowerCase()));
  const parts = raw.split(re);
  return parts
    .map((part) => (lowerSet.has(part.toLowerCase()) ? `<mark class="rev-hl">${escHtml(part)}</mark>` : escHtml(part)))
    .join("");
}

export function hideRevNodeTooltip() {
  const tip = document.getElementById("rev-node-tooltip");
  if (tip) tip.hidden = true;
}

export function showRevNodeTooltip(segEl) {
  const tip = document.getElementById("rev-node-tooltip");
  if (!tip || !segEl) return;
  if (state.revTooltipHideTimer) {
    clearTimeout(state.revTooltipHideTimer);
    state.revTooltipHideTimer = null;
  }
  const sid = segEl.dataset.revSid || "";
  const tNum = Number(segEl.dataset.turnIndex || 0);
  const t = state.revTurnLookup[`${sid}:${tNum}`];
  if (!t) return;
  const isHit = Boolean(state.revHitLookup[`${sid}:${tNum}`]);
  const tCls = revStatusClass(t.status);
  const timeLbl = t.started_at ? fmtDateTimeShort(t.started_at) : "—";
  const tDur = t.ended_at && t.started_at && t.ended_at > t.started_at ? ` · ${fmtDur(t.ended_at - t.started_at)}` : "";
  const act = t.actions || {};
  const actFiles = [...(act.files_edited || []), ...(act.files_written || [])].slice(0, 3);
  const actCmds = (act.commands || [])
    .slice(0, 2)
    .map((c) => (typeof c === "string" ? c : c.cmd || c.summary || ""))
    .filter(Boolean);
  const actSub = [
    act.summary_text || "纯文本对话，无文件/命令工具调用",
    actFiles.length ? `文件: ${actFiles.join(", ")}` : "",
    actCmds.length ? `命令: ${actCmds.join(" | ")}` : "",
  ]
    .filter(Boolean)
    .join(" · ");
  const rawOutcome = String(t.mode_b_summary || t.outcome || "—");
  const clipOutcome = rawOutcome.length > 170 ? rawOutcome.slice(0, 170) + "…" : rawOutcome;
  const rawIntent = String(t.intent || "—");
  const clipIntent = rawIntent.length > 140 ? rawIntent.slice(0, 140) + "…" : rawIntent;

  tip.innerHTML = `
    <div class="rev-tip-head">
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
        <span class="rev-turn-num">Turn ${tNum}</span>
        <span class="rev-status-pill ${tCls}">${escHtml(t.status || "Completed")}</span>
        ${t.pending_approval ? `<span class="badge badge-approval">⏳ 待审批: ${escHtml(t.pending_approval.tool_name || "Tool")}</span>` : ""}
        ${isHit ? `<span class="rev-tag" style="border-color:rgba(245,158,11,0.5);color:#fcd34d;">🔍 命中搜索</span>` : ""}
      </div>
      <span class="rev-tip-meta">${escHtml(timeLbl)}${escHtml(tDur)} · ${fmtTok(t.total_tokens)} tok</span>
    </div>
    ${t.model ? `<div class="rev-tip-meta">模型: <code>${escHtml(t.model)}</code></div>` : ""}
    <div class="rev-tip-row">
      <div class="rev-tip-lbl">🎯 指令 (Intent)</div>
      <div class="rev-tip-val">${highlightTextHtml(clipIntent, state.revSearch)}</div>
    </div>
    <div class="rev-tip-row">
      <div class="rev-tip-lbl">🛠️ 动作 (Actions)</div>
      <div class="rev-tip-val">${highlightTextHtml(actSub.slice(0, 160), state.revSearch)}</div>
    </div>
    <div class="rev-tip-row">
      <div class="rev-tip-lbl">📌 结论 (Outcome)</div>
      <div class="rev-tip-val">${highlightTextHtml(clipOutcome, state.revSearch)}</div>
    </div>
    <div class="rev-tip-foot">点击跳转并高亮定位到 Turn ${tNum}</div>
  `;
  tip.hidden = false;

  const rect = segEl.getBoundingClientRect();
  const tipW = tip.offsetWidth || 340;
  const tipH = tip.offsetHeight || 200;
  let left = rect.left - tipW - 12;
  if (left < 12) {
    left = Math.min(window.innerWidth - tipW - 12, rect.right + 12);
  }
  const top = Math.max(12, Math.min(rect.top - 12, window.innerHeight - tipH - 12));
  tip.style.left = `${Math.max(12, left)}px`;
  tip.style.top = `${top}px`;
}

export function renderReviewMinimapHtml(sid, orderedTurns, hitTurnSet) {
  if (!Array.isArray(orderedTurns) || orderedTurns.length === 0) return "";
  const isDense = orderedTurns.length > 32;
  const segsHtml = orderedTurns
    .map((t) => {
      const tNum = Number(t.turn_index || 0);
      const tCls = revStatusClass(t.status);
      const isHit = Boolean(hitTurnSet && hitTurnSet.has(tNum));
      const act = t.actions || {};
      const hasEdits =
        (Array.isArray(act.files_edited) && act.files_edited.length > 0) ||
        (Array.isArray(act.files_written) && act.files_written.length > 0);
      state.revTurnLookup[`${sid}:${tNum}`] = t;
      state.revHitLookup[`${sid}:${tNum}`] = isHit;
      return `<button type="button" class="rev-minimap-seg ${tCls}${isHit ? " is-search-hit" : ""}${t.pending_approval ? " is-pending" : ""}${hasEdits ? " has-edits" : ""}" data-rev-sid="${escHtml(sid)}" data-turn-index="${tNum}" aria-label="Turn ${tNum}">${tNum}</button>`;
    })
    .join("");
  return `
    <aside class="rev-minimap-rail${isDense ? " is-dense" : ""}" data-rev-minimap-sid="${escHtml(sid)}" aria-label="对话进度条导航">
      <div class="rev-minimap-cap" title="悬停节点可预览每轮摘要，点击直接跳转">${orderedTurns.length}节</div>
      <button type="button" class="rev-minimap-edge-btn rev-minimap-first-act" data-sid="${escHtml(sid)}" title="跳到当前列表第一节">⬆</button>
      <div class="rev-minimap-segs">${segsHtml}</div>
      <button type="button" class="rev-minimap-edge-btn rev-minimap-last-act" data-sid="${escHtml(sid)}" title="跳到当前列表最后一节">⬇</button>
    </aside>
  `;
}

export function getOrderedSessionTurns(turns) {
  const arr = Array.isArray(turns) ? turns : [];
  return state.revTurnDesc ? [...arr].reverse() : arr;
}

export function scrollToReviewElement(el, offsetTop = 64) {
  if (!el) return;
  const targetY = Math.max(0, window.scrollY + el.getBoundingClientRect().top - offsetTop);
  window.scrollTo({ top: targetY, behavior: "smooth" });
}

export function scrollToReviewCardHeader(sid, flash = false) {
  if (!sid) return;
  const card = document.querySelector(`.rev-session-card[data-rev-card-id="${CSS.escape(sid)}"]`);
  if (!card) return;
  const targetY = Math.max(0, window.scrollY + card.getBoundingClientRect().top - 18);
  window.scrollTo({ top: targetY, behavior: "smooth" });
  if (flash) {
    card.classList.remove("rev-card-flash");
    void card.offsetWidth;
    card.classList.add("rev-card-flash");
    setTimeout(() => card.classList.remove("rev-card-flash"), 1400);
  }
}

export function scrollToReviewCardBottom(sid) {
  if (!sid) return;
  const card = document.querySelector(`.rev-session-card[data-rev-card-id="${CSS.escape(sid)}"]`);
  if (!card) return;
  const turnCards = card.querySelectorAll(".rev-turn-card");
  if (turnCards.length > 0) {
    scrollToReviewElement(turnCards[turnCards.length - 1], 72);
    return;
  }
  const bottomY = Math.max(0, window.scrollY + card.getBoundingClientRect().bottom - window.innerHeight + 90);
  window.scrollTo({ top: bottomY, behavior: "smooth" });
}

export function collapseReviewSessionAndReturn(sid) {
  if (!sid) return;
  state.revExpandedIds.delete(sid);
  if (state.revActiveSid === sid) {
    const rem = Array.from(state.revExpandedIds);
    state.revActiveSid = rem.length ? rem[rem.length - 1] : "";
  }
  state.revLastRenderSig = "";
  renderReview();
  requestAnimationFrame(() => scrollToReviewCardHeader(sid, true));
}

export function collapseAllReviewSessions() {
  if (state.revExpandedIds.size === 0) return;
  const anchorSid = state.revActiveSid || Array.from(state.revExpandedIds)[0] || "";
  state.revExpandedIds.clear();
  state.revActiveSid = "";
  state.revLastRenderSig = "";
  renderReview();
  if (anchorSid) {
    requestAnimationFrame(() => scrollToReviewCardHeader(anchorSid, true));
  }
}

export function toggleReviewTurnOrder() {
  state.revTurnDesc = !state.revTurnDesc;
  savePrefs();
  state.revLastRenderSig = "";
  renderReview();
}

export function getActiveExpandedReviewInfo() {
  if (state.page !== "review" || state.revExpandedIds.size === 0) return null;
  const cards = Array.from(document.querySelectorAll("#review-sessions-list .rev-session-card"));
  const expCards = cards.filter((c) => state.revExpandedIds.has(c.dataset.revCardId || ""));
  if (expCards.length === 0) return null;

  const vh = window.innerHeight || 800;
  let bestCard = null;
  for (const c of expCards) {
    const r = c.getBoundingClientRect();
    if (r.top <= vh * 0.48 && r.bottom >= 72) {
      bestCard = c;
    }
  }
  if (!bestCard && state.revActiveSid) {
    bestCard = expCards.find((c) => c.dataset.revCardId === state.revActiveSid) || null;
  }
  if (!bestCard) {
    bestCard =
      expCards.find((c) => {
        const r = c.getBoundingClientRect();
        return r.bottom > 0 && r.top < vh;
      }) || expCards[0];
  }

  const sid = bestCard.dataset.revCardId || "";
  const sessions = (state.revData && state.revData.sessions) || [];
  const sObj = state.revSessionCache[sid] || sessions.find((x) => x.session_id === sid) || {};
  const title = sObj.title || sObj.short_id || sid.slice(0, 8);
  const turnEls = Array.from(bestCard.querySelectorAll(".rev-turn-card"));

  let activeIdx = 0;
  if (turnEls.length > 0) {
    let bestAboveIdx = -1;
    let nearestIdx = 0;
    let nearestDist = Infinity;
    turnEls.forEach((el, idx) => {
      const r = el.getBoundingClientRect();
      if (r.top <= 165 && r.bottom >= 40) {
        bestAboveIdx = idx;
      }
      const dist = Math.abs(r.top - 96);
      if (dist < nearestDist) {
        nearestDist = dist;
        nearestIdx = idx;
      }
    });
    activeIdx = bestAboveIdx >= 0 ? bestAboveIdx : nearestIdx;
  }

  return { sid, cardEl: bestCard, title, turnEls, activeIdx };
}

export function updateReviewFloatNav() {
  const navEl = document.getElementById("rev-float-nav");
  if (!navEl) return;

  const orderLabel = state.revTurnDesc ? "⇅ 倒序 (N→1)" : "⇅ 正序 (1→N)";
  const orderBtnTop = document.getElementById("btn-rev-turn-order");
  if (orderBtnTop) {
    orderBtnTop.classList.toggle("active", state.revTurnDesc);
    orderBtnTop.classList.toggle("is-desc", state.revTurnDesc);
    orderBtnTop.textContent = state.revTurnDesc ? "⇅ 轮次: 倒序 (N→1)" : "⇅ 轮次: 正序 (1→N)";
  }
  const colAllBtn = document.getElementById("btn-rev-collapse-all");
  if (colAllBtn) {
    colAllBtn.hidden = state.revExpandedIds.size === 0;
    colAllBtn.textContent = `⤴ 收起全部 (${state.revExpandedIds.size})`;
  }

  if (state.page !== "review") {
    navEl.hidden = true;
    return;
  }

  const info = getActiveExpandedReviewInfo();
  const scrolledDown = window.scrollY > 240;
  if (!info && !scrolledDown) {
    navEl.hidden = true;
    return;
  }
  navEl.hidden = false;

  const titleEl = document.getElementById("rev-float-title");
  const posEl = document.getElementById("rev-float-pos");
  const btnTop = document.getElementById("btn-rev-nav-card-top");
  const btnPrev = document.getElementById("btn-rev-nav-prev");
  const selEl = document.getElementById("rev-float-turn-select");
  const btnNext = document.getElementById("btn-rev-nav-next");
  const btnBottom = document.getElementById("btn-rev-nav-card-bottom");
  const btnOrder = document.getElementById("btn-rev-nav-order");
  const btnCollapse = document.getElementById("btn-rev-nav-collapse");

  if (btnOrder) {
    btnOrder.textContent = orderLabel;
  }

  document.querySelectorAll("#review-sessions-list .rev-turn-card.is-active-nav").forEach((el) => {
    el.classList.remove("is-active-nav");
  });
  document.querySelectorAll("#review-sessions-list .rev-minimap-seg.is-active").forEach((el) => {
    el.classList.remove("is-active");
  });

  if (!info) {
    if (titleEl) titleEl.textContent = "浏览对话列表";
    if (posEl) posEl.textContent = "未展开会话";
    if (btnTop) btnTop.disabled = true;
    if (btnPrev) btnPrev.disabled = true;
    if (btnNext) btnNext.disabled = true;
    if (btnBottom) btnBottom.disabled = true;
    if (btnCollapse) btnCollapse.disabled = true;
    if (selEl) {
      if (state.revFloatSelectSig !== "__none__") {
        state.revFloatSelectSig = "__none__";
        selEl.innerHTML = `<option value="">未展开轮次</option>`;
      }
      selEl.disabled = true;
    }
    return;
  }

  state.revActiveSid = info.sid;
  const total = info.turnEls.length;
  const curEl = total > 0 ? info.turnEls[info.activeIdx] : null;
  if (curEl) curEl.classList.add("is-active-nav");
  const curTurnNum = curEl ? Number(curEl.dataset.turnIndex || info.activeIdx + 1) : 0;

  if (curTurnNum > 0) {
    const activeSeg = info.cardEl.querySelector(`.rev-minimap-seg[data-turn-index="${curTurnNum}"]`);
    if (activeSeg) {
      activeSeg.classList.add("is-active");
      const segWrap = activeSeg.closest(".rev-minimap-segs");
      if (segWrap) {
        const top = activeSeg.offsetTop;
        const bot = top + activeSeg.offsetHeight;
        if (top < segWrap.scrollTop) {
          segWrap.scrollTop = Math.max(0, top - 8);
        } else if (bot > segWrap.scrollTop + segWrap.clientHeight) {
          segWrap.scrollTop = bot - segWrap.clientHeight + 8;
        }
      }
    }
  }

  if (titleEl) titleEl.textContent = info.title;
  if (posEl) {
    posEl.textContent = total > 0 ? `Turn ${curTurnNum} · ${info.activeIdx + 1}/${total}` : "无轮次";
  }
  if (btnTop) btnTop.disabled = false;
  if (btnBottom) btnBottom.disabled = false;
  if (btnCollapse) btnCollapse.disabled = false;
  if (btnPrev) btnPrev.disabled = total <= 1 || info.activeIdx <= 0;
  if (btnNext) btnNext.disabled = total <= 1 || info.activeIdx >= total - 1;

  if (selEl) {
    selEl.disabled = total === 0;
    const sig = `${info.sid}|${state.revTurnDesc ? "d" : "a"}|${info.turnEls.map((e) => e.dataset.turnIndex).join(",")}`;
    if (sig !== state.revFloatSelectSig) {
      state.revFloatSelectSig = sig;
      if (total === 0) {
        selEl.innerHTML = `<option value="">暂无轮次</option>`;
      } else {
        selEl.innerHTML = info.turnEls
          .map((el) => {
            const tnum = el.dataset.turnIndex || "";
            const snip = (el.dataset.turnSnippet || "").trim();
            const lbl = snip ? `Turn ${tnum} · ${snip}` : `Turn ${tnum}`;
            return `<option value="${escHtml(tnum)}">${escHtml(lbl)}</option>`;
          })
          .join("");
      }
    }
    if (total > 0 && document.activeElement !== selEl) {
      selEl.value = String(curTurnNum);
    }
  }
}

export async function loadReviewSessionDetail(sid) {
  if (!sid || state.revLoadingIds.has(sid)) return;
  if (state.revDetailAborts[sid]) {
    try {
      state.revDetailAborts[sid].abort();
    } catch (_) {
      // ignore abort error
    }
  }
  const ctrl = new AbortController();
  state.revDetailAborts[sid] = ctrl;
  const timeoutId = setTimeout(() => {
    try {
      ctrl.abort();
    } catch (_) {
      // ignore
    }
  }, 15000);
  state.revLoadingIds.add(sid);
  try {
    const resp = await fetch(`/api/review/session?id=${encodeURIComponent(sid)}`, {
      signal: ctrl.signal,
    });
    if (resp.ok) {
      const res = await resp.json();
      if (state.revDetailAborts[sid] === ctrl && res.ok && res.session) {
        state.revSessionCache[sid] = res.session;
      }
    }
  } catch (_) {
    // ignore fetch/abort error
  } finally {
    clearTimeout(timeoutId);
    if (state.revDetailAborts[sid] === ctrl) {
      delete state.revDetailAborts[sid];
    }
    state.revLoadingIds.delete(sid);
    state.revLastRenderSig = "";
    renderReview();
  }
}

export async function fetchReview(forceSync = false) {
  if (state.revAbort) {
    try {
      state.revAbort.abort();
    } catch (_) {
      // ignore abort error
    }
  }
  const reqSeq = ++state.revReqSeq;
  const ctrl = new AbortController();
  state.revAbort = ctrl;
  let timedOut = false;
  const timeoutId = setTimeout(() => {
    timedOut = true;
    try {
      ctrl.abort();
    } catch (_) {
      // ignore
    }
  }, 15000);

  const params = new URLSearchParams({
    range: state.revRange || "all",
    cwd: state.revCwd && state.revCwd !== "all" ? state.revCwd : "",
    status: state.revStatus || "all",
    q: (state.revSearch || "").trim(),
    agent: state.revAgent || "",
    order: state.revSessionOrder || "desc",
    include_subagents: state.revIncludeSubagents ? "1" : "0",
    include_turns: "0",
    sync: forceSync ? "1" : "0",
    limit: "200",
  });
  try {
    const resp = await fetch(`/api/review?${params.toString()}`, { signal: ctrl.signal });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const payload = await resp.json();
    if (reqSeq !== state.revReqSeq) return;
    state.revData = payload;

    const byId = {};
    for (const s of payload.sessions || []) {
      byId[s.session_id] = s;
      if (s.turns_loaded) {
        state.revSessionCache[s.session_id] = s;
      } else {
        const prev = state.revSessionCache[s.session_id];
        const prevPaKey = (prev && prev.pending_approval && prev.pending_approval.key) || "";
        const curPaKey = (s.pending_approval && s.pending_approval.key) || "";
        if (
          prev &&
          (prev.turn_count !== s.turn_count ||
            prev.last_active_at !== s.last_active_at ||
            prev.status !== s.status ||
            Boolean(prev.hook_synced) !== Boolean(s.hook_synced) ||
            prevPaKey !== curPaKey)
        ) {
          delete state.revSessionCache[s.session_id];
        }
      }
    }
    const sig = JSON.stringify({
      r: state.revRange,
      c: state.revCwd,
      s: state.revStatus,
      q: state.revSearch,
      ag: state.revAgent,
      ord: state.revSessionOrder,
      sub: state.revIncludeSubagents,
      sum: payload.summary,
      cfg: payload.config,
      hk: payload.hook_status,
      agn: (payload.agents || []).length,
      pa: (payload.pending_approvals || []).map((p) => p.key),
      desc: state.revTurnDesc,
      exp: Array.from(state.revExpandedIds).sort(),
      rows: (payload.sessions || []).map((x) => [
        x.session_id,
        x.status,
        x.turn_count,
        x.gross_tokens,
        x.last_active_at,
        x.hook_synced,
        x.is_terminal_open,
        x.agent_name || "",
        (x.pending_approval && x.pending_approval.key) || "",
        (x.matched_turn_indices || []).length,
        (x.session_summary || {}).llm_summary || "",
        (x.session_summary || {}).llm_error || "",
      ]),
    });
    if (forceSync || sig !== state.revLastRenderSig) {
      const prevY = state.page === "review" ? window.scrollY : 0;
      state.revLastRenderSig = sig;
      renderReview();
      if (state.page === "review" && prevY > 0 && Math.abs(window.scrollY - prevY) > 12) {
        window.scrollTo(0, prevY);
        updateReviewFloatNav();
      }
    }

    for (const expId of Array.from(state.revExpandedIds)) {
      const cur = byId[expId];
      if (cur && !cur.turns_loaded && !state.revSessionCache[expId] && !state.revLoadingIds.has(expId)) {
        loadReviewSessionDetail(expId);
      }
    }
  } catch (err) {
    if (err && err.name === "AbortError") {
      if (timedOut && reqSeq === state.revReqSeq) {
        const metaEl = document.getElementById("rev-meta");
        if (metaEl) metaEl.textContent = "加载对话归档超时 (>15s)";
      }
      return;
    }
    if (reqSeq !== state.revReqSeq) return;
    const metaEl = document.getElementById("rev-meta");
    if (metaEl) metaEl.textContent = `加载对话归档失败: ${err.message}`;
  } finally {
    clearTimeout(timeoutId);
    if (state.revAbort === ctrl) state.revAbort = null;
  }
}

export async function jumpToReviewTurn(sid, turnIndex) {
  if (!sid) return;
  const tNum = Number(turnIndex || 0);
  state.revExpandedIds.add(sid);
  state.revActiveSid = sid;
  const sessions = (state.revData && state.revData.sessions) || [];
  const cur = sessions.find((x) => x.session_id === sid);
  if (cur && !cur.turns_loaded && !state.revSessionCache[sid]) {
    await loadReviewSessionDetail(sid);
  } else {
    state.revLastRenderSig = "";
    renderReview();
  }
  requestAnimationFrame(() => {
    if (tNum > 0) {
      const turnEl = document.querySelector(`.rev-turn-card[data-rev-sid="${CSS.escape(sid)}"][data-turn-index="${tNum}"]`);
      if (turnEl) {
        scrollToReviewElement(turnEl, 66);
        turnEl.classList.remove("rev-turn-flash");
        void turnEl.offsetWidth;
        turnEl.classList.add("rev-turn-flash");
        setTimeout(() => turnEl.classList.remove("rev-turn-flash"), 1450);
        return;
      }
    }
    scrollToReviewCardHeader(sid, true);
  });
}

export async function jumpToReviewSession(sid) {
  if (!sid) return;
  state.revRange = "all";
  state.revCwd = "all";
  state.revStatus = "all";
  state.revSearch = "";
  state.revAgent = "";
  state.revIncludeSubagents = false;
  state.revExpandedIds.add(sid);
  state.revActiveSid = sid;
  const sInp = document.getElementById("rev-search-input");
  if (sInp) sInp.value = "";
  document.querySelectorAll("#rev-range-pills .pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.revRange === "all");
  });
  document.querySelectorAll("#rev-status-pills .pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.revStatus === "all");
  });
  actions.switchPage("review", true);
  await fetchReview(false);
  const found = ((state.revData && state.revData.sessions) || []).some((x) => x.session_id === sid);
  if (!found) {
    state.revAgent = "__all__";
    state.revIncludeSubagents = true;
    await fetchReview(false);
  }
  requestAnimationFrame(() => scrollToReviewCardHeader(sid, true));
}

export async function copyReviewHandoff(sid, btn) {
  if (!sid) return;
  const sess =
    state.revSessionCache[sid] || (state.revData && (state.revData.sessions || []).find((x) => x.session_id === sid));
  let md = (sess && sess.handoff_markdown) || "";
  if (!md) {
    const origTxt = btn.dataset.origLabel || btn.textContent;
    btn.dataset.origLabel = origTxt;
    btn.textContent = "⏳ 生成中…";
    const ctrl = new AbortController();
    const timeoutId = setTimeout(() => {
      try {
        ctrl.abort();
      } catch (_) {
        // ignore
      }
    }, 15000);
    try {
      const resp = await fetch(`/api/review/session?id=${encodeURIComponent(sid)}`, {
        signal: ctrl.signal,
      });
      if (resp.ok) {
        const res = await resp.json();
        if (res.ok && res.session) {
          state.revSessionCache[sid] = res.session;
          md = res.session.handoff_markdown || "";
        }
      }
    } catch (_) {
      // ignore
    } finally {
      clearTimeout(timeoutId);
    }
    if (!md) {
      btn.textContent = "生成失败";
      setTimeout(() => {
        btn.textContent = origTxt;
      }, 1400);
      return;
    }
  }
  const ok = await copyTextSafe(md);
  const orig = btn.dataset.origLabel || btn.textContent;
  btn.dataset.origLabel = orig;
  btn.textContent = ok ? "✓ 已复制 Handoff Markdown" : "复制受限";
  setTimeout(() => {
    btn.textContent = orig;
  }, 1500);
}

export async function toggleReviewModeB() {
  const cfg = (state.revData && state.revData.config) || {};
  const nextEnabled = !Boolean(cfg.llm_async_enabled);
  const btn = document.getElementById("btn-rev-mode-toggle");
  if (btn) btn.disabled = true;
  let errMsg = "";
  try {
    const resp = await fetch("/api/review/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        summary_mode: nextEnabled ? "B" : "A",
        llm_async_enabled: nextEnabled,
      }),
    });
    const res = await resp.json().catch(() => ({}));
    if (resp.ok) {
      await fetchReview(false);
    } else {
      errMsg = res.error || res.message || `HTTP ${resp.status}`;
    }
  } catch (err) {
    errMsg = (err && err.message) || "请求异常";
  } finally {
    if (btn) {
      btn.disabled = false;
      if (errMsg) {
        const metaEl = document.getElementById("rev-meta");
        if (metaEl) metaEl.textContent = `⚠️ 模式 B 切换失败: ${errMsg}`;
        btn.textContent = "⚠️ 切换失败";
        setTimeout(() => renderReview(), 1800);
      }
    }
  }
}

export async function triggerModeBSummarize(sid, btn) {
  if (!sid) return;
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = "⏳ 入队旁路总结…";
  try {
    const resp = await fetch("/api/review/summarize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sid }),
    });
    const res = await resp.json().catch(() => ({}));
    if (resp.ok && res.ok) {
      btn.textContent = "✓ 已后台入队";
      setTimeout(() => {
        delete state.revSessionCache[sid];
        fetchReview(false);
      }, 1600);
    } else {
      btn.textContent = res.error === "mode_b_disabled" ? "需先开启模式 B" : "触发失败";
    }
  } catch (_) {
    btn.textContent = "请求异常";
  } finally {
    setTimeout(() => {
      btn.disabled = false;
      btn.textContent = orig;
    }, 1500);
  }
}

export function renderReviewActionsHtml(actionsObj, query = "") {
  const act = actionsObj || {};
  const summaryTxt = act.summary_text || "纯文本对话，无文件/命令工具调用";
  const edited = Array.isArray(act.files_edited) ? act.files_edited : [];
  const written = Array.isArray(act.files_written) ? act.files_written : [];
  const cmds = Array.isArray(act.commands) ? act.commands : [];
  const subagents = Array.isArray(act.subagents) ? act.subagents : [];
  const errs = Array.isArray(act.error_samples)
    ? act.error_samples
    : Array.isArray(act.errors)
    ? act.errors
    : [];

  const chips = [];
  for (const f of edited.slice(0, 6)) {
    chips.push(`<span class="rev-chip chip-edit" title="${escHtml(f)}">✏️ 修改 ${highlightTextHtml(f, query)}</span>`);
  }
  if (edited.length > 6) {
    chips.push(`<span class="rev-chip chip-edit">+${edited.length - 6} 处修改</span>`);
  }
  for (const f of written.slice(0, 5)) {
    chips.push(`<span class="rev-chip chip-write" title="${escHtml(f)}">📄 新建 ${highlightTextHtml(f, query)}</span>`);
  }
  if (written.length > 5) {
    chips.push(`<span class="rev-chip chip-write">+${written.length - 5} 处新建</span>`);
  }
  for (const c of cmds.slice(0, 4)) {
    const cmdLabel = typeof c === "string" ? c : c.cmd || c.summary || "";
    const tip = typeof c === "object" && c ? `${c.cmd || ""} ${c.summary || ""}`.trim() : cmdLabel;
    if (cmdLabel) {
      chips.push(`<span class="rev-chip chip-cmd" title="${escHtml(tip)}">$ ${highlightTextHtml(cmdLabel, query)}</span>`);
    }
  }
  if (cmds.length > 4) {
    chips.push(`<span class="rev-chip chip-cmd">+${cmds.length - 4} 条命令</span>`);
  }
  for (const sa of subagents.slice(0, 3)) {
    chips.push(`<span class="rev-chip" title="${escHtml(sa)}">🤖 ${highlightTextHtml(sa, query)}</span>`);
  }
  for (const er of errs.slice(0, 2)) {
    chips.push(`<span class="rev-chip chip-err" title="${escHtml(er)}">⚠️ ${highlightTextHtml(er, query)}</span>`);
  }

  return `
    <div class="rev-turn-col-body">${highlightTextHtml(summaryTxt, query)}</div>
    ${chips.length > 0 ? `<div class="rev-chips-wrap">${chips.join("")}</div>` : ""}
  `;
}

export function renderReview() {
  const d = state.revData;
  if (!d) return;
  hideRevNodeTooltip();
  actions.updateReviewOsNotifyButton();
  state.revTurnLookup = {};
  state.revHitLookup = {};

  const nowSec = Number(d.generated_at || Math.floor(Date.now() / 1000));
  const sum = d.summary || {};
  const cfg = d.config || {};
  const hook = d.hook_status || {};
  const cwds = d.cwds || [];
  const agents = d.agents || [];
  const sessions = d.sessions || [];
  const qStr = (state.revSearch || "").trim();
  const effSub = Boolean(d.effective_include_subagents);
  const livePendingList = Array.isArray(d.pending_approvals)
    ? d.pending_approvals
    : (state.data && state.data.pending_approvals) || [];
  const livePendingByCid = {};
  for (const pa of livePendingList) {
    if (pa && pa.conv_id && !livePendingByCid[pa.conv_id]) livePendingByCid[pa.conv_id] = pa;
    if (pa && pa.root_id && !livePendingByCid[pa.root_id]) livePendingByCid[pa.root_id] = pa;
  }

  const modeBOn = Boolean(cfg.llm_async_enabled);
  const modePillEl = document.getElementById("rev-mode-pill");
  if (modePillEl) {
    modePillEl.className = `vtx-pill rev-mode-pill ${modeBOn ? "is-mode-b" : ""}`;
    if (modeBOn) {
      const credTxt = cfg.credentials_available ? `${cfg.resolved_provider}/${cfg.resolved_model}` : "未检测到环境密钥，回退模式 A";
      modePillEl.textContent = `模式 B · 异步旁路 LLM (${credTxt})`;
    } else {
      modePillEl.textContent = "模式 A · 零 Token 结构化提取 (默认)";
    }
  }

  const modeBtnEl = document.getElementById("btn-rev-mode-toggle");
  if (modeBtnEl) {
    modeBtnEl.classList.toggle("is-active", modeBOn);
    modeBtnEl.textContent = modeBOn ? "✨ 模式 B 异步 LLM: 开" : "⚙ 模式 B 异步 LLM: 关";
  }

  const hookPillEl = document.getElementById("rev-hook-pill");
  if (hookPillEl) {
    if (hook.hooks_registered) {
      hookPillEl.className = "tunnel-pill online";
      hookPillEl.textContent = `🟢 Stop Hook 已注册 (${Number(sum.hook_synced_count || 0)} 次对齐)`;
    } else if (Number(sum.hook_synced_count || 0) > 0) {
      hookPillEl.className = "tunnel-pill warn";
      hookPillEl.textContent = `🟡 已有 ${sum.hook_synced_count} 次 Hook 上报 · 待确认 hooks.json`;
    } else {
      hookPillEl.className = "tunnel-pill";
      hookPillEl.textContent = "⚪ Stop Hook 未配置（当前使用本地 transcript 增量解析）";
    }
  }

  const revMetaEl = document.getElementById("rev-meta");
  if (revMetaEl) {
    const qLen = Number(sum.mode_b_queue_len || 0);
    const qNote = qLen > 0 ? ` · LLM 旁路队列 ${qLen}` : "";
    const paCnt = livePendingList.length;
    const paNote = paCnt > 0 ? ` · ⏳ ${paCnt} 待审批` : "";
    revMetaEl.textContent = `持久化归档 ${Number(sum.total_sessions || 0)} 会话 · ${Number(sum.total_turns || 0)} 轮次${paNote}${qNote}`;
  }

  const hookPanel = document.getElementById("rev-hook-panel");
  const hookHelpBtn = document.getElementById("btn-rev-hook-help");
  if (hookHelpBtn) hookHelpBtn.classList.toggle("is-active", state.revHookHelpOpen);
  if (hookPanel) {
    hookPanel.hidden = !state.revHookHelpOpen;
    if (state.revHookHelpOpen) {
      const hookCmd =
        hook.hook_command ||
        `/usr/bin/python3 ${hook.hook_script_path || "-m agy_dashboard.hooks --run-stop-hook"}`;
      const snippetObj = {
        "agy-dashboard-review": {
          enabled: true,
          Stop: [
            {
              type: "command",
              command: hookCmd,
              timeout: 5,
            },
          ],
        },
      };
      const snippetStr = JSON.stringify(snippetObj, null, 2);
      const installCmd = hook.installer_cmd || `/usr/bin/python3 -m agy_dashboard.hooks --apply`;
      const instBtn = document.getElementById("btn-copy-hook-install");
      const jsonBtn = document.getElementById("btn-copy-hook-json");
      if (instBtn) instBtn.dataset.copy = installCmd;
      if (jsonBtn) jsonBtn.dataset.copy = snippetStr;

      const detEl = document.getElementById("rev-hook-details");
      if (detEl) {
        const warnHtml =
          hook.legacy_singular_hook_exists && !hook.hooks_registered
            ? `<div class="rev-hook-warn">⚠️ 检测到目录中存在单数文件 <code>~/.gemini/config/hook.json</code>；Antigravity CLI 文档要求注册在复数文件名 <code>~/.gemini/config/hooks.json</code> 中。</div>`
            : "";
        detEl.innerHTML = `
          <div class="rev-hook-box">
            <div><strong>一键安全合并安装命令（推荐）：</strong></div>
            <pre>${escHtml(installCmd)}</pre>
            ${warnHtml}
          </div>
          <div class="rev-hook-box">
            <div><strong><code>${escHtml(hook.hooks_json_path || "~/.gemini/config/hooks.json")}</code> Stop 配置片段：</strong></div>
            <pre>${escHtml(snippetStr)}</pre>
          </div>
        `;
      }
    }
  }

  const totSess = Number(sum.total_sessions || 0);
  const runCnt = Number(sum.running_count || 0);
  const compCnt = Number(sum.completed_count || 0);
  const errCnt = Number(sum.error_count || 0);
  const totTurns = Number(sum.total_turns || 0);
  const hookCnt = Number(sum.hook_synced_count || 0);
  const filteredCnt = Number(sum.filtered_count ?? sessions.length);
  const scopeLabel =
    state.revAgent === "__all__"
      ? "全局 (主对话 + 所有子代理)"
      : state.revAgent === "__subagent__"
      ? "仅子代理 / Swarm"
      : state.revAgent === "__unnamed__"
      ? "未命名 Agent"
      : state.revAgent === "__main__"
      ? "仅用户主对话"
      : state.revAgent
      ? `Agent: ${state.revAgent}`
      : effSub
      ? "含 Subagent 子会话"
      : "仅用户主会话";

  document.getElementById("rev-kpi-total").textContent = String(totSess);
  document.getElementById("rev-kpi-total-sub").textContent = `当前筛选命中 ${filteredCnt} 条 · ${scopeLabel}`;

  document.getElementById("rev-kpi-running").textContent = String(runCnt);
  document.getElementById("rev-kpi-running-sub").textContent =
    livePendingList.length > 0
      ? `其中 ${livePendingList.length} 个会话正在等待工具审批`
      : runCnt > 0
      ? "含活跃推理或最新未收口轮次"
      : "当前无正在推理的会话";

  document.getElementById("rev-kpi-completed").textContent = String(compCnt);
  document.getElementById("rev-kpi-completed-sub").textContent =
    totSess > 0 ? `正常收口占比 ${((compCnt / totSess) * 100).toFixed(0)}%` : "暂无归档记录";

  document.getElementById("rev-kpi-error").textContent = String(errCnt);
  document.getElementById("rev-kpi-error-sub").textContent =
    errCnt > 0 ? "末轮含 ERROR / USER_CANCELED 等中断" : "近期无异常中断会话";

  document.getElementById("rev-kpi-turns").textContent = String(totTurns);
  document.getElementById("rev-kpi-turns-sub").textContent =
    `Hook 实时对齐 ${hookCnt} 会话 · ${modeBOn ? "模式 B 已开启" : "模式 A · 0 Token"}`;

  const cwdSel = document.getElementById("rev-cwd-select");
  if (cwdSel) {
    const cwdSig = JSON.stringify([
      totSess,
      state.revCwd || "all",
      cwds.map((c) => [c.cwd || "", c.cwd_short || "", c.session_count || 0]),
    ]);
    if (cwdSig !== state.revCwdSelectSig && document.activeElement !== cwdSel) {
      const opts = [`<option value="all">全部目录 (${totSess})</option>`];
      let hasSelected = state.revCwd === "all";
      for (const c of cwds) {
        const val = c.cwd ? c.cwd : "__unassigned__";
        if (val === state.revCwd) hasSelected = true;
        const lbl = `${c.cwd_short || "未绑定工作区"} (${c.session_count})`;
        opts.push(`<option value="${escHtml(val)}" title="${escHtml(c.cwd || "")}">${escHtml(lbl)}</option>`);
      }
      if (!hasSelected && state.revCwd) {
        opts.push(`<option value="${escHtml(state.revCwd)}">${escHtml(state.revCwd)}</option>`);
      }
      cwdSel.innerHTML = opts.join("");
      state.revCwdSelectSig = cwdSig;
    }
    if (document.activeElement !== cwdSel) {
      cwdSel.value = state.revCwd || "all";
    }
  }

  const agentSel = document.getElementById("rev-agent-select");
  if (agentSel) {
    const mainCnt = Number(sum.main_sessions_count ?? totSess);
    const allCnt = Number(sum.total_all_sessions ?? totSess);
    const subCnt = Number(sum.subagent_sessions_count ?? 0);
    const effAgentVal = state.revAgent || (state.revIncludeSubagents ? "__all__" : "");
    const agentSig = JSON.stringify([
      mainCnt,
      allCnt,
      subCnt,
      effAgentVal,
      agents.map((a) => [a.agent_name || "", Number(a.session_count || 0), Number(a.running_count || 0) > 0]),
    ]);
    if (agentSig !== state.revAgentSelectSig && document.activeElement !== agentSel) {
      const opts = [
        `<option value="">默认 · 仅主对话 (${mainCnt})</option>`,
        `<option value="__all__">🌐 全局 (主对话 + 所有子代理 · ${allCnt})</option>`,
        `<option value="__main__">🖥 仅主对话 (${mainCnt})</option>`,
        `<option value="__subagent__">🤖 仅子代理 / Swarm (${subCnt})</option>`,
      ];
      let hasAgSelected = ["", "__all__", "__main__", "__subagent__", "__unnamed__"].includes(effAgentVal);
      if (agents.length > 0) {
        const namedOpts = agents.map((a) => {
          const nm = String(a.agent_name || "");
          if (nm.toLowerCase() === effAgentVal.toLowerCase()) hasAgSelected = true;
          const runMark = Number(a.running_count || 0) > 0 ? " ●" : "";
          return `<option value="${escHtml(nm)}">🤖 ${escHtml(nm)} (${Number(a.session_count || 0)}${runMark})</option>`;
        });
        opts.push(`<optgroup label="按具体 Agent 过滤">${namedOpts.join("")}</optgroup>`);
      }
      opts.push(`<option value="__unnamed__">未命名 Agent 会话</option>`);
      if (!hasAgSelected && effAgentVal) {
        opts.push(`<option value="${escHtml(effAgentVal)}">🤖 ${escHtml(effAgentVal)}</option>`);
      }
      agentSel.innerHTML = opts.join("");
      state.revAgentSelectSig = agentSig;
    }
    if (document.activeElement !== agentSel) {
      agentSel.value = effAgentVal;
    }
  }

  document.querySelectorAll("#rev-range-pills .pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.revRange === state.revRange);
  });
  document.querySelectorAll("#rev-status-pills .pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.revStatus === state.revStatus);
  });
  const subBtn = document.getElementById("btn-rev-subagents");
  if (subBtn) {
    subBtn.classList.toggle("active", effSub);
    subBtn.textContent = effSub ? "✓ 包含子代理" : "包含子代理";
  }

  const sessOrdBtn = document.getElementById("btn-rev-session-order");
  if (sessOrdBtn) {
    const isAsc = state.revSessionOrder === "asc";
    sessOrdBtn.classList.toggle("is-desc", !isAsc);
    sessOrdBtn.classList.toggle("active", isAsc);
    sessOrdBtn.textContent = isAsc ? "↑ 会话: 最早正序" : "↓ 会话: 最新优先 (倒序)";
  }

  const hiddenSubHintEl = document.getElementById("rev-hidden-sub-hint");
  const hiddenSubCnt = Number(sum.hidden_subagent_match_count || 0);
  if (hiddenSubHintEl) {
    if (qStr && hiddenSubCnt > 0 && !effSub) {
      hiddenSubHintEl.hidden = false;
      hiddenSubHintEl.innerHTML = `
        <span>💡 在已隐藏的 <strong>Subagent / Swarm 子代理</strong> 对话中另有 <strong>${hiddenSubCnt}</strong> 条记录命中关键词「<code>${escHtml(qStr)}</code>」</span>
        <button type="button" class="btn-mini" id="btn-rev-hidden-sub-go">🌐 切换至全局检索</button>
      `;
      hiddenSubHintEl.querySelector("#btn-rev-hidden-sub-go")?.addEventListener("click", () => {
        state.revAgent = "__all__";
        state.revIncludeSubagents = true;
        fetchReview(false);
      });
    } else {
      hiddenSubHintEl.hidden = true;
      hiddenSubHintEl.innerHTML = "";
    }
  }

  const resCntEl = document.getElementById("rev-result-count");
  if (resCntEl) {
    const ordTxt = state.revSessionOrder === "asc" ? "会话正序" : "会话最新优先";
    const turnOrdTxt = state.revTurnDesc ? "轮次倒序" : "轮次正序";
    const qNote = qStr ? ` · 搜索「${qStr}」` : "";
    resCntEl.textContent = `命中 ${sessions.length} 条${qNote} · ${ordTxt} · ${turnOrdTxt}`;
  }

  const listEl = document.getElementById("review-sessions-list");
  if (!listEl) return;
  if (sessions.length === 0) {
    listEl.innerHTML = `
      <div class="empty-hist-box">
        <div>${qStr ? `在「${escHtml(scopeLabel)}」范围内未找到匹配「${escHtml(qStr)}」的历史对话。` : "没有匹配当前筛选条件的历史对话记录。"}</div>
        <div class="empty-hist-actions">
          ${qStr && !effSub ? `<button class="btn-mini" id="btn-rev-empty-global">🌐 切换至全局 (含子代理) 搜索</button>` : ""}
          <button class="btn-mini" id="btn-rev-reset-filters">重置全部筛选</button>
        </div>
      </div>
    `;
    document.getElementById("btn-rev-empty-global")?.addEventListener("click", () => {
      state.revAgent = "__all__";
      state.revIncludeSubagents = true;
      fetchReview(false);
    });
    document.getElementById("btn-rev-reset-filters")?.addEventListener("click", () => {
      state.revRange = "all";
      state.revCwd = "all";
      state.revStatus = "all";
      state.revSearch = "";
      state.revAgent = "";
      state.revIncludeSubagents = false;
      const inp = document.getElementById("rev-search-input");
      if (inp) inp.value = "";
      fetchReview(false);
    });
    updateReviewFloatNav();
    return;
  }

  listEl.innerHTML = sessions
    .map((s) => {
      const sid = s.session_id;
      const cached = state.revSessionCache[sid];
      const eff = cached && (cached.turns_loaded || (cached.turns || []).length) ? cached : s;
      const isExpanded = state.revExpandedIds.has(sid);
      const stCls = revStatusClass(s.status);
      const paSess = s.pending_approval || livePendingByCid[sid] || null;
      const sumObj = eff.session_summary || s.session_summary || {};
      const filesChanged = Array.isArray(sumObj.files_changed) ? sumObj.files_changed : [];
      const tags = Array.isArray(sumObj.tags) ? sumObj.tags : [];
      const llmTags = Array.isArray(sumObj.llm_tags) ? sumObj.llm_tags : [];
      const llmSum = sumObj.llm_summary || "";
      const llmErr = sumObj.llm_error || "";
      const matchedTurns = Array.isArray(s.matched_turns) ? s.matched_turns : [];
      const matchedIndices = Array.isArray(s.matched_turn_indices)
        ? s.matched_turn_indices
        : Array.isArray(eff.matched_turn_indices)
        ? eff.matched_turn_indices
        : [];
      const hitTurnSet = new Set(matchedIndices.map((x) => Number(x)));

      const tagsHtml = [
        ...tags.map((tg) => `<span class="rev-tag">${escHtml(tg)}</span>`),
        ...llmTags.map((tg) => `<span class="rev-tag tag-llm">✨ ${escHtml(tg)}</span>`),
      ].join("");

      let drawerHtml = "";
      if (isExpanded) {
        const turns = getOrderedSessionTurns(eff.turns || []);
        const isLoading = state.revLoadingIds.has(sid);
        let bodyHtml = "";
        if (isLoading && turns.length === 0) {
          bodyHtml = `<div style="color:var(--text-muted);padding:12px 0;">⏳ 正在读取完整轮次摘要…</div>`;
        } else if (turns.length === 0) {
          bodyHtml = `<div style="color:var(--text-dim);padding:8px 0;">该会话暂未记录到结构化对话轮次（可能仅初始化或为空会话）。</div>`;
        } else {
          const timelineInner = `<div class="rev-turns-timeline">${turns
            .map((t) => {
              const tCls = revStatusClass(t.status);
              const tNum = Number(t.turn_index || 0);
              const tPa = t.pending_approval || null;
              const isHit = hitTurnSet.has(tNum);
              const tSnippet = String(t.intent || "").replace(/\s+/g, " ").trim().slice(0, 26);
              const tDur = t.ended_at && t.started_at && t.ended_at > t.started_at ? ` · 耗时 ${fmtDur(t.ended_at - t.started_at)}` : "";
              const timeLbl = t.started_at ? fmtDateTimeShort(t.started_at) : "—";
              const stepLbl = t.start_step_index || t.end_step_index ? ` · Step ${t.start_step_index || 0}–${t.end_step_index || 0}` : "";
              return `
                <div class="rev-turn-card ${tCls}${tPa ? " is-pending-approval" : ""}${isHit ? " is-search-hit" : ""}" data-rev-sid="${escHtml(sid)}" data-turn-index="${tNum}" data-turn-snippet="${escHtml(tSnippet)}">
                  <div class="rev-turn-head">
                    <div class="rev-turn-ident">
                      <span class="rev-turn-num">Turn ${tNum}</span>
                      <span class="rev-status-pill ${tCls}">${escHtml(t.status || "Completed")}</span>
                      ${tPa ? pendingApprovalBadgeHtml(tPa) : ""}
                      ${isHit ? `<span class="rev-tag" style="border-color:rgba(56,189,248,0.55);color:#7dd3fc;">🔍 命中</span>` : ""}
                      ${t.termination_reason ? `<span class="rev-reason-tag">${escHtml(t.termination_reason)}</span>` : ""}
                      ${t.model ? `<span class="rev-model-pill">${escHtml(t.model)}</span>` : ""}
                      ${t.source === "hook" ? `<span class="rev-hook-badge">Hook</span>` : ""}
                    </div>
                    <div class="rev-turn-meta">
                      ${escHtml(timeLbl)}${escHtml(tDur)}${escHtml(stepLbl)} · ${fmtTok(t.total_tokens)} tok (In ${fmtTok(t.in_tokens)} / Cache ${fmtTok(t.cache_tokens)} / Out ${fmtTok(t.out_tokens)})
                    </div>
                  </div>
                  <div class="rev-turn-grid">
                    <div class="rev-turn-col">
                      <div class="rev-turn-col-lbl">🎯 指令 (Intent)</div>
                      <div class="rev-turn-col-body">${highlightTextHtml(t.intent || "—", qStr)}</div>
                    </div>
                    <div class="rev-turn-col">
                      <div class="rev-turn-col-lbl">🛠️ 关键动作与改动 (Actions)</div>
                      ${renderReviewActionsHtml(t.actions, qStr)}
                    </div>
                    <div class="rev-turn-col">
                      <div class="rev-turn-col-lbl">📌 结果摘要 (Outcome)</div>
                      <div class="rev-turn-col-body">${highlightTextHtml(t.outcome || "—", qStr)}</div>
                      ${
                        t.mode_b_summary
                          ? `<div class="rev-mode-b-box" style="margin-top:4px;"><strong>✨ AI 语义摘要:</strong> ${highlightTextHtml(t.mode_b_summary, qStr)}</div>`
                          : ""
                      }
                    </div>
                  </div>
                </div>
              `;
            })
            .join("")}</div>`;
          const minimapHtml = renderReviewMinimapHtml(sid, turns, hitTurnSet);
          bodyHtml = `<div class="rev-drawer-body">${timelineInner}${minimapHtml}</div>`;
        }

        const footerNavHtml =
          turns.length >= 2
            ? `
              <div class="rev-turns-footer">
                <span>已浏览到对话末尾（${turns.length} 轮）</span>
                <div class="rev-head-actions">
                  <button type="button" class="rev-nav-btn rev-card-top-act" data-sid="${escHtml(sid)}">⬆ 回到本对话开头</button>
                  <button type="button" class="rev-nav-btn rev-nav-collapse rev-card-collapse-act" data-sid="${escHtml(sid)}">⤴ 收起并回到原位置</button>
                  <button type="button" class="rev-nav-btn rev-page-top-act">⤒ 回到列表顶部</button>
                </div>
              </div>
            `
            : "";

        drawerHtml = `
          <div class="rev-turns-drawer">
            <div class="rev-turns-head">
              <span><strong>${escHtml((s.title || s.short_id || "").slice(0, 42))}</strong> · 轮次时间轴（共 ${Number(s.turn_count || turns.length)} 轮）</span>
              <div class="rev-head-actions">
                ${filesChanged.length > 0 ? `<span class="muted-note">改动 ${filesChanged.length} 文件</span>` : ""}
                <div class="seg-group rev-order-seg" role="group" aria-label="轮次显示顺序">
                  <button type="button" class="seg-btn rev-order-set-btn ${!state.revTurnDesc ? "active" : ""}" data-turn-desc="0" title="按对话发生顺序：Turn 1 到最新">正序 1→N</button>
                  <button type="button" class="seg-btn rev-order-set-btn ${state.revTurnDesc ? "active" : ""}" data-turn-desc="1" title="按倒序显示：最新一轮置顶 (N→1)">倒序 N→1</button>
                </div>
                ${turns.length >= 2 ? `<button type="button" class="rev-nav-btn rev-card-top-act" data-sid="${escHtml(sid)}">⬆ 开头</button><button type="button" class="rev-nav-btn rev-card-bottom-act" data-sid="${escHtml(sid)}">⬇ 末尾</button>` : ""}
                <button type="button" class="rev-nav-btn rev-nav-collapse rev-card-collapse-act" data-sid="${escHtml(sid)}">⤴ 收起回位</button>
                <button type="button" class="rev-handoff-btn rev-handoff-act" data-sid="${escHtml(sid)}">📋 Handoff</button>
              </div>
            </div>
            ${bodyHtml}
            ${footerNavHtml}
          </div>
        `;
      }

      const cmdCount = Number(
        sumObj.command_count ?? (Array.isArray(sumObj.commands_run) ? sumObj.commands_run.length : 0)
      );
      const latestIntentTxt = sumObj.latest_intent || sumObj.goal || "—";
      const latestOutcomeTxt = sumObj.latest_outcome || sumObj.last_outcome || "—";
      const hitsHtml =
        qStr && matchedTurns.length > 0
          ? `
            <div class="rev-search-hits">
              <span class="rev-hits-lbl">🔍 命中 ${matchedIndices.length || matchedTurns.length} 轮:</span>
              ${matchedTurns
                .map(
                  (mt) =>
                    `<button type="button" class="rev-hit-pill" data-sid="${escHtml(sid)}" data-turn-index="${Number(mt.turn_index || 0)}" title="点击直接展开并定位到 Turn ${Number(mt.turn_index || 0)}"><strong>T${Number(mt.turn_index || 0)}</strong>: ${highlightTextHtml(mt.snippet || "", qStr)}</button>`
                )
                .join("")}
            </div>
          `
          : "";

      return `
        <article class="rev-session-card ${stCls}${paSess ? " is-pending-approval" : ""}" data-rev-card-id="${escHtml(sid)}">
          <div class="rev-session-head" tabindex="0" role="button" aria-expanded="${isExpanded ? "true" : "false"}" data-rev-sid="${escHtml(sid)}" title="点击展开/收起轮次级 Summary 时间轴与右侧进度条">
            <div class="rev-head-main">
              <span class="lc-caret">${isExpanded ? "▾" : "▸"}</span>
              <span class="status-dot ${s.is_terminal_open || s.status === "Running" ? "active" : "idle"}" style="margin-top:4px" title="${s.is_terminal_open ? "Presence Lock 在线" : "会话已断开/空闲"}"></span>
              <div class="rev-head-body">
                <div class="rev-title-line">
                  <span class="rev-session-title">${highlightTextHtml(s.title || s.short_id, qStr)}</span>
                  <span class="rev-status-pill ${stCls}">${escHtml(revStatusLabel(s.status))}</span>
                  ${paSess ? pendingApprovalBadgeHtml(paSess) : ""}
                  ${s.agent_name ? `<span class="badge badge-agent">🤖 ${highlightTextHtml(s.agent_name, qStr)}</span>` : ""}
                  ${s.termination_reason ? `<span class="rev-reason-tag">${escHtml(s.termination_reason)}</span>` : ""}
                  ${provBadgeHtml(s.provider)}
                  ${s.surface === "desktop" ? `<span class="badge badge-desktop">Desktop</span>` : ""}
                  ${s.is_subagent ? `<span class="badge badge-sub">子代理</span>` : ""}
                  ${s.subagent_count > 0 ? `<span class="badge badge-sub">+${s.subagent_count} 子代理</span>` : ""}
                  ${s.hook_synced ? `<span class="rev-hook-badge" title="最近 Stop Hook 上报于 ${escHtml(fmtDateTimeShort(s.last_hook_at))}">⚡ Hook 已对齐</span>` : ""}
                </div>
                <div class="rev-meta-line">
                  <span title="${escHtml(sid)}">${escHtml(s.short_id)}</span>
                  ${s.cwd ? `<span class="ws-badge" title="${escHtml(s.cwd)}">${highlightTextHtml(s.cwd_short || s.cwd, qStr)}</span>` : `<span style="color:var(--text-dim)">未绑定工作区</span>`}
                  ${s.primary_model ? `<span class="rev-model-pill">${escHtml(s.primary_model)}</span>` : ""}
                  <span>${Number(s.turn_count || 0)} 轮 · ${fmtTok(s.gross_tokens)} Token (In ${fmtTok(s.in_tokens)} / Out ${fmtTok(s.out_tokens)})</span>
                  <span>最近活跃: ${fmtAgo(s.last_active_at, nowSec)}</span>
                </div>
              </div>
            </div>
            <div class="rev-head-actions">
              <button class="rev-handoff-btn rev-handoff-act" data-sid="${escHtml(sid)}" title="导出并复制包含会话目标、关键改动与最新状态的 Markdown 接力摘要">📋 一键复制 Handoff 摘要</button>
              <button class="btn-mini rev-copy-act" data-copy="agy -r ${escHtml(sid)}" title="复制继续该会话的 CLI 命令">agy -r ${escHtml(s.short_id)}</button>
              ${
                modeBOn
                  ? `<button class="btn-mini rev-modeb-act" data-sid="${escHtml(sid)}" title="后台异步旁路生成 1~2 句 AI 语义摘要与标签">✨ 生成语义摘要</button>`
                  : ""
              }
            </div>
          </div>

          <div class="rev-overview-strip">
            ${
              llmSum
                ? `<div class="rev-mode-b-box"><strong>✨ 旁路语义摘要 (${escHtml(sumObj.llm_model || "LLM")}):</strong> ${highlightTextHtml(llmSum, qStr)}</div>`
                : llmErr && modeBOn
                ? `<div style="font-size:11.5px;color:var(--amber);">⚠️ 旁路 LLM 提示: ${escHtml(llmErr)}</div>`
                : ""
            }
            <div class="rev-overview-row">
              <span><strong>最新指令:</strong> ${highlightTextHtml(latestIntentTxt, qStr)}</span>
            </div>
            <div class="rev-overview-row">
              <span><strong>阶段结论:</strong> ${highlightTextHtml(latestOutcomeTxt, qStr)}</span>
            </div>
            ${hitsHtml}
            <div class="rev-tags-row">
              ${tagsHtml}
              ${filesChanged.length > 0 ? `<span class="rev-chip chip-edit">涉及改动 ${filesChanged.length} 个文件</span>` : ""}
              ${cmdCount > 0 ? `<span class="rev-chip chip-cmd">执行命令 ${cmdCount} 次</span>` : ""}
            </div>
          </div>

          ${drawerHtml}
        </article>
      `;
    })
    .join("");

  listEl.querySelectorAll(".rev-session-head").forEach((head) => {
    bindInteractiveRow(head, () => {
      const sid = head.dataset.revSid;
      if (!sid) return;
      if (state.revExpandedIds.has(sid)) {
        collapseReviewSessionAndReturn(sid);
      } else {
        state.revExpandedIds.add(sid);
        state.revActiveSid = sid;
        const cur = ((state.revData && state.revData.sessions) || []).find((x) => x.session_id === sid);
        if (cur && !cur.turns_loaded && !state.revSessionCache[sid]) {
          loadReviewSessionDetail(sid);
        }
        state.revLastRenderSig = "";
        renderReview();
      }
    });
  });

  listEl.querySelectorAll(".rev-hit-pill").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      jumpToReviewTurn(btn.dataset.sid || "", btn.dataset.turnIndex || 0);
    });
  });

  listEl.querySelectorAll(".rev-minimap-seg").forEach((seg) => {
    seg.addEventListener("click", (ev) => {
      ev.stopPropagation();
      hideRevNodeTooltip();
      jumpToReviewTurn(seg.dataset.revSid || "", seg.dataset.turnIndex || 0);
    });
    seg.addEventListener("mouseenter", () => showRevNodeTooltip(seg));
    seg.addEventListener("focus", () => showRevNodeTooltip(seg));
    seg.addEventListener("mouseleave", () => hideRevNodeTooltip());
    seg.addEventListener("blur", () => hideRevNodeTooltip());
  });

  listEl.querySelectorAll(".rev-minimap-first-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      hideRevNodeTooltip();
      const sid = btn.dataset.sid || "";
      const card = sid ? document.querySelector(`.rev-session-card[data-rev-card-id="${CSS.escape(sid)}"]`) : null;
      const firstTurn = card ? card.querySelector(".rev-turn-card") : null;
      if (firstTurn) scrollToReviewElement(firstTurn, 66);
      else scrollToReviewCardHeader(sid, false);
    });
  });

  listEl.querySelectorAll(".rev-minimap-last-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      hideRevNodeTooltip();
      scrollToReviewCardBottom(btn.dataset.sid || "");
    });
  });

  listEl.querySelectorAll(".rev-card-top-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      scrollToReviewCardHeader(btn.dataset.sid || "", false);
    });
  });

  listEl.querySelectorAll(".rev-card-bottom-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      scrollToReviewCardBottom(btn.dataset.sid || "");
    });
  });

  listEl.querySelectorAll(".rev-card-collapse-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      collapseReviewSessionAndReturn(btn.dataset.sid || "");
    });
  });

  listEl.querySelectorAll(".rev-page-top-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  });

  listEl.querySelectorAll(".rev-order-set-btn").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const wantDesc = btn.dataset.turnDesc === "1";
      if (wantDesc !== state.revTurnDesc) {
        state.revTurnDesc = wantDesc;
        savePrefs();
        state.revLastRenderSig = "";
        renderReview();
      }
    });
  });

  listEl.querySelectorAll(".rev-handoff-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      copyReviewHandoff(btn.dataset.sid || "", btn);
    });
  });

  bindCopyButtons(listEl, ".rev-copy-act");

  listEl.querySelectorAll(".rev-modeb-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      triggerModeBSummarize(btn.dataset.sid || "", btn);
    });
  });

  updateReviewFloatNav();
}
