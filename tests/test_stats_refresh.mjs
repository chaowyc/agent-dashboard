import assert from "node:assert/strict";
import test from "node:test";

globalThis.window = { location: { hash: "" } };
const status = {};
globalThis.document = { getElementById: () => status };
const { state, actions } = await import("../agy_dashboard/static/js/state.js");
const { fetchStats } = await import("../agy_dashboard/static/js/api.js");
actions.renderAll = () => {};

test("coalesce polling, preserve manual refresh, reject stale responses and retain good snapshot", async () => {
  const calls = [];
  globalThis.fetch = (url, { signal }) => new Promise((resolve, reject) => {
    calls.push({ url, signal, reject, finish: window => resolve({ ok: true, json: async () => ({ window, generated_at: 123 }) }) });
  });
  const first = fetchStats();
  assert.equal(fetchStats(), first);
  assert.equal(fetchStats(true), first);
  fetchStats(true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].signal.aborted, false);
  calls[0].finish("5h");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.length, 2);
  assert.match(calls[1].url, /refresh_quota=1/);
  calls[1].finish("5h");
  await first;
  const slow = fetchStats();
  state.window = "1h";
  const newWindow = fetchStats();
  assert.equal(calls[2].signal.aborted, true);
  assert.match(status.textContent, /当前显示 5h 快照/);
  calls[3].finish("1h");
  await newWindow;
  calls[2].finish("5h");
  await slow;
  assert.equal(state.data.window, "1h");
  const failed = fetchStats();
  calls[4].reject(new Error("offline"));
  await failed;
  assert.match(status.textContent, /读取失败.*当前显示 1h 快照/);
  assert.equal(state.data.window, "1h");
});
