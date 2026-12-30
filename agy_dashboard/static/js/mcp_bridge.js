import { state } from "./state.js";
import { escHtml as esc } from "./utils.js";

const providers = new Map([
  ["gemini-desktop", "Gemini Deck Desktop"], ["agy-cli", "AGY CLI"], ["codex", "Codex"], ["deepseek", "DeepSeek"],
]);
const statuses = new Map([
  ["queued", "桥已受理"], ["dispatched", "桥已发出"], ["acknowledged", "目标已收"],
  ["running", "执行中"], ["completed", "已完成"], ["failed", "已失败"], ["conflict", "终态冲突"],
]);
const availability = new Map([
  ["online", "在线"], ["offline", "离线"], ["unavailable", "不可用"], ["unknown", "待核"],
]);
const capabilities = new Map([["supported", "支持"], ["unsupported", "不支持"], ["unknown", "待核"]]);
const proofs = new Map([["dispatch", "仅发出"], ["ack", "可确认收件"], ["acknowledged", "可确认收件"],
  ["result", "可确认结果"], ["none", "无验证记录"]]);
const reasons = new Map([
  ["ack_timeout", "桥已发出，尚无目标回执，请核对目标会话。"],
  ["queue_timeout", "桥已受理，尚无发出记录，请核对桥接服务。"],
  ["dispatch_rejected", "适配器拒绝投递，请核对目标类型与方向。"],
  ["conflicting_terminal_events", "同一次尝试出现互斥终态，请核对目标回执。"],
  ["target_failed", "目标适配器报告失败，请核对失败事件与目标会话。"],
]);

const overview = { snapshot: null, error: "", request: null };
const detail = { snapshot: null, error: "", request: null };
let root, selected = "", page = 1, lastRefresh = 0, needsFirstLoad = false;
let source = "", target = "", status = "", onlyAttention = false, mobileSource = "gemini-desktop";
const el = name => root.querySelector("#bridge-" + name);
const active = () => state.page === "mcp-bridge" && !document.hidden;
const stamp = ts => ts == null ? "无记录" : new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
const option = (value, label) => `<option value="${esc(value)}">${esc(label)}</option>`;
const statusLabel = s => statuses.get(s) || s;
const proofLabel = p => proofs.get(p) || p || "待核";
const attentionPageCount = data => Math.max(1, Math.ceil(data.metrics.attention_count / data.page_size));

// Preserve expanded groups and keyboard focus when the records actually change.
function fill(node, html) {
  if (node._bridgeHtml === html) return;
  const focusKey = node.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  const open = new Set([...node.querySelectorAll("details[open]")].map(d => d.dataset.group));
  node.innerHTML = html;
  node._bridgeHtml = html;
  for (const group of node.querySelectorAll("details")) group.open = open.has(group.dataset.group);
  if (focusKey) [...node.querySelectorAll("[data-key]")].find(b => b.dataset.key === focusKey)?.focus({ preventScroll: true });
}

function selectOptions(name, html, value) {
  const node = el(name);
  fill(node, html);
  node.value = value;
}

function quality(slot) {
  const snap = slot.snapshot;
  const warnings = snap?.warnings?.map(w => w.message) || [];
  return [slot.error, snap && (slot.error || snap.state === "stale") ? "当前显示过期快照" : "",
    ...new Set(warnings)].filter(Boolean).join(" · ");
}

function render() {
  const snap = overview.snapshot;
  const unconfigured = snap?.warnings.some(w => w.code === "not_configured");
  el("status").textContent = [snap && `来源最后观察：${stamp(snap.observed_at)}`, quality(overview),
    !snap && !overview.error ? "正在读取桥接快照…" : ""].filter(Boolean).join(" · ");
  el("content").hidden = !snap || unconfigured;
  el("attention").hidden = !snap || unconfigured;
  if (!snap || unconfigured) return;
  const { endpoints, routes, metrics, handoffs, attention } = snap.data;
  const byId = new Map(endpoints.map(e => [e.id, e]));
  const provider = id => byId.get(id)?.provider || id.split(":")[0];
  const name = id => byId.get(id)?.label || providers.get(id) || id;
  el("attention").textContent = `需要我处理 ${metrics.attention_count}`;
  el("coverage").textContent = `已登记支持 ${metrics.capability_declared_count} / ${metrics.capability_total_count} 个方向`
    + ` · 目标回执已验证 ${metrics.capability_verified_count} / ${metrics.capability_total_count} 个方向`;
  const distribution = Object.entries(metrics.window_24h_by_status).map(([s, n]) => `${statusLabel(s)} ${n}`);
  el("counts").textContent = [`近 24 小时观察到 ${metrics.window_24h_total} 次交接`, ...distribution].join(" · ");

  const groups = [...providers].map(([p, label]) => {
    const instances = endpoints.filter(e => e.provider === p);
    const states = [...new Set(instances.map(e => availability.get(e.availability) || e.availability))].join(" / ");
    const items = instances.map(e => `<li>${esc(e.label)} · ${esc(availability.get(e.availability) || e.availability)}
      <br><small>${esc(e.id)} · 最后观察 ${esc(stamp(e.observed_at))}</small></li>`).join("");
    return `<details data-group="${p}"><summary data-key="group-${p}">${label} · ${instances.length} 个实例 · ${esc(states || "未登记")}</summary><ul>${items}</ul></details>`;
  });
  fill(el("endpoints"), groups.join(""));

  const matches = (id, filter, resolved = provider(id)) => !filter || id === filter || resolved === filter;
  const matchingRoutes = (s, t) => routes.filter(r => matches(r.source_id, s) && matches(r.target_id, t));
  const cell = (s, t, mobile) => {
    const rr = matchingRoutes(s, t);
    const declared = rr.find(r => r.source_id === s && r.target_id === t);
    const supported = rr.some(r => r.capability === "supported");
    const capability = supported ? "supported" : declared?.capability || "unknown";
    const label = supported && !declared ? "部分实例支持" : capabilities.get(capability) || "待核";
    return `<button type="button" class="${esc(capability)}" data-key="${s}-${t}" data-source="${s}" data-target="${t}"
      aria-pressed="${source === s && target === t}">${mobile ? providers.get(t) + " · " : ""}${label}</button>`;
  };
  const rows = [...providers].map(([s, label]) => `<tr><th scope="row">${label}</th>${[...providers.keys()]
    .map(t => `<td>${s === t ? "—" : cell(s, t, false)}</td>`).join("")}</tr>`);
  fill(el("matrix"), `<table><thead><tr><th>从 ↓ 到 →</th>${[...providers.values()].map(p => `<th scope="col">${p}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table>`);
  const providerOptions = [...providers].map(([id, label]) => option(id, label)).join("");
  selectOptions("mobile-source", providerOptions, mobileSource);
  fill(el("targets"), [...providers.keys()].filter(t => t !== mobileSource).map(t => cell(mobileSource, t, true)).join(""));

  if (source && target) {
    const rr = routes.filter(r => (matches(r.source_id, source) || r.source_id === provider(source))
                               && (matches(r.target_id, target) || r.target_id === provider(target)));
    fill(el("route"), rr.length ? `<ul>${rr.map(r => `<li>${esc(r.source_id)} → ${esc(r.target_id)} ·
      ${esc(capabilities.get(r.capability) || "待核")} · ${esc(proofLabel(r.proof_level))} · ${esc(stamp(r.verified_at))}
      <br><small>${esc(r.reason)}</small></li>`).join("")}</ul>` : "所选方向尚无验证记录。");
  } else fill(el("route"), "");

  const ids = new Set([...byId.keys(), ...[...handoffs, ...attention].flatMap(h => [h.source_id, h.target_id]), source, target]);
  const options = option("", "全部") + providerOptions + [...ids].filter(i => i && !providers.has(i))
    .map(id => option(id, name(id) === id ? id : `${name(id)} · ${id}`)).join("");
  selectOptions("source", options, source);
  selectOptions("target", options, target);
  selectOptions("filter-status", option("", "全部") + [...statuses].map(([v, l]) => option(v, l)).join(""), status);
  el("only-attention").checked = onlyAttention;
  const records = (onlyAttention ? attention : handoffs).filter(h => matches(h.source_id, source, h.source_provider)
    && matches(h.target_id, target, h.target_provider) && (!status || h.status === status));
  const pageCount = attentionPageCount(snap.data);
  el("pagination").hidden = !onlyAttention || pageCount <= 1;
  el("page-number").textContent = `${page} / ${pageCount}`;
  el("prev").disabled = page <= 1;
  el("next").disabled = page >= pageCount;
  const note = onlyAttention ? `全部 ${metrics.attention_count} 条需处理 · 本页 ${attention.length} 条` : `最近 ${handoffs.length} 条交接`;
  el("list-note").textContent = records.length ? note : (handoffs.length || onlyAttention ? note + " · 无符合条件的记录" : "尚无交接记录");
  fill(el("records"), records.map(h => `<button type="button" class="bridge-record" data-key="rec-${esc(h.id)}" data-id="${esc(h.id)}" aria-pressed="${selected === h.id}">
    <span>${esc(h.title || h.id)}<small>${esc(h.id)}</small></span><span>${esc(name(h.source_id))} → ${esc(name(h.target_id))}</span>
    <span class="${esc(h.status)}">${esc(statusLabel(h.status))}<small>最后观察 ${esc(stamp(h.observed_at))}</small>
    ${h.needs_attention ? `<small>${esc(reasons.get(h.attention_reason) || "需核对")} · 已等待 ${Math.max(0, snap.generated_at - h.attention_since)} 秒</small>` : ""}</span></button>`).join(""));
  renderDetail();
}

function renderDetail() {
  el("detail").hidden = !selected;
  if (!selected) return;
  const item = detail.snapshot?.data.handoff;
  el("detail-status").textContent = [selected, quality(detail), item && `最后观察 ${stamp(item.observed_at)}`,
    !detail.snapshot && !detail.error && "正在读取详情…"].filter(Boolean).join(" · ");
  if (!item) return fill(el("timeline"), "");
  const timeline = item.events.map(e => {
    const kind = statusLabel(e.kind);
    const claimed = ["acknowledged", "running", "completed"].includes(e.kind) && !e.target_receipt;
    return `<li>${esc(stamp(e.occurred_at))} · ${claimed ? "未获目标确认的报告：" : ""}${esc(kind)} · ${esc(e.producer)}
      <small>（${esc(e.attempt_id)}，入库 ${esc(stamp(e.received_at))}） ${esc(e.evidence_ref)}</small></li>`;
  }).join("");
  fill(el("timeline"), `<strong>${esc(item.title || item.id)} · ${esc(statusLabel(item.status))}</strong>
    <p>${esc(item.source_id)} → ${esc(item.target_id)} · 当前尝试 ${esc(item.current_attempt_id)}</p>
    <p>方向回执能力：${esc(proofLabel(item.route?.proof_level))} · 收件等待：${item.ack_latency_sec == null ? "无记录" : esc(item.ack_latency_sec) + " 秒"}</p>
    <p>${esc(item.next_step)}${item.result_ref ? " · 结果引用：" + esc(item.result_ref) : ""}</p>
    <p>事件 ${item.events.length} / ${item.event_count}（按入库顺序）</p><ol>${timeline}</ol>`);
}

function cancel(slot) {
  slot.request?.ctrl.abort();
  slot.request = null;
}

function load(slot, url, draw) {
  if (slot.request) return slot.request.promise;
  const ctrl = new AbortController();
  const request = { ctrl };
  slot.request = request;
  request.promise = (async () => {
    try {
      const res = await fetch(url, { signal: ctrl.signal, cache: "no-store" });
      const body = await res.json();
      if (slot.request !== request || !active()) return;
      if (!res.ok) {
        if (res.status === 404) slot.snapshot = null;
        throw new Error(body.message || `HTTP ${res.status}`);
      }
      if (slot === overview) {
        const validPage = Math.max(1, Math.min(page, attentionPageCount(body.data)));
        if (validPage !== page) {
          page = validPage;
          slot.request = null;
          return loadOverview();
        }
        lastRefresh = Date.now();
      }
      slot.snapshot = body;
      slot.error = "";
    } catch (err) {
      if (slot.request !== request || !active()) return;
      slot.error = `读取失败，可点击刷新重试。 ${err.message}`;
    } finally {
      if (slot.request === request) {
        slot.request = null;
        if (active()) draw();
      }
    }
  })();
  return request.promise;
}

function loadDetail() {
  return load(detail, "/api/mcp-bridge/handoffs/" + encodeURIComponent(selected), renderDetail);
}

function loadOverview() {
  return load(overview, "/api/mcp-bridge/overview" + (page > 1 ? "?attention_page=" + page : ""), render);
}

export function refresh() {
  if (!active() || !root) return;
  needsFirstLoad = false;
  return Promise.all([loadOverview(), selected ? loadDetail() : null]);
}

function selectHandoff(id) {
  cancel(detail);
  selected = id;
  detail.snapshot = null;
  detail.error = "";
  render();
  if (id) {
    loadDetail();
    el("detail").scrollIntoView({ block: "nearest" });
  }
}

function changePage(next) {
  cancel(overview);
  page = next;
  refresh();
}

function handleClick(event) {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.id === "bridge-refresh") refresh();
  else if (button.id === "bridge-close") {
    const prev = selected;
    selectHandoff("");
    [...el("records").querySelectorAll("button")].find(b => b.dataset.id === prev)?.focus();
  } else if (button.id === "bridge-attention") {
    onlyAttention = true;
    source = target = status = "";
    render();
    el("only-attention").focus();
  } else if (button.id === "bridge-prev") changePage(page - 1);
  else if (button.id === "bridge-next") changePage(page + 1);
  else if (button.dataset.id) selectHandoff(button.dataset.id);
  else if (button.dataset.source) {
    source = mobileSource = button.dataset.source;
    target = button.dataset.target;
    status = "";
    onlyAttention = false;
    render();
  }
}

function handleChange({ target: input }) {
  if (input.id === "bridge-source") source = input.value;
  if (input.id === "bridge-target") target = input.value;
  if (input.id === "bridge-filter-status") status = input.value;
  if (input.id === "bridge-mobile-source") mobileSource = input.value;
  if (input.id === "bridge-only-attention") onlyAttention = input.checked;
  render();
}

export function enter() {
  if (!root) {
    root = document.getElementById("page-mcp-bridge");
    root.addEventListener("click", handleClick);
    root.addEventListener("change", handleChange);
  }
  needsFirstLoad = true;
  render();
  return refresh();
}

export function leave() {
  cancel(overview);
  cancel(detail);
}

export function onVisibilityChange() {
  if (document.hidden) {
    needsFirstLoad ||= !overview.snapshot;
    leave();
  } else if (needsFirstLoad || (state.refreshMs > 0 && Date.now() - lastRefresh >= Math.min(state.refreshMs, 5000))) {
    return refresh();
  }
}
