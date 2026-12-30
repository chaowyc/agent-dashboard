import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const html = await readFile(new URL("../agy_dashboard/static/index.html", import.meta.url), "utf8");
const elements = new Map();
for (const [, id] of html.matchAll(/\bid="([^"]+)"/g)) {
  elements.set(id, {
    id, dataset: {}, handlers: {}, classList: { add() {}, remove() {}, toggle() {} },
    addEventListener(name, fn) { this.handlers[name] = fn; },
    querySelector(selector) { return elements.get(selector.slice(1)); },
    querySelectorAll() { return []; },
    contains() { return false; },
    closest() { return this; },
    focus() { document.activeElement = this; },
    scrollIntoView() {},
  });
}
globalThis.window = { location: { hash: "#mcp-bridge" } };
globalThis.document = {
  hidden: false, getElementById: id => elements.get(id), querySelectorAll: () => [],
};
const { state, DATA_PAGES, parseHashPage, actions } = await import("../agy_dashboard/static/js/state.js");
const bridge = await import("../agy_dashboard/static/js/mcp_bridge.js");
const { switchPage } = await import("../agy_dashboard/static/js/router.js");
const { scheduleRefresh } = await import("../agy_dashboard/static/js/api.js");
const el = id => elements.get("bridge-" + id);
const root = elements.get("page-mcp-bridge");
const flush = () => new Promise(resolve => setImmediate(resolve));
const click = button => root.handlers.click({ target: button });
const control = dataset => ({ dataset, closest() { return this; } });

const h = { id: "ho-fixture", title: "<script>fixture</script>", status: "acknowledged", source_id: "agy-cli:src",
  target_id: "codex:t1", created_at: 20, observed_at: 22, needs_attention: false };
function snapshot(handoffs = [h]) {
  return { schema_version: 1, revision: "fixture", state: "ok", generated_at: 25, observed_at: 22, warnings: [],
    data: { endpoints: [{ id: "codex:t1", label: 'Instance "one"', provider: "codex", availability: "offline" }],
      routes: [{ source_id: "agy-cli", target_id: "codex", capability: "supported", proof_level: "acknowledged", reason: "<fixture>" },
        { source_id: "codex", target_id: "agy-cli", capability: "supported", proof_level: "dispatch" }],
      handoffs, attention: [], page_size: 50,
      metrics: { window_24h_total: handoffs.length, window_24h_by_status: {}, capability_declared_count: 2, capability_verified_count: 1,
        capability_total_count: 12, attention_count: 0 } } };
}
function detailSnapshot(id, title) {
  return { ...snapshot(), data: { handoff: { ...h, id, title, current_attempt_id: "try-1", events: [], event_count: 0,
    next_step: "到目标会话核对结果" } } };
}

test("direct hash, visible polling, selection races, hide/resume and manual refresh", async t => {
  const calls = [], ticks = new Map();
  t.mock.method(globalThis, "fetch", (url, opts) => new Promise(resolve => {
    if (url.startsWith("/api/stats?")) {
      resolve({ ok: true, json: async () => ({ window: "5h", generated_at: 25 }) });
    } else calls.push({ url, signal: opts.signal, finish: (body, status = 200) =>
      resolve({ ok: status === 200, status, json: async () => body }) });
  }));
  t.mock.method(globalThis, "setInterval", cb => { const id = Symbol(); ticks.set(id, cb); return id; });
  t.mock.method(globalThis, "clearInterval", id => ticks.delete(id));
  actions.renderAll = () => {};
  assert.match(html, /data-page="mcp-bridge"/);
  assert.equal(parseHashPage(), "mcp-bridge");
  assert.equal(DATA_PAGES.includes("mcp-bridge"), false);
  switchPage(parseHashPage(), false);
  assert.equal(root.hidden, false);
  assert.equal(elements.get("metric-tabs").hidden, true);
  assert.equal(elements.get("window-tabs").hidden, true);
  assert.equal(calls[0].url, "/api/mcp-bridge/overview");
  bridge.refresh();
  assert.equal(calls.length, 1);
  calls[0].finish(snapshot([{ ...h, source_id: "sender", source_provider: "agy-cli",
    target_id: "alias-worker", target_provider: "codex" }]));
  await flush();
  assert.match(el("matrix").innerHTML, /支持/);
  assert.equal(el("coverage").textContent, "已登记支持 2 / 12 个方向 · 目标回执已验证 1 / 12 个方向");
  assert.match(el("records").innerHTML, /&lt;script&gt;/);
  assert.doesNotMatch(el("records").innerHTML, /<script>/);
  click(control({ source: "agy-cli", target: "codex" }));
  assert.match(el("route").innerHTML, /&lt;fixture&gt;/);
  assert.match(el("route").innerHTML, /可确认收件/);
  assert.match(el("records").innerHTML, /alias-worker/);
  click(control({ id: h.id }));
  const first = calls.at(-1);
  assert.equal(first.url, "/api/mcp-bridge/handoffs/ho-fixture");
  click(control({ id: "ho-second" }));
  assert.equal(first.signal.aborted, true);
  calls.at(-1).finish(detailSnapshot("ho-second", "second"));
  first.finish(detailSnapshot(h.id, "wrong detail"));
  await flush();
  assert.match(el("timeline").innerHTML, /second/);
  assert.doesNotMatch(el("timeline").innerHTML, /wrong detail/);

  scheduleRefresh();
  [...ticks.values()][0]();
  const [slowOverview, slowDetail] = calls.slice(-2);
  switchPage("token", false);
  assert.equal(slowOverview.signal.aborted && slowDetail.signal.aborted, true);
  assert.equal(root.hidden, true);
  assert.equal(elements.get("metric-tabs").hidden || elements.get("window-tabs").hidden, false);
  const count = calls.length;
  [...ticks.values()][0]();
  assert.equal(calls.length, count);
  switchPage("mcp-bridge", false);
  calls.at(-2).finish(snapshot());
  calls.at(-1).finish(detailSnapshot("ho-second", "new"));
  slowOverview.finish(snapshot([{ ...h, title: "late overview" }]));
  slowDetail.finish(detailSnapshot("ho-second", "late detail"));
  await flush();
  assert.doesNotMatch(el("records").innerHTML, /late overview/);
  assert.match(el("timeline").innerHTML, /new/);
  assert.equal(el("source").value, "agy-cli");

  click(el("bridge-refresh") || el("refresh"));
  document.hidden = true;
  bridge.onVisibilityChange();
  scheduleRefresh();
  assert.equal(ticks.size, 0);
  assert.equal(calls.at(-1).signal.aborted, true);
  const hiddenCount = calls.length;
  bridge.refresh();
  assert.equal(calls.length, hiddenCount);
  const now = Date.now();
  t.mock.method(Date, "now", () => now + 60_000);
  state.lastStatsFetchAt = Date.now();
  document.hidden = false;
  bridge.onVisibilityChange();
  assert.equal(calls.length, hiddenCount + 2);
  calls.at(-2).finish({ message: "fixture read failure" }, 503);
  calls.at(-1).finish({ message: "detail failure" }, 503);
  await flush();
  assert.match(el("status").textContent, /过期快照/);
  assert.match(el("detail-status").textContent, /过期快照/);
  assert.match(el("records").innerHTML, /ho-fixture/);
  assert.match(el("timeline").innerHTML, /new/);
  state.refreshMs = 0;
  scheduleRefresh();
  const pausedCount = calls.length;
  bridge.onVisibilityChange();
  assert.equal(calls.length, pausedCount);
  click(el("close"));
  click(el("refresh"));
  assert.equal(calls.length, pausedCount + 1);
  calls.at(-1).finish(snapshot([]));
  await flush();
  assert.match(el("list-note").textContent, /尚无交接/);
  assert.match(el("matrix").innerHTML, /支持/);
  switchPage("colab", false);
  switchPage("mcp-bridge", false);
  assert.equal(calls.length, pausedCount + 2);
  calls.at(-1).finish({ ...snapshot([]), state: "partial", warnings: [{ code: "not_configured", message: "尚未配置" }] });
  await flush();
  assert.equal(el("content").hidden, true);
  assert.match(el("status").textContent, /尚未配置/);
});

test("refetches the last valid attention page when alerts shrink", async t => {
  const alerts = Array.from({ length: 51 }, (_, index) => ({
    ...h, id: "alert-" + (index + 1), needs_attention: true, attention_since: 20,
  }));
  const pages = [];
  t.mock.method(globalThis, "fetch", async url => {
    const request = new URL(url, "http://localhost");
    assert.equal(request.pathname, "/api/mcp-bridge/overview");
    const page = Number(request.searchParams.get("attention_page") || 1);
    pages.push(page);
    const body = snapshot([]);
    body.data.attention_page = page;
    body.data.metrics.attention_count = alerts.length;
    body.data.attention = alerts.slice((page - 1) * 50, page * 50);
    return { ok: true, json: async () => body };
  });

  state.page = "mcp-bridge";
  await bridge.enter();
  t.after(bridge.leave);
  click(el("attention"));
  click(el("next"));
  await flush();
  assert.equal(el("page-number").textContent, "2 / 2");
  assert.match(el("records").innerHTML, /data-id="alert-51"/);

  alerts.length = 1;
  await bridge.refresh();
  assert.deepEqual(pages, [1, 2, 2, 1]);
  assert.equal(el("page-number").textContent, "1 / 1");
  assert.equal(el("pagination").hidden, true);
  assert.match(el("records").innerHTML, /data-id="alert-1"/);
  assert.doesNotMatch(el("records").innerHTML, /data-id="alert-51"/);
});
