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
    style: {},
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

const filterPills = ["all", "live", "hold", "ended"].map((key) => ({
  dataset: { jobFilter: key },
  textContent: "",
  classList: {
    active: false,
    toggle(_cls, on) {
      this.active = Boolean(on);
    },
  },
}));

globalThis.window = { location: { hash: "#colab" }, scrollTo() {} };
globalThis.document = {
  hidden: false,
  activeElement: null,
  getElementById: (id) => elements.get(id),
  querySelectorAll: (sel) => (sel === "#colab-job-filter-pills .pill" ? filterPills : []),
};

const { state } = await import("../agy_dashboard/static/js/state.js");
const { renderGpuTasks, renderColabLifecycle, renderColab } = await import(
  "../agy_dashboard/static/js/colab.js"
);

test("renderGpuTasks hides single-task lists and highlights parallel warnings", () => {
  const nowSec = 1798700000;
  assert.equal(renderGpuTasks([], nowSec), "");
  assert.equal(
    renderGpuTasks([{ role: "owner", run_id: "r1", name: "main", phase: "running", step: 10, sync: "drive", updated_epoch: nowSec }], nowSec),
    ""
  );

  const htmlOut = renderGpuTasks(
    [
      { role: "owner", run_id: "own-1", name: "baseline", phase: "running", step: 1024, sync: "drive", updated_epoch: nowSec - 10 },
      { role: "parallel", run_id: "par-1", name: "ablation", phase: "failed", step: 88, sync: "error", updated_epoch: nowSec - 5 },
    ],
    nowSec
  );
  assert.match(htmlOut, /同卡任务 · 1 \/ 2 运行中/);
  assert.match(htmlOut, /<span>主任务<\/span>baseline/);
  assert.match(htmlOut, /<span>并行<\/span>ablation/);
  assert.match(htmlOut, /1,024|1024/);
  assert.match(htmlOut, /gpu-task gpu-task-warn/);
  assert.match(htmlOut, /失败 · 同步告警/);
});

test("renderColabLifecycle counts parallel tasks, filters sub-task warnings, and searches sub-task names", () => {
  const nowSec = 1798700000;
  const tasks = [
    { role: "owner", run_id: "own-1", name: "main-run", phase: "running", step: 50, sync: "drive", updated_epoch: nowSec - 12 },
    { role: "parallel", run_id: "par-live", name: "seed-42", phase: "running", step: 25, sync: "local", updated_epoch: nowSec - 8 },
    { role: "parallel", run_id: "par-err", name: "seed-99", phase: "stale", step: 12, sync: "retry", updated_epoch: nowSec - 300 },
  ];
  const job = {
    job_id: "gpu-a:own-1",
    session: "gpu-a",
    run_id: "own-1",
    source: "colab_run",
    is_live: true,
    overall_state: "running",
    overall_label: "实验中",
    current_step: 3,
    sku_label: "A100 80GB",
    stages: [],
    tasks,
  };
  const colabPayload = {
    fleet: { running_count: 1 },
    active_vms: [], // cloud probe offline: summary must still count parallel tasks from live running jobs
    agent_jobs: [job],
    agent_jobs_all: [job],
    agent_jobs_all_count: 1,
  };

  state.colabJobFilter = "all";
  state.colabJobSearch = "";
  renderColabLifecycle(colabPayload, nowSec, "5h");
  assert.match(elements.get("colab-jobs-meta").textContent, /1 台运行 · 2 个任务/);
  assert.match(elements.get("colab-jobs-list").innerHTML, /同卡任务 · 2 \/ 3 运行中/);

  // Parallel child warning surfaces under "暖保留 / 告警" filter even while owner is "running"
  state.colabJobFilter = "hold";
  renderColabLifecycle(colabPayload, nowSec, "5h");
  assert.match(elements.get("colab-jobs-list").innerHTML, /seed-99/);

  // Search box matches parallel child run_id / name
  state.colabJobFilter = "all";
  state.colabJobSearch = "seed-42";
  renderColabLifecycle(colabPayload, nowSec, "5h");
  assert.match(elements.get("colab-jobs-list").innerHTML, /gpu-a/);

  state.colabJobSearch = "nonexistent-subtask";
  renderColabLifecycle(colabPayload, nowSec, "5h");
  assert.doesNotMatch(elements.get("colab-jobs-list").innerHTML, /lifecycle-job-card/);
  state.colabJobSearch = "";
});

test("renderColab suppresses single-job driveBadge on multi-task VM card and flags parallel warning", () => {
  const nowSec = 1798700000;
  const tasks = [
    { role: "owner", run_id: "own-1", name: "main", phase: "running", step: 10, sync: "drive", updated_epoch: nowSec - 5 },
    { role: "parallel", run_id: "par-1", name: "worker-b", phase: "failed", step: 3, sync: "drive", updated_epoch: nowSec - 2 },
  ];
  renderColab(
    {
      cloud_available: true,
      fetching: false,
      us_tunnel_online: true,
      ccu: { balance: 80.0, burn_rate_hourly: 13.1, timeline: { buckets: [], series: [] } },
      fleet: { active_count: 1, slots_used: 1, slots_limit: 5, running_count: 1 },
      active_vms: [
        {
          name: "gpu-a",
          endpoint: "ep-1",
          accelerator: "A100",
          shape: "High-RAM",
          region: "us-central1",
          kernel_state: "busy",
          kernel_connections: 1,
          keepalive_count: 1,
          uptime_sec: 600,
          est_ccu_per_hr: 13.1,
          est_ccu_burned: 2.2,
          colab_run: { run_id: "own-1", sync_mode: "host_rclone_bridge", gdrive_synced_seq: 2, synced_files: 4 },
          tasks,
          stages: [],
        },
      ],
      agent_jobs: [],
      agent_jobs_all: [],
      history: [],
    },
    nowSec,
    "5h"
  );
  const vmsHtml = elements.get("colab-vms-grid").innerHTML;
  assert.match(vmsHtml, /colab-vm-card vm-warn/);
  assert.match(vmsHtml, /同卡任务 · 1 \/ 2 运行中/);
  assert.doesNotMatch(vmsHtml, /rclone→Drive #2/);
});

test("renderColabLifecycle surfaces running parallel tasks when owner is warm-held (SUCCEEDED_HELD_WARM)", () => {
  const nowSec = 1798700000;
  const warmJob = {
    job_id: "gpu-warm:own-w",
    session: "gpu-warm",
    run_id: "own-w",
    source: "colab_run",
    is_live: true,
    overall_state: "hold",
    overall_label: "完成暖保留",
    current_step: 6,
    sku_label: "T4",
    stages: [],
    tasks: [
      { role: "owner", run_id: "own-w", name: "owner-done", phase: "hold", step: 100, sync: "drive", updated_epoch: nowSec - 20 },
      { role: "parallel", run_id: "par-w", name: "still-training", phase: "running", step: 64, sync: "drive", updated_epoch: nowSec - 4 },
    ],
  };
  state.colabJobFilter = "all";
  state.colabJobSearch = "";
  renderColabLifecycle(
    {
      fleet: { running_count: 0, warm_hold_count: 1 },
      active_vms: [],
      agent_jobs: [warmJob],
      agent_jobs_all: [warmJob],
      agent_jobs_all_count: 1,
    },
    nowSec,
    "5h"
  );
  assert.match(elements.get("colab-jobs-meta").textContent, /1 个并行任务运行中 · 1 暖保留/);
});
