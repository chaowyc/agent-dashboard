import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const html = await readFile(new URL("../agy_dashboard/static/index.html", import.meta.url), "utf8");
const elements = new Map();
for (const [, id] of html.matchAll(/\bid="([^"]+)"/g)) {
  elements.set(id, {
    id,
    value: "",
    checked: true,
    hidden: false,
    disabled: false,
    innerHTML: "",
    textContent: "",
    dataset: {},
    handlers: {},
    classList: { add() {}, remove() {}, toggle() {} },
    addEventListener(name, fn) {
      this.handlers[name] = fn;
    },
    querySelector(selector) {
      return elements.get(selector.slice(1));
    },
    querySelectorAll() {
      return [];
    },
    contains() {
      return false;
    },
    closest() {
      return this;
    },
    focus() {},
    scrollIntoView() {},
  });
}

globalThis.window = { location: { hash: "#fingerprint" } };
globalThis.document = {
  hidden: false,
  getElementById: (id) => elements.get(id),
  querySelectorAll: () => [],
};

const { state, DATA_PAGES, parseHashPage, actions } = await import("../agy_dashboard/static/js/state.js");
const fp = await import("../agy_dashboard/static/js/fingerprint.js");
const { switchPage } = await import("../agy_dashboard/static/js/router.js");
const root = elements.get("page-fingerprint");
const flush = () => new Promise((resolve) => setImmediate(resolve));

test("fingerprint tab hash routing, XSS escaping, preset prefill, and active probe key clearing", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", (url, opts = {}) =>
    new Promise((resolve) => {
      calls.push({
        url,
        method: opts.method || "GET",
        body: opts.body ? JSON.parse(opts.body) : null,
        signal: opts.signal,
        finish: (payload, status = 200) =>
          resolve({ ok: status === 200, status, json: async () => payload }),
      });
    })
  );
  actions.renderAll = () => {};

  assert.match(html, /data-page="fingerprint"/);
  assert.equal(parseHashPage(), "fingerprint");
  assert.equal(DATA_PAGES.includes("fingerprint"), false);

  switchPage("fingerprint", false);
  assert.equal(root.hidden, false);
  assert.equal(elements.get("metric-tabs").hidden, true);
  assert.equal(elements.get("window-tabs").hidden, true);
  assert.equal(calls[0].url, "/api/fingerprint/overview");

  calls[0].finish({
    ok: true,
    schema_version: 1,
    observed_at: 100,
    data: {
      passive: {
        audited_sessions: 5,
        anomaly_count: 1,
        notice_count: 0,
        channels: [{ channel: "codex", label: "Codex", provider: "relay1", is_custom_relay: true, sessions_audited: 5, anomaly_count: 1 }],
        findings: [
          {
            id: "f1",
            severity: "warn",
            title: "<script>alert(1)</script>",
            evidence: "reasoning_tokens=0",
            session_id: "abcd1234",
            model: "gpt-6.2-astra",
            suggested_preset: "codex:relay1",
          },
        ],
      },
      presets: [
        {
          id: "codex:relay1",
          label: "Codex · relay1",
          protocol: "openai",
          base_url: "https://relay.example.com/v1",
          default_model: "gpt-6.2-astra",
          is_custom_relay: true,
          key_ready: true,
          key_hint: "环境变量 $RELAY_KEY",
        },
      ],
      history: [],
      baselines: { families: [] },
    },
  });
  await flush();

  assert.match(elements.get("fp-findings-list").innerHTML, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.doesNotMatch(elements.get("fp-findings-list").innerHTML, /<script>/);

  // Zero-Key Native In-Conversation Challenge & Verification
  t.mock.method(globalThis, "setInterval", () => 1);
  t.mock.method(globalThis, "clearInterval", () => {});
  await root.handlers.click({
    target: { id: "fp-chat-start", dataset: {}, closest() { return this; } },
  });
  const chCall = calls.at(-1);
  assert.equal(chCall.url, "/api/fingerprint/chat/challenge");
  assert.equal(chCall.method, "POST");
  chCall.finish({
    ok: true,
    challenge: {
      id: "fpc-112233445566",
      nonce: "FP-deadbeef",
      delivered: false,
      delivery_note: "请粘贴到对话框",
      prompt: "[Verification Nonce: FP-deadbeef]\n...",
    },
  });
  await flush();
  assert.equal(elements.get("fp-chat-active-box").hidden, false);
  assert.match(elements.get("fp-chat-prompt-text").value, /FP-deadbeef/);

  await root.handlers.click({
    target: { id: "fp-chat-verify-now", dataset: {}, closest() { return this; } },
  });
  const vfCall = calls.at(-1);
  assert.equal(vfCall.url, "/api/fingerprint/chat/verify");
  vfCall.finish({
    ok: true,
    status: "completed",
    report: {
      id: "fp-chat0011223344",
      mode: "chat",
      created_at: 115,
      protocol: "chat:antigravity",
      endpoint_masked: "Antigravity · 会话 aaaa1111",
      claimed_model: "claude-opus-4-6-thinking",
      verdict: "verified",
      verdict_label: "对话内验真通过 · 未见降智",
      confidence: "high",
      reasons: ["零工具裸算通过"],
      probe_cost_tokens: { total_tokens: 23800 },
      dimensions: {
        protocol: { gateway_label: "Antigravity 原生客户端落盘", returned_model: "claude-opus-4-6-thinking", ttft_ms: 3100, decode_tps: 42.0, has_reasoning_signal: true },
        tokenizer: { mode: "chat", tool_calls_count: 0, tool_names: [], top_family_label: "Anthropic Claude" },
        iq: { score: 100, passed_count: 3, total_count: 3, tasks: [] },
        cache: { enabled: true, status: "hit", detail: "命中 92%" },
      },
    },
  });
  await flush();
  calls.at(-1).finish({
    ok: true,
    schema_version: 1,
    observed_at: 116,
    data: {
      passive: null,
      cli_runners: [
        {
          id: "cli:codex",
          cli: "codex",
          channel: "codex",
          label: "🚀 后台直调 Codex CLI",
          model: "gpt-6.2-astra",
          supports_model_arg: true,
          status: "ready",
        },
      ],
      chat_targets: [],
      presets: [{ id: "codex:relay1", label: "Codex · relay1", protocol: "openai", base_url: "https://relay.example.com/v1", default_model: "gpt-6.2-astra", is_custom_relay: true, key_ready: true, key_hint: "环境变量 $RELAY_KEY" }],
      history: [],
      baselines: { families: [] },
    },
  });
  await flush();
  assert.match(elements.get("fp-report-body").innerHTML, /100% 纯模型裸算/);
  // Auto-selects first available official CLI runner when user hasn't manually changed dropdown
  assert.equal(elements.get("fp-chat-target").value, "cli:codex");
  assert.match(elements.get("fp-chat-start").textContent, /一键后台调用官方 CLI/);

  // 1-click Direct Official CLI invocation -> POST /api/fingerprint/cli/run
  elements.get("fp-chat-expected-model").value = "gpt-6.2-astra";
  root.handlers.click({
    target: { id: "fp-chat-start", dataset: {}, closest() { return this; } },
  });
  const cliCall = calls.at(-1);
  assert.equal(cliCall.url, "/api/fingerprint/cli/run");
  assert.equal(cliCall.method, "POST");
  assert.equal(cliCall.body.cli, "codex");
  assert.equal(cliCall.body.model, "gpt-6.2-astra");
  cliCall.finish({
    ok: true,
    report: {
      id: "fp-cli0011223344",
      mode: "cli",
      created_at: 118,
      protocol: "cli:codex",
      endpoint_masked: "Codex CLI (openai 无痕直调) · 会话 cdx-ephem",
      claimed_model: "gpt-6.2-astra",
      verdict: "verified",
      verdict_label: "官方 CLI 直调验真通过 · 未见降智",
      confidence: "high",
      reasons: ["官方 CLI 无痕沙盒直调通过"],
      probe_cost_tokens: { total_tokens: 1502 },
      dimensions: {
        protocol: { gateway_label: "Codex CLI 原生客户端落盘", returned_model: "gpt-6.2-astra", ttft_ms: 4200, decode_tps: 28.5, has_reasoning_signal: true },
        tokenizer: { mode: "cli", tool_calls_count: 0, tool_names: [], top_family_label: "OpenAI GPT" },
        iq: { score: 100, passed_count: 3, total_count: 3, tasks: [] },
        cache: { enabled: true, status: "hit", detail: "命中 1024 tokens" },
      },
    },
  });
  await flush();
  calls.at(-1).finish({
    ok: true,
    schema_version: 1,
    observed_at: 119,
    data: { passive: null, cli_runners: [{ id: "cli:codex", cli: "codex", label: "🚀 后台直调 Codex CLI", model: "gpt-6.2-astra" }], chat_targets: [], presets: [{ id: "codex:relay1", label: "Codex · relay1", protocol: "openai", base_url: "https://relay.example.com/v1", default_model: "gpt-6.2-astra", is_custom_relay: true, key_ready: true, key_hint: "环境变量 $RELAY_KEY" }], history: [], baselines: { families: [] } },
  });
  await flush();
  assert.match(elements.get("fp-report-body").innerHTML, /免 Key 后台直调官方 CLI/);

  // Prefill button fills preset & model
  root.handlers.click({
    target: {
      dataset: { prefillPreset: "codex:relay1", prefillModel: "gpt-6.2-astra" },
      closest() {
        return this;
      },
    },
  });
  assert.equal(elements.get("fp-base-url").value, "https://relay.example.com/v1");
  assert.equal(elements.get("fp-model").value, "gpt-6.2-astra");

  // Running active probe submits POST and clears ephemeral password input afterwards
  elements.get("fp-api-key").value = "sk-ephemeral-secret";
  root.handlers.click({
    target: {
      id: "fp-run-probe",
      dataset: {},
      closest() {
        return this;
      },
    },
  });
  const postCall = calls.at(-1);
  assert.equal(postCall.url, "/api/fingerprint/probe");
  assert.equal(postCall.method, "POST");
  assert.equal(postCall.body.api_key, "sk-ephemeral-secret");

  postCall.finish({
    ok: true,
    report: {
      id: "fp-6b2a0011223344",
      created_at: 120,
      protocol: "openai",
      endpoint_masked: "https://relay.example.com/v1",
      claimed_model: "gpt-6.2-astra",
      claimed_family_label: "OpenAI GPT",
      observed_family_label: "DeepSeek (CJK-Dense BPE)",
      verdict: "suspect_spoof",
      verdict_label: "高度疑似套壳 / 跨家族替换",
      confidence: "high",
      reasons: ["物理分词器不匹配"],
      probe_cost_tokens: { total_tokens: 420 },
      dimensions: {
        protocol: { gateway_label: "OneAPI / NewAPI Relay", ttft_ms: 150, decode_tps: 88.2 },
        tokenizer: { digit_per_unit: 12.5, polyglot_per_unit: 26.0, framing_overhead_tokens: 65, hidden_prompt_suspected: true },
        iq: { score: 35, passed_count: 1, total_count: 3, tasks: [] },
        cache: { enabled: true, status: "miss", detail: "未命中" },
      },
    },
  });
  await flush();
  // Finish post-probe overview refresh
  calls.at(-1).finish({
    ok: true,
    schema_version: 1,
    observed_at: 121,
    data: { passive: null, presets: [], history: [], baselines: { families: [] } },
  });
  await flush();

  assert.equal(elements.get("fp-api-key").value, "");
  assert.equal(elements.get("fp-report-panel").hidden, false);
  assert.match(elements.get("fp-report-body").innerHTML, /高度疑似套壳/);

  // Leaving tab aborts in-flight overview refresh
  fp.refresh();
  const inflight = calls.at(-1);
  switchPage("token", false);
  assert.equal(inflight.signal.aborted, true);
  assert.equal(root.hidden, true);
});
