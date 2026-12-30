import { state, savePrefs, actions } from "./state.js";
import {
  bindCopyButtons,
  escHtml,
  fmtDateTimeShort,
  fmtDur,
  provBadgeHtml,
  safePortalHref,
} from "./utils.js";

export function updateNotifyButton() {
  const btn = document.getElementById("btn-notify-toggle");
  if (!btn) return;
  const supported = typeof Notification !== "undefined";
  if (!supported) {
    btn.textContent = "🔔 不支持通知";
    btn.disabled = true;
    btn.classList.remove("active");
    return;
  }
  btn.classList.toggle("active", state.notifyEnabled);
  btn.textContent = state.notifyEnabled ? "🔔 通知: 开" : "🔔 通知: 关";
}

export function syncControlsFromPrefs() {
  document.querySelectorAll("#window-tabs .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.win === state.window);
  });
  document.querySelectorAll("#metric-tabs .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.metric === state.metric);
  });
  document.querySelectorAll("#ais-tier-toggle .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.aisTier === state.aisBillingTier);
  });
  const refSel = document.getElementById("refresh-interval");
  if (refSel) refSel.value = String(state.refreshMs);
  document.querySelectorAll("#colab-job-scope-pills .pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.jobScope === state.colabJobScope);
  });
  document.querySelectorAll("#colab-hist-scope-pills .pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.histScope === state.colabHistScope);
  });
  const zeroBtn = document.getElementById("btn-colab-hide-zero");
  if (zeroBtn) zeroBtn.classList.toggle("active", state.colabHideZero);
  updateNotifyButton();
}

export function setRemoteControlFeedback(msg, isErr = false) {
  state.rcMessage = String(msg || "").trim();
  state.rcMessageIsErr = Boolean(isErr);
  state.rcMessageUntil = state.rcMessage ? Date.now() + 6500 : 0;
}

export function setFeishuBridgeFeedback(msg, isErr = false) {
  state.fbMessage = String(msg || "").trim();
  state.fbMessageIsErr = Boolean(isErr);
  state.fbMessageUntil = state.fbMessage ? Date.now() + 6500 : 0;
}

export function setAwayModeFeedback(msg, isErr = false) {
  state.awayMessage = String(msg || "").trim();
  state.awayMessageIsErr = Boolean(isErr);
  state.awayMessageUntil = state.awayMessage ? Date.now() + 8000 : 0;
}

export function renderAwayMode(awayInput = null) {
  const away = awayInput || state.awayLastData || (state.data && state.data.away_mode) || null;
  if (awayInput) {
    state.awayLastData = awayInput;
  }

  const widget = document.getElementById("away-header-widget");
  const toggleBtn = document.getElementById("btn-away-toggle");
  const labelEl = document.getElementById("away-label");
  const popEl = document.getElementById("away-popover");
  const bannerEl = document.getElementById("away-status-banner");

  const busy = Boolean(state.awayBusy);
  const enabled = Boolean(away && away.enabled);
  const chk = (away && away.checklist) || {};
  const overall = String(chk.overall || (enabled ? "ok" : "idle"));
  const enteredAt = Number((away && away.entered_at) || 0);
  const liveDur =
    enabled && enteredAt > 0
      ? Math.max(Number((away && away.active_duration_sec) || 0), Math.floor(Date.now() / 1000) - enteredAt)
      : 0;

  if (widget && toggleBtn && labelEl) {
    widget.classList.remove("is-active", "is-warn", "is-error", "is-busy");
    if (busy) widget.classList.add("is-busy");
    if (enabled) {
      widget.classList.add("is-active");
      if (overall === "warn") widget.classList.add("is-warn");
      else if (overall === "error") widget.classList.add("is-error");
    }

    toggleBtn.disabled = busy;
    toggleBtn.dataset.awayAction = enabled ? "exit" : "enter";
    if (busy) {
      labelEl.textContent =
        state.awayBusyAction === "enter"
          ? "⏳ 正在开启离开模式…"
          : state.awayBusyAction === "exit"
          ? "⏳ 正在退出…"
          : "⏳ 体检中…";
    } else if (enabled) {
      const prefix = overall === "error" ? "🚨" : overall === "warn" ? "⚠️" : "🛡️";
      labelEl.textContent = `${prefix} 离开中 ${fmtDur(liveDur)} · 我回来了`;
    } else {
      labelEl.textContent = "🏃 离开一会";
    }

    const tipParts = [
      enabled
        ? `离开模式运行中 (${fmtDur(liveDur)}) · 点击结束并返回正常状态`
        : "点击开启「离开一会」：拉起锁屏防休眠 + 核验 Remote 隧道与飞书强提醒",
    ];
    if (away && away.stats && away.stats.last_summary) {
      tipParts.push(away.stats.last_summary);
    }
    toggleBtn.title = tipParts.join(" · ");
  }

  if (bannerEl) {
    if (!enabled) {
      bannerEl.hidden = true;
      bannerEl.innerHTML = "";
    } else {
      bannerEl.hidden = false;
      bannerEl.classList.remove("is-warn", "is-error");
      if (overall === "warn") bannerEl.classList.add("is-warn");
      else if (overall === "error") bannerEl.classList.add("is-error");

      const checks = Array.isArray(chk.checks) ? chk.checks : [];
      const stats = (away && away.stats) || {};
      const statusIconMap = { pass: "✅", warn: "⚠️", fail: "❌", info: "ℹ️", idle: "⚪" };
      const pillsHtml = checks
        .map((c) => {
          const st = String(c.status || "info");
          const ic = statusIconMap[st] || "•";
          return `<span class="away-banner-pill st-${escHtml(st)}" title="${escHtml(c.detail || "")}">${ic} ${escHtml(c.label)}</span>`;
        })
        .join("");

      const alerted = Number(stats.approvals_alerted || 0);
      const rcHeals = Number(stats.remote_heals_during_away || 0);
      const headIcon = overall === "error" ? "🚨" : overall === "warn" ? "⚠️" : "🛡️";
      const headState = overall === "error" ? "存在未就绪项" : overall === "warn" ? "含注意项" : "全套防护正常";

      bannerEl.innerHTML = `
        <div class="away-banner-head">
          <div class="away-banner-title">
            <span>${headIcon} 「离开一会」防护运行中 · ${escHtml(headState)}</span>
            <span style="font-family:var(--font-mono);font-size:11.5px;opacity:.92">已离开 ${escHtml(fmtDur(liveDur))} · 强提醒 ${alerted} 次 · Remote 自愈 ${rcHeals} 次</span>
          </div>
          <div class="away-banner-actions">
            <button type="button" id="btn-away-banner-check" class="btn-mini" ${busy ? "disabled" : ""}>🔍 体检</button>
            <button type="button" id="btn-away-banner-detail" class="btn-mini">⚙️ 清单与设置</button>
            <button type="button" id="btn-away-banner-exit" class="btn-mini away-banner-return-btn" ${busy ? "disabled" : ""}>🏠 我回来了 (关闭)</button>
          </div>
        </div>
        <div class="away-banner-pills">
          ${pillsHtml}
          <span class="away-banner-pill" title="macOS 合上盖子会触发硬件休眠断网；请直接按快捷键锁屏并保持开盖">💡 请用 ⌃⌘Q 锁屏（勿合盖）</span>
        </div>
      `;

      document.getElementById("btn-away-banner-check")?.addEventListener("click", (ev) => {
        ev.stopPropagation();
        triggerAwayMode("check");
      });
      document.getElementById("btn-away-banner-detail")?.addEventListener("click", (ev) => {
        ev.stopPropagation();
        state.awayPopoverOpen = !state.awayPopoverOpen;
        state.rcPopoverOpen = false;
        state.fbPopoverOpen = false;
        renderRemoteControl();
        renderFeishuBridge();
        renderAwayMode();
        if (state.awayPopoverOpen) fetchAwayMode(true);
      });
      document.getElementById("btn-away-banner-exit")?.addEventListener("click", (ev) => {
        ev.stopPropagation();
        triggerAwayMode("exit");
      });
    }
  }

  if (!popEl) return;
  popEl.hidden = !state.awayPopoverOpen;
  if (!state.awayPopoverOpen) return;

  const badgeEl = document.getElementById("away-pop-badge");
  if (badgeEl) {
    badgeEl.classList.remove("st-running", "st-degraded", "st-stopped");
    if (enabled && overall === "ok") {
      badgeEl.classList.add("st-running");
      badgeEl.textContent = `守护中 ${fmtDur(liveDur)}`;
    } else if (enabled) {
      badgeEl.classList.add("st-degraded");
      badgeEl.textContent = overall === "error" ? "存在异常" : "有注意项";
    } else {
      badgeEl.classList.add("st-stopped");
      badgeEl.textContent = "未开启";
    }
  }

  const msgEl = document.getElementById("away-msg");
  if (msgEl) {
    if (state.awayMessage && Date.now() <= state.awayMessageUntil) {
      msgEl.hidden = false;
      msgEl.classList.toggle("is-error", state.awayMessageIsErr);
      msgEl.textContent = state.awayMessage;
    } else {
      msgEl.hidden = true;
      msgEl.textContent = "";
    }
  }

  const cfg = (away && away.config) || {};
  const strongChk = document.getElementById("away-opt-strong-notify");
  const repSel = document.getElementById("away-opt-repeat-sec");
  const healChk = document.getElementById("away-opt-auto-heal");
  if (strongChk) {
    if (document.activeElement !== strongChk && !state.awayCfgBusy) {
      strongChk.checked = cfg.strong_approval_notify !== false;
    }
    strongChk.disabled = busy || Boolean(state.awayCfgBusy);
  }
  if (repSel) {
    const repVal = String(cfg.approval_repeat_sec || 120);
    if (document.activeElement !== repSel && !state.awayCfgBusy && [...repSel.options].some((o) => o.value === repVal)) {
      repSel.value = repVal;
    }
    repSel.disabled = busy || Boolean(state.awayCfgBusy);
  }
  if (healChk) {
    if (document.activeElement !== healChk && !state.awayCfgBusy) {
      healChk.checked = Boolean(cfg.auto_heal_remote);
    }
    healChk.disabled = busy || Boolean(state.awayCfgBusy);
  }

  const bodyEl = document.getElementById("away-pop-body");
  if (bodyEl) {
    if (!away) {
      bodyEl.innerHTML = `<div class="rc-empty">正在读取离开模式状态…</div>`;
    } else {
      const checks = Array.isArray(chk.checks) ? chk.checks : [];
      const stats = away.stats || {};
      const iconMap = { pass: "✅", warn: "⚠️", fail: "❌", info: "ℹ️", idle: "⚪" };
      const rowsHtml = checks.length
        ? checks
            .map((c) => {
              const st = String(c.status || "info");
              return `
                <div class="away-check-row st-${escHtml(st)}">
                  <span class="away-check-left">${iconMap[st] || "•"} ${escHtml(c.label)}</span>
                  <span class="away-check-detail">${escHtml(c.detail || "")}</span>
                </div>
              `;
            })
            .join("")
        : `<div class="rc-empty">点击「🔍 立即体检」查看防休眠、电源、Remote 与飞书准备情况。</div>`;

      const lastChkTxt = chk.checked_at ? fmtDateTimeShort(chk.checked_at) : "尚未体检";
      const statsLine = enabled
        ? `本次离开 ${fmtDur(liveDur)} · 强提醒 ${Number(stats.approvals_alerted || 0)} 次 (催办 ${Number(stats.approval_repeats_sent || 0)}) · Remote 自愈 ${Number(stats.remote_heals_during_away || 0)} 次 · 最近巡检 ${lastChkTxt}`
        : `${stats.last_summary || "开启后将自动拉起锁屏防休眠 (caffeinate -dimsu)、核验 Remote 与飞书推送并在手机确认上线。"} · 巡检 ${lastChkTxt}`;

      bodyEl.innerHTML = `
        <div class="away-checklist">${rowsHtml}</div>
        <div class="away-tip-box">
          💡 <strong>离席提示：</strong>使用 <code>⌃⌘Q</code> 锁定屏幕即可离开，macOS 会在亮/熄屏锁屏下继续联网运转；<strong>请勿合上笔记本盖子</strong>，否则硬件磁吸会强制睡眠断网。
        </div>
        <div style="font-size:11px;color:var(--text-dim);font-family:var(--font-mono)">${escHtml(statsLine)}</div>
      `;
    }
  }

  const popToggle = document.getElementById("btn-away-pop-toggle");
  if (popToggle) {
    popToggle.disabled = busy;
    popToggle.dataset.awayAction = enabled ? "exit" : "enter";
    popToggle.classList.remove("is-stop", "is-start");
    popToggle.classList.add(enabled ? "is-stop" : "is-start");
    popToggle.textContent = busy
      ? state.awayBusyAction === "enter"
        ? "⏳ 正在开启防护…"
        : state.awayBusyAction === "exit"
        ? "⏳ 正在恢复正常状态…"
        : "⏳ 正在自检…"
      : enabled
      ? "🏠 我回来了（结束离开模式）"
      : "🏃 确认离开（一键开启全套防护）";
  }
  const popCheck = document.getElementById("btn-away-pop-check");
  if (popCheck) popCheck.disabled = busy;
  const refBtn = document.getElementById("btn-away-refresh");
  if (refBtn) {
    refBtn.disabled = busy || Boolean(state.awayRefreshing);
    refBtn.textContent = state.awayRefreshing ? "⏳ 自检中…" : "🔍 自检";
  }
}

export async function fetchAwayMode(forceRefresh = true) {
  if (state.awayRefreshing || state.awayBusy) return;
  state.awayRefreshing = true;
  renderAwayMode();
  try {
    const resp = await fetch(`/api/away-mode?refresh=${forceRefresh ? "1" : "0"}`);
    const data = await resp.json();
    if (data && data.away_mode) {
      if (state.data) state.data.away_mode = data.away_mode;
      renderAwayMode(data.away_mode);
    }
  } catch (err) {
    setAwayModeFeedback(`状态刷新失败: ${err.message}`, true);
  } finally {
    state.awayRefreshing = false;
    renderAwayMode();
  }
}

export async function triggerAwayMode(explicitAction = "") {
  if (state.awayBusy) return;
  const cur = state.awayLastData || (state.data && state.data.away_mode) || {};
  const valid = new Set(["enter", "exit", "toggle", "check"]);
  const act = valid.has(explicitAction) ? explicitAction : cur.enabled ? "exit" : "enter";

  state.awayBusy = true;
  state.awayBusyAction = act;
  renderAwayMode();
  try {
    const resp = await fetch("/api/away-mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: act }),
    });
    const res = await resp.json().catch(() => ({}));
    if (res && res.away_mode) {
      if (state.data) state.data.away_mode = res.away_mode;
      state.awayLastData = res.away_mode;
    }
    if (res && res.remote_control) {
      if (state.data) state.data.remote_control = res.remote_control;
      state.rcLastData = res.remote_control;
    }
    if (res && res.feishu_bridge) {
      if (state.data) state.data.feishu_bridge = res.feishu_bridge;
      state.fbLastData = res.feishu_bridge;
    }
    if (!resp.ok || !res.ok) {
      setAwayModeFeedback(res.message || `操作失败 (HTTP ${resp.status})`, true);
    } else {
      setAwayModeFeedback(res.message || "操作完成", false);
      if (act === "enter" && res.away_mode && res.away_mode.checklist && res.away_mode.checklist.overall === "error") {
        state.awayPopoverOpen = true;
      }
    }
  } catch (err) {
    setAwayModeFeedback(`请求失败: ${err.message}`, true);
  } finally {
    state.awayBusy = false;
    state.awayBusyAction = "";
    renderAwayMode();
    renderRemoteControl();
    renderFeishuBridge();
  }
}

export async function updateAwayConfig(patch = {}) {
  if (state.awayCfgBusy) return;
  state.awayCfgBusy = true;
  renderAwayMode();
  try {
    const resp = await fetch("/api/away-mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "config", ...patch }),
    });
    const res = await resp.json().catch(() => ({}));
    if (res && res.away_mode) {
      if (state.data) state.data.away_mode = res.away_mode;
      state.awayLastData = res.away_mode;
    }
    if (!resp.ok || !res.ok) {
      setAwayModeFeedback(res.message || `设置保存失败 (HTTP ${resp.status})`, true);
    } else {
      setAwayModeFeedback(res.message || "离开模式设置已更新", false);
    }
  } catch (err) {
    setAwayModeFeedback(`设置保存失败: ${err.message}`, true);
  } finally {
    state.awayCfgBusy = false;
    renderAwayMode();
  }
}

export function renderRemoteControl(rcInput = null) {
  const rc = rcInput || state.rcLastData || (state.data && state.data.remote_control) || null;
  if (rcInput) {
    state.rcLastData = rcInput;
  }

  const widget = document.getElementById("rc-header-widget");
  const detailBtn = document.getElementById("btn-rc-detail");
  const labelEl = document.getElementById("rc-label");
  const toggleBtn = document.getElementById("btn-rc-toggle");
  const popEl = document.getElementById("rc-popover");
  if (!widget || !labelEl || !toggleBtn) return;

  const busy = Boolean(state.rcBusy);
  const status = rc ? String(rc.status || "stopped") : "stopped";
  const running = Boolean(rc && rc.running);
  const installed = !rc || rc.installed !== false;
  const cloudDown = Boolean(running && rc && rc.cloud_connected === false);
  const ar = (rc && rc.auto_reconnect) || {};
  const arEnabled = Boolean(ar.enabled);
  const arBreakerOpen = Boolean(ar.circuit_open);

  widget.classList.remove("is-running", "is-stopped", "is-degraded", "is-busy", "is-proc-alive");
  if (running) widget.classList.add("is-proc-alive");
  if (busy) {
    widget.classList.add("is-busy");
  } else if (running && status === "running") {
    widget.classList.add("is-running");
  } else if (status === "degraded" || status === "unavailable") {
    widget.classList.add("is-degraded");
  } else {
    widget.classList.add("is-stopped");
  }

  if (busy) {
    labelEl.textContent =
      state.rcBusyAction === "stop"
        ? "Remote: 断开中…"
        : state.rcBusyAction === "start" || state.rcBusyAction === "connect"
        ? "Remote: 连接中…"
        : state.rcBusyAction === "restart" || state.rcBusyAction === "reset_breaker"
        ? "Remote: 重连中…"
        : "Remote: 刷新中…";
  } else if (!rc) {
    labelEl.textContent = "Remote: 检测中";
  } else if (status === "running") {
    labelEl.textContent = rc.cloud_connected === true ? "Remote: 已连接" : "Remote: 连接中";
  } else if (status === "unavailable") {
    labelEl.textContent = "Remote: 未安装";
  } else if (status === "degraded") {
    if (arBreakerOpen) {
      labelEl.textContent = "Remote: 重连熔断";
    } else if (cloudDown && arEnabled && Number(ar.backoff_sec || 0) > 0) {
      labelEl.textContent = "Remote: 自动重连中";
    } else {
      labelEl.textContent = cloudDown ? "Remote: 云端断连" : running ? "Remote: 异常运行" : "Remote: 异常";
    }
  } else {
    labelEl.textContent = arEnabled ? "Remote: 已停止" : "Remote: 按需待命";
  }

  if (detailBtn && rc) {
    const tipParts = [`状态: ${rc.state_label || status}`];
    tipParts.push(
      arBreakerOpen
        ? "自动重连: 已熔断"
        : arEnabled
        ? ar.user_stopped
          ? "自动重连: 待启动(已手动停)"
          : "自动重连: 守护中"
        : "模式: 按需连接（默认不后台保活）"
    );
    if (rc.pid) tipParts.push(`PID: ${rc.pid}`);
    if (rc.instance_name) tipParts.push(`实例: ${rc.instance_name}`);
    if (running && rc.uptime_sec > 0) tipParts.push(`已运行: ${fmtDur(rc.uptime_sec)}`);
    if (rc.error) tipParts.push(`提示: ${rc.error}`);
    tipParts.push("点击查看 agy remote-control 详情与日志");
    detailBtn.title = tipParts.join(" · ");
  }

  toggleBtn.disabled = busy || !rc || !installed;
  toggleBtn.dataset.rcAction = cloudDown ? "restart" : running ? "stop" : "start";
  if (busy) {
    toggleBtn.textContent =
      state.rcBusyAction === "stop"
        ? "断开中"
        : state.rcBusyAction === "start" || state.rcBusyAction === "connect"
        ? "连接中"
        : state.rcBusyAction === "restart"
        ? "重连中"
        : "同步中";
  } else if (!rc) {
    toggleBtn.textContent = "—";
  } else if (!installed) {
    toggleBtn.textContent = "不可用";
  } else if (cloudDown) {
    toggleBtn.textContent = "重连";
  } else {
    toggleBtn.textContent = running ? "断开" : "连接";
  }
  toggleBtn.title = !installed
    ? "未检测到可执行 agy 二进制文件"
    : cloudDown
    ? "检测到云端 WebChannel 已断连，点击重启以尝试重连"
    : running
    ? "立即断开并停止 agy remote-control（按需节省资源）"
    : "按需开启 agy remote-control 以便打开网页控制端";

  if (!popEl) return;
  popEl.hidden = !state.rcPopoverOpen;
  if (!state.rcPopoverOpen) return;

  const badgeEl = document.getElementById("rc-pop-badge");
  if (badgeEl) {
    badgeEl.classList.remove("st-running", "st-degraded", "st-stopped");
    if (running && status === "running") badgeEl.classList.add("st-running");
    else if (status === "degraded" || status === "unavailable") badgeEl.classList.add("st-degraded");
    else badgeEl.classList.add("st-stopped");
    badgeEl.textContent = rc ? rc.state_label || status : "检测中";
  }

  const msgEl = document.getElementById("rc-msg");
  if (msgEl) {
    if (state.rcMessage && Date.now() <= state.rcMessageUntil) {
      msgEl.hidden = false;
      msgEl.classList.toggle("is-error", state.rcMessageIsErr);
      msgEl.textContent = state.rcMessage;
    } else {
      msgEl.hidden = true;
      msgEl.textContent = "";
    }
  }

  const bodyEl = document.getElementById("rc-pop-body");
  if (bodyEl) {
    if (!rc) {
      bodyEl.innerHTML = `<div class="rc-empty">正在等待探测数据…</div>`;
    } else {
      const dstates =
        Array.isArray(rc.daemon_states) && rc.daemon_states.length ? rc.daemon_states.join(", ") : status;
      const pidTxt = rc.pid
        ? `PID ${rc.pid}${rc.rss_mib != null ? ` · ${Number(rc.rss_mib).toFixed(1)} MiB` : ""}`
        : "未运行";
      const upTxt = running && rc.uptime_sec > 0 ? fmtDur(rc.uptime_sec) : "—";
      const chkTxt = rc.checked_at ? fmtDateTimeShort(rc.checked_at) : "—";
      const lcTxt = rc.launchd_loaded
        ? `已加载${rc.launchd_pid ? ` (PID ${rc.launchd_pid})` : ""}`
        : "未加载";
      const lcExit =
        rc.launchd_last_exit !== null && rc.launchd_last_exit !== undefined
          ? `LastExit ${rc.launchd_last_exit}`
          : "LastExit —";
      let cloudTxt = "未知";
      if (rc.cloud_connected === true) {
        const outCnt =
          rc.outbound_conns !== null && rc.outbound_conns !== undefined
            ? ` · ${rc.outbound_conns} 条出站连接`
            : "";
        cloudTxt = `🟢 已连接${outCnt}`;
      } else if (rc.cloud_connected === false) {
        const reasonTag = rc.cloud_state === "auth_lost" ? "认证失效 (has_token=false)" : "隧道已关闭";
        const sinceTag = rc.last_disconnect_at ? ` · ${rc.last_disconnect_at}` : "";
        const outCnt =
          rc.outbound_conns !== null && rc.outbound_conns !== undefined ? ` · 出站 ${rc.outbound_conns}` : "";
        cloudTxt = `🟠 已断连: ${reasonTag}${sinceTag}${outCnt}`;
      } else if (!running) {
        cloudTxt = "未启动";
      } else if (rc.cloud_state === "starting") {
        cloudTxt = "🟡 正在握手连接…";
      }
      const portal = safePortalHref(rc.portal_url);
      const instHtml = rc.instance_name
        ? `<code>${escHtml(rc.instance_name)}</code>
           <button type="button" class="btn-mini rc-copy-inst-btn" data-copy="${escHtml(rc.instance_name)}">📋 复制</button>
           ${portal ? `<a class="rc-portal-link" href="${escHtml(portal)}" target="_blank" rel="noopener noreferrer">打开入口 ↗</a>` : ""}`
        : `<span style="color:var(--text-dim)">未分配（启动守护进程后自动分配）</span>`;
      const cliLines = Array.isArray(rc.cli_log_tail) ? rc.cli_log_tail : [];
      const logLines = cliLines.length ? cliLines : Array.isArray(rc.log_tail) ? rc.log_tail : [];
      const displayLogPath = cliLines.length && rc.cli_log_path ? rc.cli_log_path : rc.logs_path || "";
      const logsHtml = logLines.length
        ? escHtml(logLines.join("\n"))
        : "（暂无守护进程日志或日志文件尚未生成）";

      const nowSec = Math.floor(Date.now() / 1000);
      const failCnt = Number(ar.consecutive_failures || 0);
      const maxFail = Number(ar.max_failures || 5);
      const strikes = Number(ar.consecutive_unhealthy || 0);
      const strikesReq = Number(ar.unhealthy_strikes_required || 2);
      const retryRem = Number(ar.next_retry_at || 0) > nowSec ? Number(ar.next_retry_at) - nowSec : 0;
      let guardStatusTxt = "🟢 守护中（每 5s 巡检 · 认证失效/崩溃秒级拉起，普通断连 2 次确认）";
      if (arBreakerOpen) {
        guardStatusTxt = `🔴 已熔断暂停 (${failCnt}/${maxFail} 次失败)`;
      } else if (!arEnabled) {
        guardStatusTxt = "⚪ 按需连接（默认不后台保活，需要看 Remote 时点击开启即可）";
      } else if (ar.user_stopped) {
        guardStatusTxt = "🛑 已手动停止（等待手动开启，不自动拉起）";
      } else if (retryRem > 0) {
        guardStatusTxt = `⏳ 退避等待重试 (${retryRem}s 后第 ${failCnt + 1} 次)`;
      } else if (strikes > 0) {
        guardStatusTxt = `🟡 断连复核中 (${strikes}/${strikesReq})`;
      }
      const totalRec = Number(ar.total_reconnects || 0);
      const lastRecAt = Number(ar.last_attempt_at || 0);
      const lastRecBadge = ar.last_attempt_ok === true ? "成功" : ar.last_attempt_ok === false ? "失败" : "握手中";
      const guardMetaParts = [`累计恢复 ${totalRec} 次`];
      if (lastRecAt > 0) {
        guardMetaParts.push(`最近 ${fmtDateTimeShort(lastRecAt)} (${lastRecBadge})`);
      }
      const errBannerTxt = arBreakerOpen && ar.circuit_reason ? ar.circuit_reason : rc.error || "";

      bodyEl.innerHTML = `
        <div class="rc-kv-grid">
          <div class="rc-kv-item">
            <span class="rc-kv-lbl">守护进程状态</span>
            <span class="rc-kv-val">${escHtml(rc.state_label || status)} (${escHtml(dstates)})</span>
          </div>
          <div class="rc-kv-item">
            <span class="rc-kv-lbl">云端 WebChannel 隧道</span>
            <span class="rc-kv-val">${escHtml(cloudTxt)}</span>
          </div>
          <div class="rc-kv-item">
            <span class="rc-kv-lbl">进程 PID / 内存</span>
            <span class="rc-kv-val">${escHtml(pidTxt)}</span>
          </div>
          <div class="rc-kv-item">
            <span class="rc-kv-lbl">运行时长 / 最近探测</span>
            <span class="rc-kv-val">${escHtml(upTxt)} · ${escHtml(chkTxt)}</span>
          </div>
          <div class="rc-kv-item full">
            <span class="rc-kv-lbl">断联自动重连守护 (${escHtml(guardMetaParts.join(" · "))})</span>
            <span class="rc-kv-val">${escHtml(guardStatusTxt)}</span>
            ${ar.last_attempt_msg ? `<span style="color:var(--text-dim);font-size:10.5px;font-family:var(--font-mono)">${escHtml(ar.last_attempt_msg)}</span>` : ""}
          </div>
          <div class="rc-kv-item full">
            <span class="rc-kv-lbl">Launchd (<code>${escHtml(rc.launchd_label || "com.google.antigravity-cli-daemon")}</code>)</span>
            <span class="rc-kv-val">${escHtml(lcTxt)} · ${escHtml(lcExit)}</span>
          </div>
          <div class="rc-kv-item full">
            <span class="rc-kv-lbl">远程实例名称 & 访问入口</span>
            <span class="rc-kv-val">${instHtml}</span>
          </div>
          <div class="rc-kv-item full">
            <span class="rc-kv-lbl">实时日志末尾 (<code>${escHtml(displayLogPath)}</code>)</span>
            <div class="rc-log-box">${logsHtml}</div>
          </div>
        </div>
        ${errBannerTxt ? `<div class="rc-err-box">⚠️ ${escHtml(errBannerTxt)}</div>` : ""}
      `;

      bindCopyButtons(bodyEl, ".rc-copy-inst-btn", "失败");
    }
  }

  const autoChk = document.getElementById("rc-opt-autoreconnect");
  const feishuChk = document.getElementById("rc-opt-feishu-notify");
  if (autoChk) {
    if (document.activeElement !== autoChk && !state.rcCfgBusy) {
      autoChk.checked = Boolean(ar.enabled);
    }
    autoChk.disabled = busy || Boolean(state.rcCfgBusy) || !rc;
  }
  if (feishuChk) {
    if (document.activeElement !== feishuChk && !state.rcCfgBusy) {
      feishuChk.checked = ar.feishu_notify_enabled !== false;
    }
    feishuChk.disabled = busy || Boolean(state.rcCfgBusy) || !rc;
  }

  const optsRow = popEl.querySelector(".rc-pop-options");
  if (optsRow) optsRow.hidden = running;
  const sessChk = document.getElementById("rc-opt-session");
  const nameIn = document.getElementById("rc-opt-name");
  if (rc && !state.rcOptsInitialized && ar.last_start_options) {
    if (sessChk && !sessChk.dataset.dirty && document.activeElement !== sessChk) {
      sessChk.checked = Boolean(ar.last_start_options.session);
    }
    if (nameIn && !nameIn.dataset.dirty && document.activeElement !== nameIn && !nameIn.value) {
      nameIn.value = String(ar.last_start_options.name || "");
    }
    state.rcOptsInitialized = true;
  }
  if (sessChk) sessChk.disabled = busy || !installed;
  if (nameIn) nameIn.disabled = busy || !installed;

  const popToggle = document.getElementById("btn-rc-pop-toggle");
  if (popToggle) {
    popToggle.disabled = busy || !rc || !installed;
    popToggle.dataset.rcAction = running ? "stop" : "start";
    popToggle.classList.remove("is-stop", "is-start");
    popToggle.classList.add(running ? "is-stop" : "is-start");
    if (busy) {
      popToggle.textContent =
        state.rcBusyAction === "stop"
          ? "⏳ 正在停止守护进程…"
          : state.rcBusyAction === "start"
          ? "⏳ 正在启动守护进程…"
          : state.rcBusyAction === "restart" || state.rcBusyAction === "reset_breaker"
          ? "⏳ 正在重启重连…"
          : "⏳ 正在刷新状态…";
    } else if (!installed) {
      popToggle.textContent = "未找到 agy 可执行文件";
    } else if (running) {
      popToggle.textContent = "🔌 断开 Remote (stop)";
    } else {
      popToggle.textContent = "🔗 按需连接 Remote (start)";
    }
  }

  const popRestartBtn = document.getElementById("btn-rc-pop-restart");
  if (popRestartBtn) {
    popRestartBtn.hidden = !((running || status === "degraded") && installed);
    popRestartBtn.disabled = busy;
  }

  const resetBreakerBtn = document.getElementById("btn-rc-pop-reset-breaker");
  if (resetBreakerBtn) {
    resetBreakerBtn.hidden = !(arBreakerOpen && installed);
    resetBreakerBtn.disabled = busy || Boolean(state.rcCfgBusy);
  }

  const forceStopBtn = document.getElementById("btn-rc-pop-stop");
  if (forceStopBtn) {
    forceStopBtn.hidden = !(status === "degraded" && !running && installed);
    forceStopBtn.disabled = busy;
  }

  const refBtn = document.getElementById("btn-rc-refresh");
  if (refBtn) {
    refBtn.disabled = busy || Boolean(state.rcRefreshing);
    refBtn.textContent = state.rcRefreshing ? "⏳ 刷新中…" : "↻ 刷新";
  }
}

export async function fetchRemoteControl(forceRefresh = true) {
  if (state.rcRefreshing || state.rcBusy) return;
  state.rcRefreshing = true;
  renderRemoteControl();
  try {
    const resp = await fetch(`/api/remote-control?refresh=${forceRefresh ? "1" : "0"}`);
    const data = await resp.json();
    if (data && data.remote_control) {
      if (state.data) state.data.remote_control = data.remote_control;
      renderRemoteControl(data.remote_control);
    }
  } catch (err) {
    setRemoteControlFeedback(`状态刷新失败: ${err.message}`, true);
  } finally {
    state.rcRefreshing = false;
    renderRemoteControl();
  }
}

export async function updateRemoteControlConfig(patch = {}) {
  if (state.rcCfgBusy) return;
  state.rcCfgBusy = true;
  renderRemoteControl();
  try {
    const resp = await fetch("/api/remote-control", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "set_auto_reconnect", ...patch }),
    });
    const res = await resp.json().catch(() => ({}));
    if (res && res.remote_control) {
      if (state.data) state.data.remote_control = res.remote_control;
      state.rcLastData = res.remote_control;
    }
    if (!resp.ok || !res.ok) {
      setRemoteControlFeedback(res.message || `配置更新失败 (HTTP ${resp.status})`, true);
    } else {
      setRemoteControlFeedback(res.message || "自动重连配置已保存", false);
    }
  } catch (err) {
    setRemoteControlFeedback(`配置保存失败: ${err.message}`, true);
  } finally {
    state.rcCfgBusy = false;
    renderRemoteControl();
  }
}

export async function toggleRemoteControl(explicitAction = "") {
  if (state.rcBusy) return;
  const rc = state.rcLastData || (state.data && state.data.remote_control) || {};
  const validExplicit =
    explicitAction === "start" ||
    explicitAction === "stop" ||
    explicitAction === "restart" ||
    explicitAction === "reset_breaker";
  const act = validExplicit ? explicitAction : rc.running ? "stop" : "start";
  const sendOpts = act === "start" || act === "restart" || act === "reset_breaker";
  const sessChk = document.getElementById("rc-opt-session");
  const nameIn = document.getElementById("rc-opt-name");
  const lastOpts = (rc && rc.auto_reconnect && rc.auto_reconnect.last_start_options) || {};
  const session = sendOpts
    ? sessChk && state.rcOptsInitialized
      ? Boolean(sessChk.checked)
      : Boolean(lastOpts.session)
    : false;
  const name = sendOpts
    ? nameIn && state.rcOptsInitialized
      ? String(nameIn.value || "").trim()
      : String(lastOpts.name || "").trim()
    : "";

  state.rcBusy = true;
  state.rcBusyAction = act;
  renderRemoteControl();
  try {
    const payload =
      act === "reset_breaker" ? { action: "reset_breaker", reconnect: true, session, name } : { action: act, session, name };
    const resp = await fetch("/api/remote-control", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const res = await resp.json().catch(() => ({}));
    if (res && res.remote_control) {
      if (state.data) state.data.remote_control = res.remote_control;
      state.rcLastData = res.remote_control;
    }
    if (!resp.ok || !res.ok) {
      setRemoteControlFeedback(res.message || `操作失败 (HTTP ${resp.status})`, true);
    } else {
      setRemoteControlFeedback(
        res.message ||
          (act === "stop"
            ? "已停止 Remote Control 守护进程"
            : act === "restart" || act === "reset_breaker"
            ? "已重启 Remote Control 守护进程"
            : "已启动 Remote Control 守护进程"),
        false
      );
    }
  } catch (err) {
    setRemoteControlFeedback(`请求失败: ${err.message}`, true);
  } finally {
    state.rcBusy = false;
    state.rcBusyAction = "";
    renderRemoteControl();
  }
}

export function renderFeishuBridge(fbInput = null) {
  const fb = fbInput || state.fbLastData || (state.data && state.data.feishu_bridge) || null;
  if (fbInput) {
    state.fbLastData = fbInput;
  }

  const widget = document.getElementById("fb-header-widget");
  const detailBtn = document.getElementById("btn-fb-detail");
  const labelEl = document.getElementById("fb-label");
  const toggleBtn = document.getElementById("btn-fb-toggle");
  const popEl = document.getElementById("fb-popover");
  if (!widget || !labelEl || !toggleBtn) return;

  const busy = Boolean(state.fbBusy);
  const status = fb ? String(fb.status || "stopped") : "stopped";
  const running = Boolean(fb && fb.running);
  const installed = !fb || fb.installed !== false;
  const sessInfo = (fb && fb.sessions) || {};
  const activeCnt = Number(sessInfo.active || 0);
  const waitCnt = Number(sessInfo.waiting_approval || 0);

  widget.classList.remove("is-running", "is-stopped", "is-degraded", "is-busy", "is-proc-alive");
  if (running) widget.classList.add("is-proc-alive");
  if (busy) {
    widget.classList.add("is-busy");
  } else if (running && status === "running") {
    widget.classList.add("is-running");
  } else if (status === "degraded" || status === "unavailable") {
    widget.classList.add("is-degraded");
  } else {
    widget.classList.add("is-stopped");
  }

  if (busy) {
    labelEl.textContent =
      state.fbBusyAction === "stop"
        ? "飞书: 停止中…"
        : state.fbBusyAction === "start"
        ? "飞书: 启动中…"
        : state.fbBusyAction === "restart"
        ? "飞书: 重启中…"
        : "飞书: 同步中…";
  } else if (!fb) {
    labelEl.textContent = "飞书: 检测中";
  } else if (status === "running") {
    labelEl.textContent = activeCnt > 0 ? `飞书: 运行中 (${activeCnt})` : "飞书: WS 已连";
  } else if (status === "unavailable") {
    labelEl.textContent = "飞书: 未部署";
  } else if (status === "degraded") {
    labelEl.textContent = running ? "飞书: WS 异常" : "飞书: 待配置";
  } else {
    labelEl.textContent = "飞书: 已停止";
  }

  if (detailBtn && fb) {
    const tipParts = [`状态: ${fb.state_label || status}`];
    if (fb.pid) tipParts.push(`PID: ${fb.pid}`);
    if (fb.ws_connected) tipParts.push(`WebSocket 已连接${fb.conn_id ? ` (conn ${fb.conn_id})` : ""}`);
    if (activeCnt > 0) tipParts.push(`托管会话: ${activeCnt} 活跃`);
    if (waitCnt > 0) tipParts.push(`待审批: ${waitCnt}`);
    if (fb.stay_awake) tipParts.push("防休眠: ON");
    if (fb.error) tipParts.push(`提示: ${fb.error}`);
    tipParts.push("点击查看 agy-feishu-bridge 详情与操作");
    detailBtn.title = tipParts.join(" · ");
  }

  const canControl = Boolean(fb && installed && fb.cli_bin);
  const degradedRunning = Boolean(running && status === "degraded");
  toggleBtn.disabled = busy || !fb || !canControl;
  toggleBtn.dataset.fbAction = degradedRunning ? "restart" : running ? "stop" : "start";
  if (busy) {
    toggleBtn.textContent =
      state.fbBusyAction === "stop"
        ? "停止中"
        : state.fbBusyAction === "start"
        ? "启动中"
        : state.fbBusyAction === "restart"
        ? "重启中"
        : "同步中";
  } else if (!fb) {
    toggleBtn.textContent = "—";
  } else if (!canControl) {
    toggleBtn.textContent = "不可用";
  } else if (degradedRunning) {
    toggleBtn.textContent = "重启";
  } else {
    toggleBtn.textContent = running ? "关闭" : "开启";
  }
  toggleBtn.title = !canControl
    ? "未检测到 agy-feishu 控制脚本"
    : degradedRunning
    ? "重启 agy-feishu-bridge 恢复飞书 WebSocket"
    : running
    ? "停止 agy-feishu-bridge 飞书桥接守护进程"
    : "启动 agy-feishu-bridge 飞书桥接守护进程";

  if (!popEl) return;
  popEl.hidden = !state.fbPopoverOpen;
  if (!state.fbPopoverOpen) return;

  const badgeEl = document.getElementById("fb-pop-badge");
  if (badgeEl) {
    badgeEl.classList.remove("st-running", "st-degraded", "st-stopped");
    if (running && status === "running") badgeEl.classList.add("st-running");
    else if (status === "degraded" || status === "unavailable") badgeEl.classList.add("st-degraded");
    else badgeEl.classList.add("st-stopped");
    badgeEl.textContent = fb ? fb.state_label || status : "检测中";
  }

  const msgEl = document.getElementById("fb-msg");
  if (msgEl) {
    if (state.fbMessage && Date.now() <= state.fbMessageUntil) {
      msgEl.hidden = false;
      msgEl.classList.toggle("is-error", state.fbMessageIsErr);
      msgEl.textContent = state.fbMessage;
    } else {
      msgEl.hidden = true;
      msgEl.textContent = "";
    }
  }

  const bodyEl = document.getElementById("fb-pop-body");
  if (bodyEl) {
    if (!fb) {
      bodyEl.innerHTML = `<div class="rc-empty">正在等待探测数据…</div>`;
    } else {
      const cfg = fb.config || {};
      const pidTxt = fb.pid
        ? `PID ${fb.pid}${fb.rss_mib != null ? ` · ${Number(fb.rss_mib).toFixed(1)} MiB` : ""}`
        : "未运行";
      const upTxt = running && fb.uptime_sec > 0 ? fmtDur(fb.uptime_sec) : "—";
      const chkTxt = fb.checked_at ? fmtDateTimeShort(fb.checked_at) : "—";
      const lcTxt = fb.launchd_loaded
        ? `已加载${fb.launchd_pid ? ` (PID ${fb.launchd_pid})` : ""}`
        : "未加载";
      const lcExit =
        fb.launchd_last_exit !== null && fb.launchd_last_exit !== undefined
          ? `LastExit ${fb.launchd_last_exit}`
          : "LastExit —";
      const wsTxt = fb.ws_connected
        ? `🟢 已连接 (${fb.ws_endpoint || "wss"})`
        : running
        ? "🟠 未连接 / 异常"
        : "未启动";
      const wsSub = fb.conn_id ? `conn_id=${fb.conn_id}${fb.ws_connected_at ? ` · ${fb.ws_connected_at}` : ""}` : "";
      const pairTxt = cfg.owner_paired
        ? `✅ 已配对 (${Number(cfg.authorized_count || 0)} 人 · ${cfg.owner_open_id_masked || ""})`
        : cfg.app_id_configured
        ? "⏳ 待配对 (/pair)"
        : "未配置 App";
      const focusTxt = cfg.focus_session_id ? `焦点会话 #${cfg.focus_session_id}` : "未绑定焦点会话";
      const awakeTxt = fb.stay_awake
        ? `☕ 已开启 (PID ${fb.caffeinate_pid || "?"})`
        : "🌙 未开启 (锁屏可能休眠)";
      const awakeAction = fb.stay_awake ? "stayawake_off" : "stayawake_on";
      const awakeBtnLbl = fb.stay_awake ? "关闭防休眠" : "开启防休眠";

      const sessItems = Array.isArray(sessInfo.items) ? sessInfo.items : [];
      const sessHtml = sessItems.length
        ? `<div class="fb-sess-list">${sessItems
            .map((s) => {
              const stCls =
                s.status === "waiting_approval"
                  ? "st-waiting_approval"
                  : s.status === "running"
                  ? "st-running"
                  : "";
              const isFocus = cfg.focus_session_id && Number(cfg.focus_session_id) === Number(s.short_id);
              const icon = s.status === "waiting_approval" ? "🔐" : s.status === "running" ? "⚡" : "💤";
              const titleTip = [s.project, s.status, s.tty, s.screen_snippet].filter(Boolean).join(" · ");
              return `<span class="fb-sess-chip ${stCls} ${isFocus ? "is-focus" : ""}" title="${escHtml(titleTip)}">${icon} #${Number(s.short_id)} ${escHtml(s.project || "agy")}</span>`;
            })
            .join("")}</div>`
        : `<span style="color:var(--text-dim)">暂无活跃 agy 会话元数据</span>`;

      const logLines = Array.isArray(fb.log_tail) ? fb.log_tail : [];
      const errLines = Array.isArray(fb.err_log_tail) ? fb.err_log_tail : [];
      const combinedLogs = logLines.length ? logLines : errLines;
      const logsHtml = combinedLogs.length ? escHtml(combinedLogs.join("\n")) : "（暂无 bridge.log 日志或尚未启动）";

      bodyEl.innerHTML = `
        <div class="rc-kv-grid">
          <div class="rc-kv-item">
            <span class="rc-kv-lbl">平台与凭据 (${escHtml(cfg.brand_label || "飞书")})</span>
            <span class="rc-kv-val">${escHtml(cfg.app_id_masked || "未配置")} · ${escHtml(fb.state_label || status)}</span>
          </div>
          <div class="rc-kv-item">
            <span class="rc-kv-lbl">WebSocket 长连接</span>
            <span class="rc-kv-val">${escHtml(wsTxt)}${wsSub ? `<span style="color:var(--text-dim);font-size:10.5px">${escHtml(wsSub)}</span>` : ""}</span>
          </div>
          <div class="rc-kv-item">
            <span class="rc-kv-lbl">进程 PID / 内存</span>
            <span class="rc-kv-val">${escHtml(pidTxt)}</span>
          </div>
          <div class="rc-kv-item">
            <span class="rc-kv-lbl">运行时长 / 最近探测</span>
            <span class="rc-kv-val">${escHtml(upTxt)} · ${escHtml(chkTxt)}</span>
          </div>
          <div class="rc-kv-item full">
            <span class="rc-kv-lbl">主人配对与防休眠保护</span>
            <span class="rc-kv-val">
              <span>${escHtml(pairTxt)} · ${escHtml(focusTxt)}</span>
              <span>· ${escHtml(awakeTxt)}</span>
              ${canControl ? `<button type="button" id="btn-fb-stayawake" class="btn-mini fb-stayawake-btn ${fb.stay_awake ? "is-on" : ""}" data-fb-action="${awakeAction}" ${busy ? "disabled" : ""}>${awakeBtnLbl}</button>` : ""}
            </span>
          </div>
          <div class="rc-kv-item full">
            <span class="rc-kv-lbl">Launchd (<code>${escHtml(fb.launchd_label || "com.local.agy-feishu-bridge")}</code>)</span>
            <span class="rc-kv-val">${escHtml(lcTxt)} · ${escHtml(lcExit)}</span>
          </div>
          <div class="rc-kv-item full">
            <span class="rc-kv-lbl">托管 AGY 会话 (${activeCnt} 活跃 / ${Number(sessInfo.total || 0)} 档${waitCnt > 0 ? ` · 🔐 ${waitCnt} 待审批` : ""})</span>
            ${sessHtml}
          </div>
          <div class="rc-kv-item full">
            <span class="rc-kv-lbl">桥接日志末尾 (<code>${escHtml(fb.log_path || "")}</code>)</span>
            <div class="rc-log-box">${logsHtml}</div>
          </div>
        </div>
        ${fb.error ? `<div class="rc-err-box">⚠️ ${escHtml(fb.error)}</div>` : ""}
      `;

      const awakeBtn = document.getElementById("btn-fb-stayawake");
      if (awakeBtn) {
        awakeBtn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          toggleFeishuBridge(awakeBtn.dataset.fbAction || "stayawake_on");
        });
      }
    }
  }

  const popToggle = document.getElementById("btn-fb-pop-toggle");
  if (popToggle) {
    popToggle.disabled = busy || !fb || !canControl;
    popToggle.dataset.fbAction = running ? "stop" : "start";
    popToggle.classList.remove("is-stop", "is-start");
    popToggle.classList.add(running ? "is-stop" : "is-start");
    if (busy) {
      popToggle.textContent =
        state.fbBusyAction === "stop"
          ? "⏳ 正在停止…"
          : state.fbBusyAction === "start"
          ? "⏳ 正在启动…"
          : state.fbBusyAction === "restart"
          ? "⏳ 正在重启…"
          : "⏳ 正在同步…";
    } else if (!canControl) {
      popToggle.textContent = "未部署 agy-feishu";
    } else if (running) {
      popToggle.textContent = "⏹ 停止守护进程 (agy-feishu stop)";
    } else {
      popToggle.textContent = "▶ 启动守护进程 (agy-feishu start)";
    }
  }

  const popRestart = document.getElementById("btn-fb-pop-restart");
  if (popRestart) {
    popRestart.hidden = !(canControl && (running || status === "degraded"));
    popRestart.disabled = busy;
  }

  const refBtn = document.getElementById("btn-fb-refresh");
  if (refBtn) {
    refBtn.disabled = busy || Boolean(state.fbRefreshing);
    refBtn.textContent = state.fbRefreshing ? "⏳ 刷新中…" : "↻ 刷新";
  }
}

export async function fetchFeishuBridge(forceRefresh = true) {
  if (state.fbRefreshing || state.fbBusy) return;
  state.fbRefreshing = true;
  renderFeishuBridge();
  try {
    const resp = await fetch(`/api/feishu-bridge?refresh=${forceRefresh ? "1" : "0"}`);
    const data = await resp.json();
    if (data && data.feishu_bridge) {
      if (state.data) state.data.feishu_bridge = data.feishu_bridge;
      renderFeishuBridge(data.feishu_bridge);
    }
  } catch (err) {
    setFeishuBridgeFeedback(`状态刷新失败: ${err.message}`, true);
  } finally {
    state.fbRefreshing = false;
    renderFeishuBridge();
  }
}

export async function toggleFeishuBridge(explicitAction = "") {
  if (state.fbBusy) return;
  const fb = state.fbLastData || (state.data && state.data.feishu_bridge) || {};
  const allowed = new Set(["start", "stop", "restart", "stayawake_on", "stayawake_off"]);
  const act = allowed.has(explicitAction) ? explicitAction : fb.running ? "stop" : "start";

  state.fbBusy = true;
  state.fbBusyAction = act;
  renderFeishuBridge();
  try {
    const resp = await fetch("/api/feishu-bridge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: act }),
    });
    const res = await resp.json().catch(() => ({}));
    if (res && res.feishu_bridge) {
      if (state.data) state.data.feishu_bridge = res.feishu_bridge;
      state.fbLastData = res.feishu_bridge;
    }
    if (!resp.ok || !res.ok) {
      setFeishuBridgeFeedback(res.message || `操作失败 (HTTP ${resp.status})`, true);
    } else {
      setFeishuBridgeFeedback(res.message || "操作完成", false);
    }
  } catch (err) {
    setFeishuBridgeFeedback(`请求失败: ${err.message}`, true);
  } finally {
    state.fbBusy = false;
    state.fbBusyAction = "";
    renderFeishuBridge();
  }
}

export function updateReviewOsNotifyButton() {
  const on = Boolean(
    (state.revData && state.revData.config && state.revData.config.approval_os_notify) ??
      (state.data && state.data.summary && state.data.summary.approval_os_notify) ??
      state.approvalOsNotify
  );
  state.approvalOsNotify = on;
  const btn = document.getElementById("btn-rev-os-notify");
  if (btn) {
    btn.classList.toggle("is-active", on);
    btn.textContent = on ? "🍎 系统弹窗: 开" : "🍎 系统弹窗: 关";
  }
}

export async function toggleApprovalOsNotify() {
  const nextOn = !Boolean(state.approvalOsNotify);
  const btns = [
    document.getElementById("btn-rev-os-notify"),
    document.getElementById("btn-appr-os-notify"),
  ].filter(Boolean);
  btns.forEach((b) => {
    b.disabled = true;
  });
  let errMsg = "";
  try {
    const resp = await fetch("/api/review/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ approval_os_notify: nextOn }),
    });
    const res = await resp.json().catch(() => ({}));
    if (resp.ok) {
      const eff = Boolean((res.config && res.config.approval_os_notify) ?? nextOn);
      state.approvalOsNotify = eff;
      if (state.data && state.data.summary) {
        state.data.summary.approval_os_notify = eff;
      }
      if (state.revData && state.revData.config) {
        state.revData.config.approval_os_notify = eff;
      }
      updateReviewOsNotifyButton();
      if (state.data) renderApprovalAlerts(state.data);
    } else {
      errMsg = res.error || res.message || `HTTP ${resp.status}`;
    }
  } catch (err) {
    errMsg = (err && err.message) || "请求异常";
  } finally {
    btns.forEach((b) => {
      b.disabled = false;
    });
    if (errMsg) {
      const hdrMeta = document.getElementById("header-meta");
      if (hdrMeta) hdrMeta.textContent = `⚠️ 系统弹窗开关保存失败: ${errMsg}`;
      const revMeta = document.getElementById("rev-meta");
      if (revMeta) revMeta.textContent = `⚠️ 系统弹窗开关保存失败: ${errMsg}`;
      btns.forEach((b) => {
        b.textContent = "⚠️ 保存失败";
      });
      setTimeout(() => {
        updateReviewOsNotifyButton();
        if (state.data) renderApprovalAlerts(state.data);
      }, 1800);
    }
  }
}

export async function requestBrowserNotifyPermission() {
  if (typeof Notification === "undefined") return;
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
    if (state.data) {
      renderApprovalAlerts(state.data);
      maybeFireNotifications(state.data);
    }
  } else {
    alert("浏览器未授予桌面通知权限，请在浏览器网站设置中允许通知。");
  }
}

export function jumpToThreadOnChannel(pa) {
  if (!pa) return;
  const prov = String(pa.provider || "subscription");
  const targetTid = String(pa.root_id || pa.conv_id || "");
  const targetPage = prov === "vertex" ? "vertex" : prov === "aistudio" ? "aistudio" : "token";
  if (targetTid) {
    if (targetPage === "vertex") {
      state.vtxFilter = "all";
      state.vtxSearch = "";
      const inp = document.getElementById("vtx-search-input");
      if (inp) inp.value = "";
      state.vtxExpandedIds.add(targetTid);
    } else if (targetPage === "aistudio") {
      state.aisFilter = "all";
      state.aisSearch = "";
      const inp = document.getElementById("ais-search-input");
      if (inp) inp.value = "";
      state.aisExpandedIds.add(targetTid);
    } else {
      state.filter = "all";
      state.search = "";
      const inp = document.getElementById("search-input");
      if (inp) inp.value = "";
      state.expandedIds.add(targetTid);
    }
  }
  actions.switchPage(targetPage, true);
  actions.renderAll();
  if (targetTid) {
    requestAnimationFrame(() => {
      const tbodyId =
        targetPage === "vertex"
          ? "vtx-threads-tbody"
          : targetPage === "aistudio"
          ? "ais-threads-tbody"
          : "threads-tbody";
      const row = document.querySelector(`#${tbodyId} tr.thread-row[data-tid="${CSS.escape(targetTid)}"]`);
      if (row) {
        row.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    });
  }
}

export function bindApprovalActionHandlers(container) {
  if (!container) return;
  container.querySelectorAll(".appr-jump-thread-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const key = btn.dataset.apprKey || "";
      const p = ((state.data && state.data.pending_approvals) || []).find((x) => x.key === key);
      if (p) jumpToThreadOnChannel(p);
    });
  });
  container.querySelectorAll(".appr-jump-rev-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      actions.jumpToReviewSession(btn.dataset.revId || "");
    });
  });
  bindCopyButtons(container, ".appr-copy-act");
  container.querySelectorAll(".appr-dismiss-act").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const key = btn.dataset.apprKey || "";
      if (key) state.dismissedApprovalKeys.add(key);
      if (state.data) renderApprovalAlerts(state.data);
    });
  });
  container.querySelector("#btn-appr-req-notify")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    requestBrowserNotifyPermission();
  });
  container.querySelector("#btn-appr-os-notify")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    toggleApprovalOsNotify();
  });
}

export function renderApprovalAlerts(d) {
  const approvals = Array.isArray(d && d.pending_approvals) ? d.pending_approvals : [];
  const nowSec = Number((d && d.generated_at) || Math.floor(Date.now() / 1000));
  if (d && d.summary && "approval_os_notify" in d.summary) {
    state.approvalOsNotify = Boolean(d.summary.approval_os_notify);
  }
  updateReviewOsNotifyButton();

  document.title =
    approvals.length > 0 ? `(⏳ ${approvals.length} 待审批) Agent 资源看板` : "Agent 资源看板";

  const activeKeySet = new Set(approvals.map((p) => p.key));
  for (const oldKey of Array.from(state.dismissedApprovalKeys)) {
    if (!activeKeySet.has(oldKey)) {
      state.dismissedApprovalKeys.delete(oldKey);
    }
  }

  const bannerEl = document.getElementById("global-approval-banner");
  if (bannerEl) {
    if (approvals.length === 0) {
      bannerEl.hidden = true;
      bannerEl.innerHTML = "";
    } else {
      bannerEl.hidden = false;
      const canNotify = typeof Notification !== "undefined";
      const notifyBtnHtml =
        canNotify && !state.notifyEnabled
          ? `<button type="button" id="btn-appr-req-notify" class="btn-mini" title="开启浏览器桌面通知，后台看网页时也会弹窗提示">🔔 开启桌面通知</button>`
          : canNotify
          ? `<span class="muted-note">🔔 浏览器弹窗已开启</span>`
          : "";
      const osBtnHtml = `<button type="button" id="btn-appr-os-notify" class="btn-mini ${state.approvalOsNotify ? "is-active" : ""}" title="切换 macOS 系统通知中心弹窗（via osascript）">${state.approvalOsNotify ? "🍎 Mac 系统通知: 开" : "🍎 Mac 系统通知: 关"}</button>`;

      bannerEl.innerHTML = `
        <div class="approval-banner-head">
          <div class="approval-banner-title">
            <span class="badge badge-approval">⏳ 待审批告警</span>
            <span>${approvals.length} 个 AGY 终端正在等待工具权限审批（Surfacing tool confirmation）</span>
          </div>
          <div class="approval-banner-actions">
            ${notifyBtnHtml}
            ${osBtnHtml}
          </div>
        </div>
        <div class="approval-banner-list">
          ${approvals
            .map((p) => {
              const waitSec = p.surfaced_at ? Math.max(Number(p.wait_sec || 0), nowSec - Number(p.surfaced_at)) : Number(p.wait_sec || 0);
              const sid = p.conv_id || p.root_id || "";
              return `
                <div class="approval-item-chip">
                  <div class="approval-item-info">
                    ${provBadgeHtml(p.provider)}
                    <strong>${escHtml(p.title || p.short_id || sid.slice(0, 8))}</strong>
                    ${p.agent_name ? `<span class="badge badge-agent">🤖 ${escHtml(p.agent_name)}</span>` : ""}
                    ${p.workspace_short ? `<span class="ws-badge" title="${escHtml(p.cwd || "")}">${escHtml(p.workspace_short)}</span>` : ""}
                    <span class="badge badge-approval">🔐 ${escHtml(p.tool_name || "Tool")} · Step ${Number(p.step_idx || 0)}</span>
                    <span class="muted-note">已等待 ${escHtml(fmtDur(waitSec))}${p.surfaced_at ? ` · ${escHtml(fmtDateTimeShort(p.surfaced_at))}` : ""}</span>
                  </div>
                  <div class="approval-item-actions">
                    <button type="button" class="btn-mini appr-jump-thread-act" data-appr-key="${escHtml(p.key)}">🔍 定位终端</button>
                    <button type="button" class="btn-mini appr-jump-rev-act" data-rev-id="${escHtml(sid)}">📝 对话回顾</button>
                    <button type="button" class="btn-mini appr-copy-act" data-copy="agy -r ${escHtml(sid)}">📋 agy -r ${escHtml((sid || "").slice(0, 8))}</button>
                  </div>
                </div>
              `;
            })
            .join("")}
        </div>
      `;
      bindApprovalActionHandlers(bannerEl);
    }
  }

  const stackEl = document.getElementById("approval-toast-stack");
  if (stackEl) {
    const toasts = approvals.filter((p) => !state.dismissedApprovalKeys.has(p.key)).slice(0, 4);
    if (toasts.length === 0) {
      stackEl.hidden = true;
      stackEl.innerHTML = "";
    } else {
      stackEl.hidden = false;
      stackEl.innerHTML = toasts
        .map((p) => {
          const waitSec = p.surfaced_at ? Math.max(Number(p.wait_sec || 0), nowSec - Number(p.surfaced_at)) : Number(p.wait_sec || 0);
          const sid = p.conv_id || p.root_id || "";
          return `
            <div class="approval-toast" role="alert">
              <div class="approval-toast-head">
                <span class="approval-toast-title">⏳ 等待审批 · ${escHtml(p.tool_name || "Tool")}</span>
                <button type="button" class="btn-mini appr-dismiss-act" data-appr-key="${escHtml(p.key)}" title="关闭此浮窗提醒（顶部待审批横幅保留至审批完成）">✕</button>
              </div>
              <div class="approval-toast-meta">
                ${provBadgeHtml(p.provider)}
                <strong style="color:var(--text)">${escHtml(p.title || p.short_id)}</strong>
                ${p.workspace_short ? `<span>(${escHtml(p.workspace_short)})</span>` : ""}
                <span>Step ${Number(p.step_idx || 0)} · 已等待 ${escHtml(fmtDur(waitSec))}</span>
              </div>
              <div class="approval-toast-actions">
                <button type="button" class="btn-mini appr-jump-thread-act" data-appr-key="${escHtml(p.key)}">🔍 定位</button>
                <button type="button" class="btn-mini appr-jump-rev-act" data-rev-id="${escHtml(sid)}">📝 查看对话</button>
                <button type="button" class="btn-mini appr-copy-act" data-copy="agy -r ${escHtml(sid)}">📋 agy -r</button>
              </div>
            </div>
          `;
        })
        .join("");
      bindApprovalActionHandlers(stackEl);
    }
  }
}

export function maybeFireNotifications(d) {
  if (!state.notifyEnabled || typeof Notification === "undefined" || Notification.permission !== "granted") {
    return;
  }

  for (const p of d.pending_approvals || []) {
    const k = String(p.key || `${p.conv_id}:${p.step_idx}`);
    if (state.notifiedApprovalKeys.has(k)) continue;
    state.notifiedApprovalKeys.add(k);
    if (state.notifiedApprovalKeys.size > 300) {
      const firstK = state.notifiedApprovalKeys.values().next().value;
      if (firstK) state.notifiedApprovalKeys.delete(firstK);
    }
    try {
      const bodyParts = [
        `会话: ${p.title || p.short_id || ""}`,
        p.workspace_short ? `目录: ${p.workspace_short}` : "",
        `工具: ${p.tool_name || "Tool"} (Step ${Number(p.step_idx || 0)})`,
        "请切换至终端审批确认",
      ].filter(Boolean);
      const n = new Notification(`⏳ 工具审批等待: ${p.tool_name || "Tool"}`, {
        body: bodyParts.join(" · "),
        tag: `approval:${k}`,
        requireInteraction: true,
      });
      n.onclick = () => {
        window.focus();
        actions.jumpToReviewSession(p.conv_id || p.root_id || "");
        n.close();
      };
    } catch (_) {
      // ignore OS notification errors
    }
  }

  const candidates = [
    ...(d.diagnostics || []).map((item) => ({
      ...item,
      _page: String(item.kind || "").startsWith("colab_") ? "colab" : "token",
    })),
    ...((d.vertex && d.vertex.diagnostics) || []).map((item) => ({
      ...item,
      _page: "vertex",
    })),
    ...((d.aistudio && d.aistudio.diagnostics) || []).map((item) => ({
      ...item,
      _page: "aistudio",
    })),
    ...((d.codex && d.codex.diagnostics) || []).map((item) => ({
      ...item,
      _page: "codex",
    })),
  ].filter(
    (item) =>
      item &&
      item.kind !== "pending_tool_confirmation" &&
      (item.severity === "high" ||
        item.kind === "colab_zero_gpu" ||
        item.kind === "colab_low_ccu" ||
        item.kind === "colab_warm_hold" ||
        item.kind === "colab_process_lost" ||
        item.kind === "colab_alloc_failed" ||
        item.kind === "colab_sync_warning" ||
        item.kind === "remote_control_disconnected" ||
        item.kind === "feishu_bridge_degraded")
  );
  const nowMs = Date.now();
  const cooldownMs = 10 * 60 * 1000;
  for (const item of candidates) {
    const sig = `${item._page || "global"}:${item.kind || "alert"}:${item.title || ""}`;
    const last = state.lastNotifiedAt[sig] || 0;
    if (nowMs - last < cooldownMs) continue;
    state.lastNotifiedAt[sig] = nowMs;
    try {
      const prefix = item.severity === "high" ? "🚨 " : "⚠️ ";
      const n = new Notification(prefix + (item.title || "AGY 看板告警"), {
        body: String(item.detail || "").slice(0, 180),
        tag: sig,
      });
      n.onclick = () => {
        window.focus();
        if (item._page) {
          actions.switchPage(item._page, true);
        }
        n.close();
      };
    } catch (_) {
      // ignore OS notification errors
    }
  }
}

export function closeMobilePairModal() {
  const modal = document.getElementById("mobile-pair-modal");
  if (modal && !modal.hidden) {
    modal.hidden = true;
  }
  const opener = state.pairModalOpener;
  state.pairModalOpener = null;
  if (opener && typeof opener.focus === "function" && document.contains(opener)) {
    opener.focus();
  }
}

export async function loadMobilePairingModal(rotateFirst = false) {
  const bodyEl = document.getElementById("pair-modal-body");
  if (!bodyEl) return;
  bodyEl.innerHTML = `<div class="empty-hist-box">⏳ ${rotateFirst ? "正在轮换 Bearer Token 并重绘二维码…" : "正在读取 Tailscale 网络与配对信息…"}</div>`;
  try {
    const resp = await fetch(
      rotateFirst ? "/api/mobile/pairing/rotate" : "/api/mobile/pairing",
      rotateFirst
        ? { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }
        : {}
    );
    const data = await resp.json();
    if (!resp.ok || !data || !data.ok) {
      bodyEl.innerHTML = `<div class="empty-hist-box">获取配对信息失败: ${escHtml((data && data.error) || resp.status)}</div>`;
      return;
    }
    const ts = data.tailscale || {};
    const tsOk = Boolean(ts.running);
    const tsStatus = tsOk
      ? `🟢 Tailscale 运行中 (${ts.ipv4 || data.host})`
      : `🟡 Tailscale: ${ts.backend_state || "未启动"}（当前回退推荐 ${data.host}）`;
    const svgUrl = `/api/mobile/pairing?format=svg&t=${Date.now()}`;
    bodyEl.innerHTML = `
      <div class="pair-qr-box">
        <img src="${svgUrl}" alt="AGY Mobile Pairing QR" />
      </div>
      <div class="pair-meta-col">
        <div class="pair-kv-row">
          <div class="pair-kv-top"><span>网络可达状态</span><span>${data.reachable_from_phone ? "监听 0.0.0.0 可直连" : "⚠️ 仅 127.0.0.1（需重启为 0.0.0.0）"}</span></div>
          <div class="pair-kv-val">${escHtml(tsStatus)}</div>
        </div>
        <div class="pair-kv-row">
          <div class="pair-kv-top"><span>HTTP / WebSocket 入口</span><button type="button" class="btn-mini pair-copy-btn" data-copy="${escHtml(data.ws_url || "")}">📋 复制 WS</button></div>
          <div class="pair-kv-val">${escHtml(data.http_base_url || "")} · ${escHtml(data.ws_url || "")}</div>
        </div>
        <div class="pair-kv-row">
          <div class="pair-kv-top"><span>配对 URI (<code>agyremote://</code>)</span><button type="button" class="btn-mini pair-copy-btn" data-copy="${escHtml(data.pair_uri || "")}">📋 复制 URI</button></div>
          <div class="pair-kv-val">${escHtml(data.pair_uri || "")}</div>
        </div>
        <div class="pair-kv-row">
          <div class="pair-kv-top"><span>Bearer Token</span><button type="button" class="btn-mini pair-copy-btn" data-copy="${escHtml(data.token || "")}">📋 复制 Token</button></div>
          <div class="pair-kv-val">${escHtml(data.token_masked || "")}</div>
        </div>
        <div class="muted-note">💡 代理软件请配置直连分流: <code>IP-CIDR,100.64.0.0/10,DIRECT</code></div>
      </div>
    `;
    bindCopyButtons(bodyEl, ".pair-copy-btn", "失败");
  } catch (err) {
    bodyEl.innerHTML = `<div class="empty-hist-box">加载配对信息异常: ${escHtml(err.message || err)}</div>`;
  }
}
