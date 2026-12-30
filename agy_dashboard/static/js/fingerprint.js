import { state } from "./state.js";
import { copyTextSafe, escHtml, fmtClockSec } from "./utils.js";

const overview = { ctrl: null, seq: 0, snapshot: null, error: "", fetchedAt: 0 };
const detail = { ctrl: null, seq: 0, report: null, error: "" };

// Native Zero-Key In-Conversation Challenge State
let activeChallenge = null;
let chatBusy = false;
let chatMsg = "";
let chatIsErr = false;
let chatPollTimer = null;
let chatPollAttempts = 0;

// Optional Advanced Endpoint Probe State
let probeCtrl = null;
let probeRunning = false;
let probeMsg = "";
let probeIsErr = false;

let selectedRunId = "";
let root = null;
let presetsById = new Map();
let chatTargetsById = new Map();
let userPickedTarget = false;

const el = (suffix) => document.getElementById(`fp-${suffix}`);
const isActive = () => state.page === "fingerprint" && !document.hidden;

function cancelSlot(slot) {
  slot.seq += 1;
  slot.ctrl?.abort();
  slot.ctrl = null;
}

function stopChatPolling() {
  if (chatPollTimer) {
    clearInterval(chatPollTimer);
    chatPollTimer = null;
  }
}

function verdictBadgeHtml(verdict, label) {
  const cls = `fp-badge fp-verdict-${escHtml(verdict || "inconclusive")}`;
  return `<span class="${cls}">${escHtml(label || verdict || "未知")}</span>`;
}

function updateChatStartButtonLabel() {
  const sel = el("chat-target");
  const btn = el("chat-start");
  if (!btn) return;
  const val = String((sel && sel.value) || "");
  const isCli = val.startsWith("cli:");
  if (chatBusy) {
    btn.disabled = true;
    btn.textContent = isCli
      ? "⏳ 正在后台拉起官方 CLI 验真（约 5~25 秒）…"
      : "⏳ 正在生成/投递验真口令…";
    return;
  }
  btn.disabled = false;
  if (isCli) {
    btn.textContent = "🚀 一键后台调用官方 CLI 自动验真";
  } else if (val) {
    btn.textContent = "💬 一键发往该在线终端会话并验真";
  } else {
    btn.textContent = "🎲 生成免 Key 对话验真口令";
  }
}

function applyPresetToForm(presetId, overrideModel = "") {
  const drawer = document.getElementById("fp-advanced-api-drawer");
  if (drawer) drawer.open = true;
  const presetSel = el("preset-select");
  const protoSel = el("protocol");
  const urlInput = el("base-url");
  const modInput = el("model");
  const hintEl = el("key-hint");
  if (presetSel && presetSel.value !== presetId) {
    presetSel.value = presetId;
  }
  const p = presetsById.get(presetId);
  if (p) {
    if (protoSel) protoSel.value = p.protocol || "openai";
    if (urlInput) urlInput.value = p.base_url || "";
    if (modInput) modInput.value = overrideModel || p.default_model || "";
    if (hintEl) {
      hintEl.textContent = p.key_ready
        ? `密钥状态：${p.key_hint}（留空即可直接使用预设环境变量）`
        : `密钥状态：${p.key_hint}`;
    }
  } else if (hintEl) {
    hintEl.textContent = "密钥仅用于单次内存态请求，绝不写入数据库或日志。";
  }
  if (overrideModel && modInput) {
    modInput.value = overrideModel;
  }
}

function renderChatTargets(targets, cliRunners = []) {
  const sel = el("chat-target");
  if (!sel) return;
  const prev = sel.value;
  const runners = Array.isArray(cliRunners) ? cliRunners : [];
  const liveSessions = Array.isArray(targets) ? targets : [];

  chatTargetsById = new Map([
    ...runners.map((r) => [r.id, r]),
    ...liveSessions.map((t) => [t.id, t]),
  ]);

  const groups = [];
  if (runners.length) {
    const cliOpts = runners
      .map(
        (r) =>
          `<option value="${escHtml(r.id)}">${escHtml(r.label)}${r.model ? ` [默认: ${escHtml(r.model)}]` : ""}</option>`
      )
      .join("");
    groups.push(`<optgroup label="后台主动直调官方 CLI（无痕单次沙盒 · 免开终端 · 推荐）">${cliOpts}</optgroup>`);
  }
  if (liveSessions.length) {
    const liveOpts = liveSessions
      .map(
        (t) =>
          `<option value="${escHtml(t.id)}">${escHtml(t.label)}${t.model ? ` [${escHtml(t.model)}]` : ""}</option>`
      )
      .join("");
    groups.push(`<optgroup label="投递到当前已打开的终端会话">${liveOpts}</optgroup>`);
  }
  groups.push(
    `<optgroup label="手动复制粘贴（兼容任意桌面端窗口）"><option value="">📋 生成验真口令 · 手动粘贴到任意 AGY / Codex / DeepSeek 对话框</option></optgroup>`
  );

  sel.innerHTML = groups.join("");
  if (prev && chatTargetsById.has(prev)) {
    sel.value = prev;
  } else if (!userPickedTarget && runners.length) {
    sel.value = runners[0].id;
  } else {
    sel.value = "";
  }
  updateChatStartButtonLabel();
}

function renderChatChallengeBox() {
  const box = el("chat-active-box");
  const head = el("chat-box-head");
  const nonceLbl = el("chat-nonce-label");
  const ta = el("chat-prompt-text");
  const msgEl = el("chat-msg");
  updateChatStartButtonLabel();
  if (!box) return;
  if (!activeChallenge) {
    box.hidden = !chatMsg;
    if (head) head.hidden = true;
    if (ta) {
      ta.hidden = true;
      ta.value = "";
    }
    if (msgEl) {
      msgEl.textContent = chatMsg;
      msgEl.className = chatIsErr ? "fp-sub warn-text" : "fp-sub";
    }
    return;
  }
  box.hidden = false;
  if (head) head.hidden = false;
  if (nonceLbl) {
    nonceLbl.textContent = `当前免 Key 验真口令 [${activeChallenge.nonce}]`;
  }
  if (ta) {
    ta.hidden = false;
    ta.value = activeChallenge.prompt || "";
  }
  if (msgEl) {
    msgEl.textContent = chatMsg || activeChallenge.delivery_note || "";
    msgEl.className = chatIsErr ? "fp-sub warn-text" : "fp-sub";
  }
}

function renderPassive(passive) {
  const chBox = el("channel-cards");
  const findBox = el("findings-list");
  const sumSpan = el("passive-summary");
  if (!chBox || !findBox) return;

  if (!passive) {
    chBox.innerHTML = "";
    findBox.innerHTML = `<div class="fp-finding-item fp-sev-info"><div class="fp-finding-body"><small>正在读取本地会话遥测…</small></div></div>`;
    return;
  }

  if (sumSpan) {
    sumSpan.textContent = `已扫描 ${passive.audited_sessions || 0} 个本地会话 · 异常信号 ${passive.anomaly_count || 0} 项 · 提示 ${passive.notice_count || 0} 项`;
  }

  chBox.innerHTML = (passive.channels || [])
    .map((c) => {
      const badge =
        c.anomaly_count > 0
          ? `<span class="fp-badge fp-verdict-suspect_downgrade">${c.anomaly_count} 异常</span>`
          : c.is_custom_relay
          ? `<span class="fp-badge fp-verdict-inconclusive">自定义中转</span>`
          : `<span class="fp-badge fp-verdict-verified">正常</span>`;
      return `<div class="fp-ch-card">
        <div class="fp-ch-head"><span>${escHtml(c.label)}</span>${badge}</div>
        <div class="fp-ch-meta">提供方: ${escHtml(c.provider)} · 已审计 ${Number(c.sessions_audited || 0)} 会话</div>
      </div>`;
    })
    .join("");

  const findings = passive.findings || [];
  if (!findings.length) {
    findBox.innerHTML = `<div class="fp-finding-item fp-sev-ok">
      <div class="fp-finding-body">
        <strong>✅ 本地五渠道会话遥测未发现降智或假缓存异常</strong>
        <small>所有已审计推理会话均包含正常思考链/缓存统计。可在下方使用「免 Key 原生对话内验真」随时抽检任一活跃对话。</small>
      </div>
    </div>`;
    return;
  }

  findBox.innerHTML = findings
    .map((f) => {
      const sevCls = f.severity === "info" ? "fp-sev-info" : "";
      const btn = f.suggested_preset
        ? `<button type="button" class="btn-mini" data-prefill-preset="${escHtml(f.suggested_preset)}" data-prefill-model="${escHtml(f.model || "")}">在高级 API 探针中查看</button>`
        : "";
      return `<div class="fp-finding-item ${sevCls}">
        <div class="fp-finding-body">
          <strong>${escHtml(f.title)}</strong>
          <small>${escHtml(f.evidence)}${f.session_id ? ` · 会话 #${escHtml(f.session_id)}` : ""}</small>
        </div>
        ${btn}
      </div>`;
    })
    .join("");
}

function renderPresets(presets) {
  const sel = el("preset-select");
  if (!sel) return;
  const prev = sel.value;
  presetsById = new Map((presets || []).map((p) => [p.id, p]));
  const opts = [
    `<option value="">手动输入自定义端点…</option>`,
    ...(presets || []).map(
      (p) =>
        `<option value="${escHtml(p.id)}">${escHtml(p.label)} — ${escHtml(p.base_url)}${p.key_ready ? " [环境变量就绪]" : ""}</option>`
    ),
  ];
  sel.innerHTML = opts.join("");
  if (prev && presetsById.has(prev)) {
    sel.value = prev;
  }
}

function renderReportPanel() {
  const panel = el("report-panel");
  const body = el("report-body");
  if (!panel || !body) return;
  if (detail.error) {
    panel.hidden = false;
    body.innerHTML = `<p class="warn-text">${escHtml(detail.error)}</p>`;
    return;
  }
  const rep = detail.report;
  if (!rep) {
    panel.hidden = true;
    body.innerHTML = "";
    return;
  }
  panel.hidden = false;
  const dims = rep.dimensions || {};
  const proto = dims.protocol || {};
  const tok = dims.tokenizer || {};
  const iq = dims.iq || {};
  const cache = dims.cache || {};
  const cost = rep.probe_cost_tokens || {};
  const protoStr = String(rep.protocol || "");
  const isCliMode = rep.mode === "cli" || tok.mode === "cli" || protoStr.startsWith("cli:");
  const isChatMode = isCliMode || rep.mode === "chat" || tok.mode === "chat" || protoStr.startsWith("chat:");

  const iqTasksHtml = (iq.tasks || [])
    .map(
      (t) =>
        `<div>${t.passed ? "✅" : "❌"} <b>${escHtml(t.label)}</b>：${escHtml(t.detail)}</div>`
    )
    .join("");

  const dim2CardHtml = isChatMode
    ? `<div class="fp-dim-card">
        <h4>② 防调工具作弊核验 (本地转录铁证)</h4>
        <div class="fp-kv">
          <div>取证模式：<b>${isCliMode ? "免 Key 后台直调官方 CLI (无痕沙盒)" : "免 Key 官方客户端原生对话"}</b></div>
          <div>落盘家族：<b>${escHtml(tok.top_family_label || rep.observed_family_label || "自动识别")}</b></div>
          <div>工具调用数：<b>${Number(tok.tool_calls_count || 0)} 次</b> ${
            Number(tok.tool_calls_count || 0) === 0
              ? "✅ 100% 纯模型裸算"
              : `⚠️ 检出工具代算 (${escHtml((tok.tool_names || []).join(", "))})`
          }</div>
        </div>
      </div>`
    : `<div class="fp-dim-card">
        <h4>② 差分分词器与隐藏提示词</h4>
        <div class="fp-kv">
          <div>声明家族：<b>${escHtml(rep.claimed_family_label || "未归类")}</b></div>
          <div>实测分词器：<b>${escHtml(rep.observed_family_label || "未知")}</b></div>
          <div>36位数字差分：<b>${Number(tok.digit_per_unit || 0).toFixed(2)} tok/串</b></div>
          <div>生僻古文差分：<b>${Number(tok.polyglot_per_unit || 0).toFixed(2)} tok/串</b></div>
          <div>零系统词帧开销：<b>+${Number(tok.framing_overhead_tokens || 0).toFixed(1)} tok</b> ${tok.hidden_prompt_suspected ? "⚠️ 疑似隐藏系统词封装" : "(正常范围)"}</div>
        </div>
      </div>`;

  body.innerHTML = `
    <div class="fp-verdict-banner">
      <div>
        ${verdictBadgeHtml(rep.verdict, rep.verdict_label)}
        <strong style="margin-left:.5rem">${escHtml(rep.claimed_model)}</strong>
        <span style="color:var(--text-muted);font-size:.82rem;margin-left:.45rem">
          (${escHtml(rep.protocol)} · ${escHtml(rep.endpoint_masked)})
        </span>
      </div>
      <div style="font-size:.8rem;color:var(--text-muted)">
        置信度: <b>${escHtml(rep.confidence)}</b> · 本轮上下文/消耗: <b>${Number(cost.total_tokens || 0).toLocaleString()}</b> tokens · ${escHtml(fmtClockSec(rep.created_at, true))}
      </div>
    </div>
    <ul class="fp-reasons-list">
      ${(rep.reasons || []).map((r) => `<li>${escHtml(r)}</li>`).join("")}
    </ul>
    <div class="fp-dim-grid">
      <div class="fp-dim-card">
        <h4>① ${isChatMode ? "客户端落盘模型与思考链" : "协议栈与流式动力学"}</h4>
        <div class="fp-kv">
          <div>来源特征：<b>${escHtml(proto.gateway_label || "未知")}</b></div>
          <div>落盘 Model：<b>${escHtml(proto.returned_model || "未返回")}</b></div>
          <div>会话 / ID：<b>${escHtml(proto.response_id_prefix || "—")}</b></div>
          <div>${isChatMode ? "单轮总耗时" : "首字延迟 (TTFT)"}：<b>${Number(proto.ttft_ms || 0).toFixed(0)} ms</b></div>
          <div>有效吞吐 (TPS)：<b>${Number(proto.decode_tps || 0).toFixed(1)} tok/s</b></div>
          <div>推理信号：<b>${proto.has_reasoning_signal ? "✅ 已检出真实思考链" : proto.expects_reasoning ? "⚠️ 未检出思考信号" : "非推理模型"}</b></div>
        </div>
      </div>
      ${dim2CardHtml}
      <div class="fp-dim-card">
        <h4>③ 动态随机种子推理题 (本地判分)</h4>
        <div class="fp-kv">
          <div>综合得分：<b>${Number(iq.score || 0)} / 100</b> (${Number(iq.passed_count || 0)}/${Number(iq.total_count || 3)} 项满分)</div>
          ${iqTasksHtml}
        </div>
      </div>
      <div class="fp-dim-card">
        <h4>④ Prompt Cache 缓存核验</h4>
        <div class="fp-kv">
          <div>状态：<b>${!cache.enabled ? "已跳过" : cache.status === "hit" ? "✅ 真实命中缓存" : "⚪ 未观测到缓存命中"}</b></div>
          <div>${escHtml(cache.detail || "未启用缓存检查。")}</div>
        </div>
      </div>
    </div>
  `;
}

function renderHistory(history, baselines) {
  const listEl = el("history-list");
  const baseEl = el("baselines-box");
  if (listEl) {
    if (!history || !history.length) {
      listEl.innerHTML = `<p class="fp-sub">尚无本地验真记录。使用上方「免 Key 原生对话内验真」即可零风险生成首份取证报告。</p>`;
    } else {
      listEl.innerHTML = history
        .map(
          (h) => `
        <button type="button" class="fp-hist-row" data-run-id="${escHtml(h.id)}" aria-current="${h.id === selectedRunId}">
          <span><strong>${escHtml(h.claimed_model)}</strong><br><small style="color:var(--text-muted)">${escHtml(h.protocol)} · ${escHtml(fmtClockSec(h.created_at, true))}</small></span>
          <span style="color:var(--text-muted)">${escHtml(h.endpoint_masked)}<br><small>实测: ${escHtml(h.returned_model || h.observed_family || "—")}</small></span>
          <span>IQ <b>${Number(h.iq_score || 0)}</b>/100 · <b>${Number(h.decode_tps || 0).toFixed(1)}</b> tok/s</span>
          <span>${verdictBadgeHtml(h.verdict, h.verdict_label)}</span>
        </button>`
        )
        .join("");
    }
  }
  if (baseEl && baselines && baselines.families) {
    baseEl.innerHTML = (baselines.families || [])
      .map(
        (f) =>
          `<div><b>${escHtml(f.label)}</b> — 36位数字: <code>[${(f.digit_range || []).join(", ")}]</code> tok · 生僻古文串: <code>[${(f.polyglot_range || []).join(", ")}]</code> tok</div>`
      )
      .join("");
  }
}

function renderAllFp() {
  if (!root) return;
  const statusEl = el("status");
  const msgEl = el("probe-msg");
  const runBtn = el("run-probe");
  if (runBtn) {
    runBtn.disabled = probeRunning;
    runBtn.textContent = probeRunning ? "⏳ 正在执行直连探针…" : "🚀 发起 API 端点直连探针";
  }
  if (msgEl) {
    msgEl.hidden = !probeMsg;
    msgEl.textContent = probeMsg;
    msgEl.className = probeIsErr ? "fp-sub warn-text" : "fp-sub";
  }

  renderChatChallengeBox();

  const snap = overview.snapshot;
  if (!snap) {
    if (statusEl) {
      statusEl.textContent = overview.error ? `读取失败：${overview.error}` : "正在读取本地会话指纹与在线对话列表…";
    }
    return;
  }
  if (statusEl) {
    const tStr = fmtClockSec(snap.observed_at, true);
    statusEl.textContent = overview.error
      ? `过期快照 (${tStr}) · 刷新失败：${overview.error}`
      : `被动零 Token 会话审计 + 免 Key 官方 CLI 行为一致性验真 · 最后观察 ${tStr}`;
  }
  const data = snap.data || {};
  renderPassive(data.passive);
  renderChatTargets(data.chat_targets || [], data.cli_runners || []);
  renderPresets(data.presets || []);
  renderReportPanel();
  renderHistory(data.history || [], data.baselines || {});
}

async function loadOverview() {
  if (overview.ctrl) return;
  const seq = ++overview.seq;
  const ctrl = new AbortController();
  overview.ctrl = ctrl;
  try {
    const resp = await fetch("/api/fingerprint/overview", { signal: ctrl.signal });
    const body = await resp.json().catch(() => ({}));
    if (seq !== overview.seq) return;
    if (!resp.ok) throw new Error(body.message || `HTTP ${resp.status}`);
    overview.snapshot = body;
    overview.error = "";
    overview.fetchedAt = Date.now();
  } catch (err) {
    if (ctrl.signal.aborted || seq !== overview.seq) return;
    overview.error = err.message || "网络异常";
  } finally {
    if (overview.ctrl === ctrl) overview.ctrl = null;
    if (seq === overview.seq) renderAllFp();
  }
}

async function loadRunDetail(runId) {
  cancelSlot(detail);
  selectedRunId = runId;
  if (!runId) {
    detail.report = null;
    detail.error = "";
    renderAllFp();
    return;
  }
  const seq = detail.seq;
  const ctrl = new AbortController();
  detail.ctrl = ctrl;
  try {
    const resp = await fetch(`/api/fingerprint/runs/${encodeURIComponent(runId)}`, { signal: ctrl.signal });
    const body = await resp.json().catch(() => ({}));
    if (seq !== detail.seq) return;
    if (!resp.ok) throw new Error(body.message || `HTTP ${resp.status}`);
    detail.report = body.report || null;
    detail.error = "";
  } catch (err) {
    if (ctrl.signal.aborted || seq !== detail.seq) return;
    detail.error = err.message || "读取报告失败";
  } finally {
    if (detail.ctrl === ctrl) detail.ctrl = null;
    if (seq === detail.seq) {
      renderAllFp();
      el("report-panel")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }
}

async function checkChatVerificationOnce(manualClick = false) {
  if (!activeChallenge?.id) return;
  if (manualClick) {
    chatIsErr = false;
    chatMsg = "正在扫描本地 AGY / Codex / DeepSeek 会话落盘日志…";
    renderChatChallengeBox();
  }
  try {
    const resp = await fetch("/api/fingerprint/chat/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ challenge_id: activeChallenge.id }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.message || `HTTP ${resp.status}`);
    if (body.status === "completed" && body.report) {
      stopChatPolling();
      detail.report = body.report;
      detail.error = "";
      selectedRunId = body.report.id;
      chatIsErr = false;
      chatMsg = `✅ 已捕获本地会话回复并完成判分：${body.report.verdict_label}`;
      cancelSlot(overview);
      await loadOverview();
      el("report-panel")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      return;
    }
    if (manualClick) {
      chatIsErr = false;
      chatMsg = body.message || "暂未在本地日志中检测到已完成的回复轮次，请确认已在对话框发送并等待输出完毕。";
      renderChatChallengeBox();
    }
  } catch (err) {
    stopChatPolling();
    chatIsErr = true;
    chatMsg = `扫描失败：${err.message || "未知异常"}`;
    renderChatChallengeBox();
  }
}

function startChatAutoPolling() {
  stopChatPolling();
  chatPollAttempts = 0;
  chatPollTimer = setInterval(() => {
    if (!isActive() || !activeChallenge?.id) return;
    chatPollAttempts += 1;
    if (chatPollAttempts > 30) {
      stopChatPolling();
      chatMsg = "自动监听已满 75 秒；模型回复完成后随时点击「🔍 立即扫描本地落盘结果」即可出分。";
      renderChatChallengeBox();
      return;
    }
    checkChatVerificationOnce(false);
  }, 2500);
}

async function startChatChallenge() {
  if (chatBusy) return;
  const targetSession = el("chat-target")?.value || "";
  const expectedModel = (el("chat-expected-model")?.value || "").trim();

  if (targetSession.startsWith("cli:")) {
    const cliName = targetSession.slice(4);
    activeChallenge = null;
    stopChatPolling();
    chatBusy = true;
    chatIsErr = false;
    chatMsg = `⏳ 正在后台独立临时沙盒拉起官方 \`${cliName}\` CLI 执行无痕单次推理验真（不干扰现有终端，约需 5~25 秒）…`;
    renderChatChallengeBox();
    try {
      const resp = await fetch("/api/fingerprint/cli/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          cli: cliName,
          model: expectedModel,
        }),
      });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(body.message || `HTTP ${resp.status}`);
      detail.report = body.report;
      detail.error = "";
      selectedRunId = body.report?.id || "";
      chatIsErr = false;
      chatMsg = `✅ 后台官方 \`${cliName}\` CLI 直调验真完成：${body.report?.verdict_label || "已生成报告"}`;
      cancelSlot(overview);
      await loadOverview();
      el("report-panel")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      chatIsErr = true;
      chatMsg = `官方 CLI 直调未完成：${err.message || "请求失败"}`;
    } finally {
      chatBusy = false;
      renderChatChallengeBox();
    }
    return;
  }

  const deliver = Boolean(targetSession);

  chatBusy = true;
  chatIsErr = false;
  chatMsg = deliver ? "正在向所选官方终端会话投递免 Key 探针…" : "正在生成动态随机种子验真口令…";
  stopChatPolling();
  renderChatChallengeBox();

  try {
    const resp = await fetch("/api/fingerprint/chat/challenge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        expected_model: expectedModel,
        target_session: targetSession,
        deliver,
      }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.message || `HTTP ${resp.status}`);
    activeChallenge = body.challenge;
    chatIsErr = false;
    if (!deliver && activeChallenge?.prompt) {
      const copied = await copyTextSafe(activeChallenge.prompt);
      chatMsg = copied
        ? "✅ 已生成并自动复制到剪贴板！请直接粘贴到任意 AGY / Codex / DeepSeek 对话框发送，看板正在后台自动监听本地落盘结果…"
        : `${activeChallenge.delivery_note}（正在后台自动监听本地落盘结果…）`;
    } else {
      chatMsg = activeChallenge?.delivery_note || "已投递，正在自动监听本地落盘结果…";
    }
    startChatAutoPolling();
  } catch (err) {
    chatIsErr = true;
    chatMsg = `操作未完成：${err.message || "请求失败"}`;
  } finally {
    chatBusy = false;
    renderChatChallengeBox();
  }
}

async function submitActiveProbe() {
  if (probeRunning) return;
  const presetId = el("preset-select")?.value || "";
  const protocol = el("protocol")?.value || "openai";
  const baseUrl = (el("base-url")?.value || "").trim();
  const claimedModel = (el("model")?.value || "").trim();
  const apiKeyInput = el("api-key");
  const apiKey = apiKeyInput?.value || "";
  const includeCache = el("cache-check") ? Boolean(el("cache-check").checked) : true;
  const allowLocalTarget = el("allow-local-target") ? Boolean(el("allow-local-target").checked) : false;

  if (!claimedModel) {
    probeIsErr = true;
    probeMsg = "请先填写待测模型 ID。";
    renderAllFp();
    return;
  }

  probeRunning = true;
  probeIsErr = false;
  probeMsg = "正在直连目标端点执行四维探针…";
  probeCtrl = new AbortController();
  renderAllFp();

  try {
    const resp = await fetch("/api/fingerprint/probe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      signal: probeCtrl.signal,
      body: JSON.stringify({
        preset_id: presetId,
        protocol,
        base_url: baseUrl,
        claimed_model: claimedModel,
        api_key: apiKey,
        include_cache_probe: includeCache,
        allow_local_target: allowLocalTarget,
      }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.message || `HTTP ${resp.status}`);
    if (apiKeyInput) apiKeyInput.value = "";
    detail.report = body.report;
    detail.error = "";
    selectedRunId = body.report?.id || "";
    probeIsErr = false;
    probeMsg = `验真完成：${body.report?.verdict_label || "已生成报告"}`;
    cancelSlot(overview);
    await loadOverview();
  } catch (err) {
    if (probeCtrl?.signal.aborted) return;
    probeIsErr = true;
    probeMsg = `探针未完成：${err.message || "请求失败"}`;
  } finally {
    probeRunning = false;
    probeCtrl = null;
    renderAllFp();
  }
}

async function handleClick(event) {
  const btn = event.target.closest("button");
  if (!btn) return;
  if (btn.id === "fp-refresh") {
    cancelSlot(overview);
    loadOverview();
  } else if (btn.id === "fp-chat-start") {
    startChatChallenge();
  } else if (btn.id === "fp-chat-copy") {
    if (activeChallenge?.prompt) {
      const ok = await copyTextSafe(activeChallenge.prompt);
      chatIsErr = false;
      chatMsg = ok ? "✅ 已复制验真口令，请粘贴到任意 Agent 对话框发送。" : "请手动全选上方文本框复制。";
      renderChatChallengeBox();
    }
  } else if (btn.id === "fp-chat-verify-now") {
    checkChatVerificationOnce(true);
  } else if (btn.id === "fp-run-probe") {
    submitActiveProbe();
  } else if (btn.id === "fp-report-close") {
    selectedRunId = "";
    detail.report = null;
    detail.error = "";
    renderAllFp();
  } else if (btn.dataset.prefillPreset) {
    applyPresetToForm(btn.dataset.prefillPreset, btn.dataset.prefillModel || "");
    el("probe-panel")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } else if (btn.dataset.runId) {
    loadRunDetail(btn.dataset.runId);
  }
}

function handleChange(event) {
  const target = event.target;
  if (target?.id === "fp-preset-select") {
    applyPresetToForm(target.value);
  } else if (target?.id === "fp-chat-target") {
    userPickedTarget = true;
    updateChatStartButtonLabel();
  }
}

export function refresh() {
  if (!isActive() || !root) return;
  return loadOverview();
}

export function onVisibilityChange() {
  if (document.hidden) {
    cancelSlot(overview);
    cancelSlot(detail);
    return;
  }
  if (state.refreshMs > 0 && Date.now() - overview.fetchedAt >= Math.min(state.refreshMs, 5000)) {
    refresh();
  }
}

export function enter() {
  if (!root) {
    root = document.getElementById("page-fingerprint");
    if (root) {
      root.addEventListener("click", handleClick);
      root.addEventListener("change", handleChange);
    }
  }
  renderAllFp();
  return refresh();
}

export function leave() {
  stopChatPolling();
  cancelSlot(overview);
  cancelSlot(detail);
}
