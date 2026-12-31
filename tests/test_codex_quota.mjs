import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const html = await readFile(new URL("../agy_dashboard/static/index.html", import.meta.url), "utf8");
const elements = new Map();
for (const [, id] of html.matchAll(/\bid="([^"]+)"/g)) {
  elements.set(id, {
    id,
    value: "",
    title: "",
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
      return elements.get(selector.slice(1)) || { textContent: "", innerHTML: "" };
    },
    querySelectorAll() {
      return [];
    },
  });
}

globalThis.window = { location: { hash: "#codex" }, scrollTo() {} };
globalThis.document = {
  hidden: false,
  getElementById: (id) => elements.get(id),
  querySelectorAll: () => [],
};

const { state } = await import("../agy_dashboard/static/js/state.js");
const { renderCodex } = await import("../agy_dashboard/static/js/channels.js");
const { renderAll } = await import("../agy_dashboard/static/js/router.js");

function baseStats(codexOverride) {
  return {
    generated_at: 1798700000,
    elapsed_ms: 4,
    window: "5h",
    activity: { online: [], workers: [], commands: [], approvals: [], recent: [] },
    summary: {
      active_terminal_count: 1,
      root_thread_count: 1,
      total_subagent_runs: 0,
      active_colab_gpus: 0,
      colab_burn_rate_hourly: 0,
      codex_active_count: 1,
      codex_calls: 5,
      codex_est_cost_usd: 4.5,
      codex_all_est_cost_usd: 12.0,
    },
    quota: { available: false, groups: [] },
    colab: { fleet: {}, ccu: { timeline: {} }, active_vms: [], agent_jobs: [], history: [] },
    vertex: { summary: {}, threads: [], models: [], timeline: { buckets: [] } },
    aistudio: { config: {}, summary: {}, threads: [], models: [], timeline: { buckets: [] } },
    deepseek: { summary: {}, threads: [], models: [], timeline: { buckets: [] } },
    projects: [],
    threads: [],
    models: [],
    timeline: { buckets: [] },
    diagnostics: [],
    pending_approvals: [],
    remote_control: {},
    feishu_bridge: {},
    away_mode: {},
    codex: codexOverride,
  };
}

test("renderCodex handles Pro capacity, stale reset awaiting-sync, sublimit isolation, Unlimited Credits, and XSS/NaN guards", () => {
  state.page = "codex";

  // 1. Stale reset MUST NOT display confirmed 100.0% remaining (M-06)
  const staleCdx = {
    available: true,
    model_provider: "openai",
    default_model: "gpt-6.3-astra",
    summary: { active_terminal_count: 1, root_thread_count: 2 },
    archived_db_only: {},
    threads: [],
    models: [],
    timeline: { buckets: [] },
    quota: {
      available: true,
      is_official_provider: true,
      plan_type: "pro",
      plan_label: "ChatGPT Pro",
      observed_at: 1798600000,
      credits: { has_credits: false, unlimited: false, balance: "0" },
      buckets: [
        {
          limit_id: "codex",
          is_main_pool: true,
          window: "weekly",
          label: "周限额 (Weekly 7d)",
          used_percent: null,
          remaining_percent: null,
          used_fraction: null,
          remaining_fraction: null,
          recorded_used_percent: 22.0,
          is_stale_reset: true,
          estimate: { window: "weekly", status: "quota_stale", used: { calls: 0 } },
        },
      ],
      primary_estimate: { window: "weekly", status: "quota_stale", used: { calls: 0 } },
    },
  };
  state.data = baseStats(staleCdx);
  renderAll();
  assert.match(elements.get("cdx-quota-grid").innerHTML, /已重置 · 待刷新/);
  assert.doesNotMatch(elements.get("cdx-quota-grid").innerHTML, /100\.0%/);
  assert.equal(elements.get("tab-badge-codex").textContent, "1 活跃 · 待刷新");

  // 2. Sub-model 0% limit MUST NOT pull down main Codex 80% tab badge (M-05) + XSS/non-numeric coercion (L-03)
  const sublimitCdx = {
    available: true,
    model_provider: "openai",
    default_model: "gpt-6.3-astra",
    ps_running_processes: "<img src=x onerror=alert(1)>",
    summary: {
      active_terminal_count: "<script>alert(1)</script>",
      root_thread_count: "3",
      total_subagent_runs: "NaN",
      all_calls: "bad",
    },
    archived_db_only: { count: "<svg onload=1>" },
    threads: [],
    models: [],
    timeline: { buckets: [] },
    quota: {
      available: true,
      is_official_provider: true,
      plan_type: "pro",
      plan_label: "<b onclick=x>Pro</b>",
      rate_limit_reached: false,
      observed_at: 1798699000,
      buckets: [
        {
          limit_id: "codex",
          is_main_pool: true,
          window: "weekly",
          label: "周限额",
          used_percent: 20.0,
          remaining_percent: 80.0,
          used_fraction: 0.2,
          remaining_fraction: 0.8,
          bucket_limit_reached: false,
          is_stale_reset: false,
          estimate: {
            window: "weekly",
            status: "calibrated",
            used_fraction: 0.2,
            remaining_fraction: 0.8,
            used: {
              calls: "<img src=x onerror=1>",
              gross_tokens: 100000,
              in_tokens: 20000,
              cache_tokens: 75000,
              out_tokens: 5000,
              cache_hit_rate: 0.789,
              est_cost_usd: 1.2,
              post_snapshot_calls: 2,
              post_snapshot_gross_tokens: 5000,
            },
            total: { gross_tokens: 500000, billable_tokens: 125000, weighted: 200000, est_cost_usd: 6.0 },
            remaining: { gross_tokens: 400000, billable_tokens: 100000, weighted: 160000, est_cost_usd: 4.8 },
            per_1pct: { gross_tokens: 5000, weighted: 2000, est_cost_usd: 0.06 },
          },
        },
        {
          limit_id: "submodel",
          is_main_pool: false,
          window: "5h",
          label: "[submodel] 5 小时滚动限额",
          used_percent: 100.0,
          remaining_percent: 0.0,
          used_fraction: 1.0,
          remaining_fraction: 0.0,
          bucket_limit_reached: true,
          is_stale_reset: false,
          estimate: { window: "5h", status: "sublimit_unattributed" },
        },
      ],
      primary_estimate: null,
    },
  };
  sublimitCdx.quota.primary_estimate = sublimitCdx.quota.buckets[0].estimate;
  state.data = baseStats(sublimitCdx);
  renderAll();
  assert.equal(elements.get("tab-badge-codex").textContent, "1 活跃 · 80%");
  assert.match(elements.get("cdx-quota-grid").innerHTML, /子模型专项独立限额/);
  assert.match(elements.get("cdx-capacity-grid").innerHTML, /另有 2 步新增调用/);
  for (const id of ["cdx-quota-grid", "cdx-capacity-grid", "cdx-info-grid"]) {
    const rendered = elements.get(id).innerHTML;
    assert.doesNotMatch(rendered, /<script|<img|<svg|<b onclick/i);
  }

  // 3. Credits-only account without window buckets (B-01)
  const creditsOnlyCdx = {
    available: true,
    model_provider: "openai",
    default_model: "gpt-6.3-astra",
    summary: {},
    archived_db_only: {},
    threads: [],
    models: [],
    timeline: { buckets: [] },
    quota: {
      available: true,
      is_official_provider: true,
      plan_type: "enterprise",
      plan_label: "Enterprise",
      credits: { has_credits: true, unlimited: true, balance: "" },
      buckets: [],
      primary_estimate: null,
      secondary_estimate: null,
    },
  };
  state.data = baseStats(creditsOnlyCdx);
  renderCodex(creditsOnlyCdx, 1798700000, "5h");
  renderAll();
  assert.match(elements.get("cdx-quota-grid").innerHTML, /Unlimited Credits/);
  assert.equal(elements.get("cdx-capacity-grid").hidden, true);
  assert.equal(elements.get("tab-badge-codex").textContent, "1 活跃 · ∞");
});
