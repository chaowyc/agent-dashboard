import { PALETTE, state, savePrefs, actions } from "./state.js";
import {
  bindCopyButtons,
  bindInteractiveRow,
  buildSparklineSvg,
  escHtml,
  fmtAgo,
  fmtBytesCompact,
  fmtDateTimeShort,
  fmtDur,
  fmtFullDateTime,
  fmtPct,
  formatLcStepTimeText,
  provBadgeHtml,
  updatePillCounts,
} from "./utils.js";

export function lcStepIcon(status, stepNum) {
  if (status === "done") return "✓";
  if (status === "active") return "◉";
  if (status === "hold") return "⏸";
  if (status === "warn") return "!";
  if (status === "failed") return "✗";
  if (status === "aborted") return "⊘";
  if (status === "skipped") return "–";
  return String(stepNum || "");
}

export function isGpuTaskWarn(task) {
  if (!task || typeof task !== "object") return false;
  return ["error", "retry"].includes(task.sync) || ["failed", "stale", "lost"].includes(task.phase);
}

export function renderGpuTasks(tasks, nowSec) {
  if (!Array.isArray(tasks) || tasks.length < 2) return "";
  const phases = {
    running: "运行中", done: "已完成", ended: "已结束", failed: "失败", stale: "进度待确认",
    pending: "等首个快照", bootstrapping: "启动中", teardown: "收尾中", hold: "保留中", lost: "失联",
  };
  const syncLabels = { drive: "已到 Drive", local: "已到 Mac", retry: "回传重试", error: "同步告警" };
  const running = tasks.filter(t => t.phase === "running").length;
  const rows = tasks.map(t => {
    const warn = isGpuTaskWarn(t);
    const step = Number.isInteger(t.step) ? `第 ${t.step.toLocaleString("zh-CN")} 步` : "—";
    const label = t.role === "owner" ? "主任务" : "并行";
    return `<li class="gpu-task${warn ? " gpu-task-warn" : ""}">
      <div class="gpu-task-name" title="${escHtml(t.run_id)}"><span>${label}</span>${escHtml(t.name)}</div>
      <span class="gpu-task-step">${step}</span>
      <span class="gpu-task-status">${escHtml(phases[t.phase] || t.phase)} · ${escHtml(syncLabels[t.sync] || "待同步")}</span>
      <span class="gpu-task-time" title="${escHtml(fmtFullDateTime(t.updated_epoch))}">${fmtAgo(t.updated_epoch, nowSec)}</span>
    </li>`;
  });
  return `<section class="gpu-tasks"><header>同卡任务 · ${running} / ${tasks.length} 运行中</header><ul>${rows.join("")}</ul></section>`;
}

export function renderColabLifecycle(colab, nowSec, winKey = "5h") {
  const listEl = document.getElementById("colab-jobs-list");
  if (!listEl || !colab) return;

  const useAllScope = state.colabJobScope === "all" || winKey === "all";
  const rawJobs = useAllScope ? colab.agent_jobs_all || colab.agent_jobs || [] : colab.agent_jobs || [];
  const allCount = Number(colab.agent_jobs_all_count ?? (colab.agent_jobs_all || rawJobs).length);

  const isHoldOrWarn = (j) =>
    j.overall_state === "hold" ||
    Boolean(j.sync_issue) ||
    Boolean(j.process_lost) ||
    Boolean(j.keep_warm_unreleased) ||
    j.overall_state === "failed" ||
    j.overall_state === "lost" ||
    (Array.isArray(j.tasks) && j.tasks.some((t) => t.role === "parallel" && isGpuTaskWarn(t)));

  const counts = {
    all: rawJobs.length,
    live: rawJobs.filter((j) => Boolean(j.is_live)).length,
    hold: rawJobs.filter((j) => isHoldOrWarn(j)).length,
    ended: rawJobs.filter((j) => !j.is_live).length,
  };

  updatePillCounts(
    "#colab-job-filter-pills .pill",
    "jobFilter",
    {
      all: "全部任务",
      live: "进行中 / 排队",
      hold: "暖保留 / 告警",
      ended: "已结束",
    },
    counts
  );
  document.querySelectorAll("#colab-job-filter-pills .pill").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.jobFilter === state.colabJobFilter);
  });

  document.querySelectorAll("#colab-job-scope-pills .pill").forEach((btn) => {
    const s = btn.dataset.jobScope;
    btn.classList.toggle("active", s === state.colabJobScope);
    btn.textContent = s === "all" ? `全部记录 (${allCount})` : "当前窗口+进行中";
  });

  const metaEl = document.getElementById("colab-jobs-meta");
  if (metaEl) {
    const fleet = colab.fleet || {};
    const parts = [];
    if (fleet.grabbing_count) parts.push(`${fleet.grabbing_count} 抢卡排队`);
    if (fleet.bootstrapping_count) parts.push(`${fleet.bootstrapping_count} 启动中`);
    const liveJobsForTasks = (colab.agent_jobs_all || colab.agent_jobs || []).filter((j) => Boolean(j.is_live));
    const taskHolders = liveJobsForTasks.length ? liveJobsForTasks : (colab.active_vms || []);
    const parallelRunning = taskHolders.reduce(
      (count, item) => count + (item.tasks || []).filter((t) => t.role === "parallel" && t.phase === "running").length,
      0
    );
    if (fleet.running_count) {
      parts.push(
        parallelRunning
          ? `${fleet.running_count} 台运行 · ${fleet.running_count + parallelRunning} 个任务`
          : `${fleet.running_count} 实验中`
      );
    } else if (parallelRunning > 0) {
      parts.push(`${parallelRunning} 个并行任务运行中`);
    }
    if (fleet.teardown_count) parts.push(`${fleet.teardown_count} 终态收尾`);
    if (fleet.warm_hold_count) parts.push(`${fleet.warm_hold_count} 暖保留`);
    const summaryTxt = parts.length
      ? `当前: ${parts.join(" · ")}`
      : "1 申请 GPU → 2 获取&启动 → 3 中途同步 → 4 实验结束 → 5 最终同步 → 6 释放 GPU";
    metaEl.textContent = `（${summaryTxt} · 共 ${rawJobs.length}/${allCount} 条）`;
  }

  const jq = state.colabJobSearch.trim().toLowerCase();
  const filtered = rawJobs.filter((j) => {
    if (state.colabJobFilter === "live" && !j.is_live) return false;
    if (state.colabJobFilter === "hold" && !isHoldOrWarn(j)) return false;
    if (state.colabJobFilter === "ended" && j.is_live) return false;
    if (!jq) return true;
    const hay = [
      j.session,
      j.run_id,
      j.reused_from_run_id,
      j.project,
      j.sku_label,
      j.accelerator,
      j.gpu_tier,
      j.overall_label,
      j.phase,
      j.substep,
      j.effective_phase,
      j.thread_title,
      j.gdrive_path,
      j.repo_root,
      j.local_out,
      j.rclone_push_error,
      j.last_error,
      ...(j.tasks || []).flatMap(t => [t.name, t.run_id]),
      ...(j.stages || []).map((st) => `${st.label} ${st.summary}`),
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return hay.includes(jq);
  });

  if (filtered.length === 0) {
    const msg =
      !useAllScope && allCount > 0
        ? `当前时间窗口内无匹配的 Colab 任务生命周期记录（全部持久化状态共 ${allCount} 条）。`
        : "暂无可展示的 Agent Colab 生命周期记录（通过 colab-run 启动实验或 colab cli 开启 GPU 后将在此实时追踪 6 个阶段）。";
    const btns = [];
    if (!useAllScope && allCount > 0) {
      btns.push(`<button class="btn-mini lc-empty-btn" data-action="job-scope-all">查看全部记录 (${allCount})</button>`);
    }
    if (state.colabJobFilter !== "all" || jq) {
      btns.push(`<button class="btn-mini lc-empty-btn" data-action="job-reset-filter">重置筛选条件</button>`);
    }
    listEl.innerHTML = `<div class="empty-hist-box"><div>${escHtml(msg)}</div>${btns.length ? `<div class="empty-hist-actions">${btns.join("")}</div>` : ""}</div>`;
    listEl.querySelectorAll(".lc-empty-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.dataset.action === "job-scope-all") {
          state.colabJobScope = "all";
          savePrefs();
        } else {
          state.colabJobFilter = "all";
          state.colabJobSearch = "";
          const inp = document.getElementById("colab-job-search");
          if (inp) inp.value = "";
        }
        renderColabLifecycle(colab, nowSec, winKey);
      });
    });
    return;
  }

  listEl.innerHTML = filtered
    .map((j) => {
      const stCls = `state-${escHtml(j.overall_state || "ended")}`;
      const pillCls = `pill-${escHtml(j.overall_state || "ended")}`;
      const isCli = j.source === "colab_cli";
      const srcBadge = `<span class="lc-source-badge ${isCli ? "src-cli" : ""}">${isCli ? "colab-cli" : "colab-run"}</span>`;
      const isArchived = Boolean(j.is_archived_attempt);
      const attNum = Number(j.attempt || 1);
      const attBadge =
        attNum > 1 || isArchived || j.run_id
          ? `<span class="lc-attempt-tag" title="${escHtml(j.run_id ? "run_id: " + j.run_id : "历史尝试")}">#${attNum}${isArchived ? " 历史" : ""}</span>`
          : "";
      const projBadge = j.project ? `<span class="lc-proj-tag">${escHtml(j.project)}</span>` : "";
      const isExpanded = state.colabExpandedJobIds.has(j.job_id);
      const skuText = j.sku_label && j.sku_label !== "待分配" ? j.sku_label : j.gpu_tier || "待分配";
      const skuBadge = `<span class="sku-badge">${escHtml(skuText)}</span>`;
      const ccuBadge =
        Number(j.est_ccu_per_hr || 0) > 0 || Number(j.est_ccu_burned || 0) > 0
          ? `<span class="ccu-rate-badge">${Number(j.est_ccu_per_hr || 0).toFixed(2)} CCU/h · ~${Number(j.est_ccu_burned || 0).toFixed(1)} CCU</span>`
          : `<span class="region-tag">0 CCU</span>`;
      const timeTag = j.elapsed_sec > 0 ? `<span class="region-tag">耗时 ${fmtDur(j.elapsed_sec)}</span>` : "";
      const agoTag = j.updated_epoch > 0 ? `<span class="region-tag">更新于 ${fmtAgo(j.updated_epoch, nowSec)}</span>` : "";
      const threadJump = j.thread_id
        ? `<button class="thread-jump-btn" data-jump-tid="${escHtml(j.thread_id)}" data-jump-prov="${escHtml(j.thread_provider || "")}" title="跳转查看发起会话">${provBadgeHtml(j.thread_provider)}⚡ ${escHtml(j.thread_title || j.thread_id.slice(0, 6))}</button>`
        : `<span class="region-tag">未关联终端</span>`;

      const stepsHtml = (j.stages || [])
        .map((st) => {
          const sCls = `st-${escHtml(st.status || "pending")}`;
          const sEp = Number(st.started_epoch || 0);
          const eEp = Number(st.ended_epoch || 0);
          const isLiveStep =
            st.status === "active" ||
            st.status === "hold" ||
            (Boolean(j.is_live) && (st.key === "exp_finish" || st.status === "warn"));
          const tipTimes = [];
          if (sEp > 0) tipTimes.push(`起始: ${fmtFullDateTime(sEp)}`);
          if (eEp > 0) {
            tipTimes.push(`结束: ${fmtFullDateTime(eEp)}`);
          } else if (isLiveStep && sEp > 0) {
            tipTimes.push(`结束: ${st.status === "hold" ? "暖保留中" : "进行中"}`);
          }
          const tip = [st.label, st.summary, st.detail, ...tipTimes].filter(Boolean).join("\n");
          const showDur =
            st.duration_sec != null &&
            Number(st.duration_sec) >= 0 &&
            st.status !== "pending" &&
            st.status !== "skipped";
          const durHtml = showDur ? `<span class="lc-step-dur">${escHtml(fmtDur(Number(st.duration_sec)))}</span>` : "";
          const timeTxt = formatLcStepTimeText(st, j, nowSec);
          const timeHtml = timeTxt
            ? `<div class="lc-step-time">${escHtml(timeTxt)}</div>`
            : `<div class="lc-step-time is-empty">—</div>`;
          return `
            <div class="lc-step ${sCls}" title="${escHtml(tip)}">
              <div class="lc-step-top">
                <span class="lc-step-dot">${lcStepIcon(st.status, st.step)}</span>
                <span class="lc-step-title">${escHtml(st.step)}. ${escHtml(st.label)}</span>
                ${durHtml}
              </div>
              <div class="lc-step-sum">${escHtml(st.summary || "—")}</div>
              ${timeHtml}
            </div>
          `;
        })
        .join("");

      const metaParts = [];
      if (j.source === "colab_run") {
        const seqChain = `同步流水: VM#${Number(j.vm_sync_seq || 0)} → Mac#${Number(j.host_pulled_seq || 0)} → Drive#${Number(j.gdrive_synced_seq || 0)}`;
        const filesPart =
          Number(j.synced_files || 0) > 0
            ? ` · ${Number(j.synced_files)}文件${j.synced_bytes_label ? " (" + j.synced_bytes_label + ")" : ""}`
            : "";
        metaParts.push(`<span class="lc-chain-tag">${escHtml(seqChain + filesPart)}</span>`);
      }
      if (j.gdrive_path) {
        metaParts.push(`<span class="lc-chain-tag" title="Google Drive 目标路径">☁️ ${escHtml(j.gdrive_path)}</span>`);
      }
      if (j.last_gdrive_sync_local) {
        metaParts.push(`<span>推送时间: ${escHtml(j.last_gdrive_sync_local)}</span>`);
      }
      if (
        Array.isArray(j.last_grab_results) &&
        j.last_grab_results.length > 0 &&
        (j.overall_state === "grabbing" || j.phase === "ALLOCATION_FAILED")
      ) {
        const fails = j.last_grab_results
          .slice(0, 4)
          .map((g) => `<span class="lc-grab-fail-pill">${escHtml(g.candidate)}:${escHtml(g.code)}</span>`)
          .join(" ");
        const moreTag =
          j.last_grab_results.length > 4
            ? ` <span style="color:var(--text-dim)">+${j.last_grab_results.length - 4}</span>`
            : "";
        metaParts.push(fails + moreTag);
      }
      if (j.stage_text && (j.is_live || j.overall_state === "teardown")) {
        metaParts.push(`<span style="color:var(--accent)">▶ ${escHtml(j.stage_text)}</span>`);
      }
      if (j.rclone_push_error) {
        metaParts.push(`<span style="color:var(--amber)">rclone 推送错误: ${escHtml(j.rclone_push_error)}</span>`);
      }
      if (j.last_error) {
        metaParts.push(`<span style="color:var(--red)">错误: ${escHtml(j.last_error)}</span>`);
      }
      if (Array.isArray(j.missing_expected_files) && j.missing_expected_files.length > 0) {
        metaParts.push(`<span style="color:var(--amber)">缺失预期文件: ${escHtml(j.missing_expected_files.join(", "))}</span>`);
      }

      const actBtns = [];
      if (j.session && j.session !== "?") {
        if (j.source === "colab_run") {
          actBtns.push(`<button class="btn-xs colab-copy-btn" data-copy="colab-run status -s ${escHtml(j.session)}" title="复制 colab-run status 命令">status</button>`);
          if (!isArchived && (j.vm_present || j.sync_mode === "host_rclone_bridge")) {
            actBtns.push(`<button class="btn-xs colab-copy-btn" data-copy="colab-run pull -s ${escHtml(j.session)}" title="复制产物拉取并推送 Drive 命令">pull</button>`);
          }
          if (!isArchived && (j.vm_present || j.overall_state === "hold" || j.keep_warm_unreleased)) {
            actBtns.push(`<button class="btn-xs colab-copy-btn" data-copy="colab-run stop -s ${escHtml(j.session)}" title="复制释放 GPU VM 命令（不会自动执行）">stop 命令</button>`);
          }
        } else {
          actBtns.push(`<button class="btn-xs colab-copy-btn" data-copy="colab status -s ${escHtml(j.session)}" title="复制 status 命令">status</button>`);
          actBtns.push(`<button class="btn-xs colab-copy-btn" data-copy="colab stop -s ${escHtml(j.session)}" title="复制释放 VM 命令">stop 命令</button>`);
        }
      }

      let drawerHtml = "";
      if (isExpanded) {
        let warmHintHtml = "";
        if (j.overall_state === "hold" && j.is_live && j.source === "colab_run") {
          const reuseCmd = `colab-run run -s ${j.session}${j.repo_root ? " --repo " + j.repo_root : ""}${j.gdrive_path ? " --gdrive-out " + j.gdrive_path : ""} -- ...`;
          if (j.keep_warm_unreleased) {
            warmHintHtml = `
              <div class="lc-warm-hint">
                <span>⏳ <strong>--keep-warm 保留中</strong>：实验已结束但卡仍在线计费，确认无需复跑后执行 <code>colab-run stop -s ${escHtml(j.session)}</code>。</span>
                <button class="btn-xs colab-copy-btn" data-copy="colab-run stop -s ${escHtml(j.session)}">复制 stop 命令</button>
              </div>
            `;
          } else {
            const remTxt = j.reaper_remaining_sec != null ? `约 ${fmtDur(j.reaper_remaining_sec)} 后自动释放` : "10m 自动回收保护中";
            warmHintHtml = `
              <div class="lc-warm-hint">
                <span>⚡ <strong>0s 暖会话直接复用（${escHtml(remTxt)}）</strong>：修正脚本后直接同 <code>-s ${escHtml(j.session)}</code> 重跑即可免排队抢卡。</span>
                <div class="vm-actions-group">
                  <button class="btn-xs colab-copy-btn" data-copy="${escHtml(reuseCmd)}">复制复跑命令</button>
                  <button class="btn-xs colab-copy-btn" data-copy="colab-run stop -s ${escHtml(j.session)}">立即释放</button>
                </div>
              </div>
            `;
          }
        }

        const kvRows = [];
        const pushKv = (k, v) => {
          if (v !== undefined && v !== null && String(v) !== "") {
            kvRows.push(`<span class="lc-kv-k">${escHtml(k)}</span><span class="lc-kv-v">${escHtml(String(v))}</span>`);
          }
        };
        pushKv("Run ID", j.run_id || (isArchived ? "历史无 run_id" : "legacy (<session>.json)"));
        if (j.reused_from_run_id) pushKv("暖复用源", j.reused_from_run_id);
        pushKv("Substep", j.substep || j.effective_phase);
        if (j.endpoint) pushKv("Endpoint", j.endpoint);
        if (j.grab_candidate) {
          pushKv("候选卡 / 代理", `${j.grab_candidate} (${j.us_proxy_active ? "US SOCKS5 10808" : "直连"})`);
        }
        if (j.repo_root) pushKv("Repo 路径", j.repo_root);
        if (j.local_out) pushKv("本地产物", j.local_out);
        if (j.gdrive_path) pushKv("Drive 路径", j.gdrive_path);
        if (Array.isArray(j.gdrive_inputs_requested) && j.gdrive_inputs_requested.length > 0) {
          pushKv("预拉取输入", j.gdrive_inputs_requested.join(", "));
        }
        if (Number(j.upload_total_bytes || 0) > 0) {
          pushKv("上传大小", fmtBytesCompact(j.upload_total_bytes));
        }
        if (Array.isArray(j.expected_files) && j.expected_files.length > 0) {
          pushKv("预期产出", j.expected_files.join(", "));
        }
        if (Array.isArray(j.missing_expected_files) && j.missing_expected_files.length > 0) {
          pushKv("缺失产出", j.missing_expected_files.join(", "));
        }
        if (j.rclone_push_error) pushKv("rclone 错误", j.rclone_push_error);
        if (j.log_file) pushKv("Runner 日志", j.log_file);

        const fullGrabHtml =
          Array.isArray(j.last_grab_results) && j.last_grab_results.length > 0
            ? `<div style="margin-top:4px;">
                <div style="font-size:10.5px;color:var(--text-dim);margin-bottom:4px;">抢卡候选响应记录 (${j.last_grab_results.length} 条)：</div>
                <div class="lc-grab-grid">${j.last_grab_results
                  .map(
                    (g) =>
                      `<span class="lc-grab-fail-pill">${escHtml(g.candidate)}:${escHtml(g.code)}${Number(g.elapsed_sec || 0) > 0 ? " (" + Number(g.elapsed_sec).toFixed(1) + "s)" : ""}</span>`
                  )
                  .join("")}</div>
              </div>`
            : "";

        const drawerBtns = [];
        if (j.log_file) {
          drawerBtns.push(`<button class="btn-xs colab-copy-btn" data-copy="tail -n 60 ${escHtml(j.log_file)}">tail -n 60</button>`);
        }
        if (j.local_out) {
          drawerBtns.push(`<button class="btn-xs colab-copy-btn" data-copy="open ${escHtml(j.local_out)}">open 产物</button>`);
        }

        const logLines = Array.isArray(j.log_tail) ? j.log_tail : [];
        const logBoxHtml =
          logLines.length > 0
            ? `<pre class="lc-log-tail">${escHtml(logLines.join("\n"))}</pre>`
            : `<div style="font-size:11px;color:var(--text-dim);padding:6px 0;">${j.log_file ? "暂无匹配的近期日志片段（或该 run_id 已滚出末尾 16 KiB 缓存，可用 tail 命令查看完整历史）。" : "未记录 runner 日志路径。"}</div>`;

        drawerHtml = `
          <div class="lc-detail-drawer">
            ${warmHintHtml}
            <div class="lc-drawer-grid">
              <div class="lc-drawer-box">
                <h4><span>路径、同步与环境溯源</span>${drawerBtns.length ? `<span class="vm-actions-group">${drawerBtns.join("")}</span>` : ""}</h4>
                <div class="lc-kv-grid">${kvRows.join("")}</div>
                ${fullGrabHtml}
              </div>
              <div class="lc-drawer-box">
                <h4><span>Runner 末尾关键日志（已自动脱敏）</span><span style="font-weight:400;color:var(--text-dim)">${logLines.length} 行</span></h4>
                ${logBoxHtml}
              </div>
            </div>
          </div>
        `;
      }

      return `
        <div class="lifecycle-job-card ${stCls}">
          <div class="lifecycle-job-head" tabindex="0" role="button" aria-expanded="${isExpanded ? "true" : "false"}" data-job-id="${escHtml(j.job_id)}" title="点击展开/收起路径、抢卡历史与脱敏末尾日志">
            <div class="lifecycle-job-ident">
              <span class="lc-caret">${isExpanded ? "▾" : "▸"}</span>
              <span class="status-dot ${j.is_live ? "active" : "idle"}" style="margin-top:0"></span>
              <span class="vm-name">${escHtml(j.session)}</span>
              ${attBadge}
              ${srcBadge}
              ${projBadge}
              ${skuBadge}
              ${ccuBadge}
              ${timeTag}
              ${agoTag}
            </div>
            <div class="lifecycle-job-right">
              <span class="lc-status-pill ${pillCls}">[${Number(j.current_step || 1)}/6] ${escHtml(j.overall_label || j.phase)}</span>
              ${threadJump}
            </div>
          </div>
          <div class="lifecycle-stepper">${stepsHtml}</div>
          ${renderGpuTasks(j.tasks, nowSec)}
          <div class="lifecycle-meta-bar">
            <div class="lifecycle-meta-left">${metaParts.join("") || "<span>—</span>"}</div>
            ${actBtns.length ? `<div class="vm-actions-group">${actBtns.join("")}</div>` : ""}
          </div>
          ${drawerHtml}
        </div>
      `;
    })
    .join("");

  listEl.querySelectorAll(".lifecycle-job-head").forEach((head) => {
    bindInteractiveRow(head, () => {
      const jid = head.dataset.jobId;
      if (!jid) return;
      if (state.colabExpandedJobIds.has(jid)) state.colabExpandedJobIds.delete(jid);
      else state.colabExpandedJobIds.add(jid);
      renderColabLifecycle(colab, nowSec, winKey);
    });
  });

  bindCopyButtons(listEl, ".colab-copy-btn");

  listEl.querySelectorAll(".thread-jump-btn").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      actions.jumpToThreadOnTokenPage(btn.dataset.jumpTid, btn.dataset.jumpProv || "");
    });
  });
}

export function formatRunPhaseHtml(h) {
  const phase = String(h.run_phase || "");
  if (!phase) return "";
  const pUp = phase.toUpperCase();
  const cls = pUp.includes("SUCCEED") || pUp === "DONE" ? "phase-ok" : pUp.includes("FAIL") || pUp.includes("ERR") ? "phase-fail" : "phase-stop";
  const errTip = h.run_error ? ` · ${h.run_error}` : "";
  const exitNote = h.exit_code != null ? ` (exit=${h.exit_code})` : "";
  const tip = `colab-run 实验结果: ${phase}${exitNote}${errTip}`;
  return `<span class="run-phase-badge ${cls}" title="${escHtml(tip)}">${escHtml(phase)}</span>`;
}

export function renderColabHistoryTable(colab, nowSec, winKey = "5h") {
  const histBody = document.getElementById("colab-history-tbody");
  const useAllScope = state.colabHistScope === "all" || winKey === "all";
  const rawHist = useAllScope ? colab.history_all || colab.history || [] : colab.history || [];
  const totalHistCount = Number(
    useAllScope ? colab.history_all_count ?? rawHist.length : colab.history_total_count ?? rawHist.length
  );
  const allCount = Number(colab.history_all_count ?? (colab.history_all || rawHist).length);
  const latestEnded = Number(colab.latest_history_ended_epoch || 0);
  const zeroCount = rawHist.filter((h) => Number(h.duration_sec || 0) === 0).length;
  const scopeRows = state.colabHideZero ? rawHist.filter((h) => Number(h.duration_sec || 0) > 0) : rawHist;

  const counts = {
    all: scopeRows.length,
    subscription: scopeRows.filter((h) => h.thread_provider === "subscription").length,
    vertex: scopeRows.filter((h) => h.thread_provider === "vertex").length,
    aistudio: scopeRows.filter((h) => h.thread_provider === "aistudio").length,
    codex: scopeRows.filter((h) => h.thread_provider === "codex").length,
    deepseek: scopeRows.filter((h) => h.thread_provider === "deepseek").length,
  };

  updatePillCounts(
    "#colab-hist-filter-pills .pill",
    "colabFilter",
    {
      all: "全部会话",
      subscription: "订阅通道终端",
      vertex: "Vertex AI 终端",
      aistudio: "AI Studio 终端",
      codex: "Codex 终端",
      deepseek: "DeepSeek 终端",
    },
    counts
  );

  document.querySelectorAll("#colab-hist-scope-pills .pill").forEach((btn) => {
    const s = btn.dataset.histScope;
    btn.classList.toggle("active", s === state.colabHistScope);
    btn.textContent = s === "all" ? `全部历史 (${allCount})` : "仅当前窗口";
  });
  const zeroBtn = document.getElementById("btn-colab-hide-zero");
  if (zeroBtn) {
    zeroBtn.classList.toggle("active", state.colabHideZero);
    zeroBtn.textContent = zeroCount > 0 ? `隐藏 0s 重建 (${zeroCount})` : "隐藏 0s 重建";
  }

  const metaEl = document.getElementById("colab-hist-meta");
  if (metaEl) {
    const truncNote = totalHistCount > rawHist.length ? ` · 仅展示最新 ${rawHist.length}/${totalHistCount} 条` : "";
    const scopeLbl = useAllScope ? "全部历史" : "窗口内";
    const hideNote = state.colabHideZero && zeroCount > 0 ? ` · 已过滤 ${zeroCount} 条 0s` : "";
    metaEl.textContent = `（五渠道 CCU · ${scopeLbl} ${scopeRows.length} 条${hideNote}${truncNote}）`;
  }

  const hq = state.colabHistSearch.trim().toLowerCase();
  const filtered = scopeRows.filter((h) => {
    if (state.colabHistFilter !== "all" && h.thread_provider !== state.colabHistFilter) return false;
    if (!hq) return true;
    const provWord =
      h.thread_provider === "subscription"
        ? "订阅 subscription"
        : h.thread_provider === "vertex"
        ? "vertex adc"
        : h.thread_provider === "aistudio"
        ? "ai studio gemini_api_key aistudio"
        : h.thread_provider || "";
    const hay = `${h.name} ${h.thread_title || ""} ${h.accelerator} ${h.shape} ${h.reason} ${h.run_phase || ""} ${provWord}`.toLowerCase();
    return hay.includes(hq);
  });

  if (filtered.length === 0) {
    const winLabel = { "1h": "1小时", "5h": "5小时", "24h": "24小时", "7d": "7天", all: "全部" }[winKey] || winKey;
    const msg =
      !useAllScope && allCount > 0
        ? `当前「${winLabel}」时间窗口内无已结束的 Colab 会话（全库共 ${allCount} 条记录，最近结束于 ${latestEnded > 0 ? fmtAgo(latestEnded, nowSec) : "更早"}）。`
        : zeroCount > 0 && state.colabHideZero
        ? `当前仅剩 ${zeroCount} 条耗时 0s 的重建记录被过滤。`
        : "当前筛选条件内无已结束的 Colab 会话记录。";
    const btns = [];
    if (!useAllScope && allCount > 0) {
      btns.push(`<button class="btn-mini empty-hist-btn" data-action="scope-all">查看全部历史 (${allCount})</button>`);
      btns.push(`<button class="btn-mini empty-hist-btn" data-action="win-24h">切换窗口至 24小时</button>`);
      btns.push(`<button class="btn-mini empty-hist-btn" data-action="win-all">切换全局至 全部</button>`);
    }
    if (state.colabHideZero && zeroCount > 0) {
      btns.push(`<button class="btn-mini empty-hist-btn" data-action="show-zero">显示 0s 重建记录 (${zeroCount})</button>`);
    }
    if (state.colabHistFilter !== "all" || hq) {
      btns.push(`<button class="btn-mini empty-hist-btn" data-action="reset-filter">重置筛选条件</button>`);
    }
    histBody.innerHTML = `<tr><td colspan="9"><div class="empty-hist-box"><div>${escHtml(msg)}</div>${btns.length ? `<div class="empty-hist-actions">${btns.join("")}</div>` : ""}</div></td></tr>`;
    histBody.querySelectorAll(".empty-hist-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const act = btn.dataset.action;
        if (act === "scope-all") {
          state.colabHistScope = "all";
          savePrefs();
          renderColabHistoryTable(colab, nowSec, winKey);
        } else if (act === "show-zero") {
          state.colabHideZero = false;
          savePrefs();
          renderColabHistoryTable(colab, nowSec, winKey);
        } else if (act === "reset-filter") {
          state.colabHistFilter = "all";
          state.colabHistSearch = "";
          document.getElementById("colab-hist-search").value = "";
          document.querySelectorAll("#colab-hist-filter-pills .pill").forEach((p) => {
            p.classList.toggle("active", p.dataset.colabFilter === "all");
          });
          renderColabHistoryTable(colab, nowSec, winKey);
        } else if (act === "win-24h" || act === "win-all") {
          state.window = act === "win-24h" ? "24h" : "all";
          savePrefs();
          actions.syncControlsFromPrefs();
          actions.fetchStats(false);
        }
      });
    });
    return;
  }

  histBody.innerHTML = filtered
    .map((h) => {
      const rateSrcNote = h.rate_source === "observed" ? " (实测单价)" : "";
      const syncPart = Number(h.synced_files || 0) > 0 ? `<span style="color:var(--green)"> · ↓${Number(h.synced_files)} 同步</span>` : "";
      let histDriveCell = `<span style="color:var(--text-dim);font-size:12px;">未记录挂载</span>`;
      if (h.sync_mode === "host_rclone_bridge") {
        const gSeq = Number(h.gdrive_synced_seq || 0);
        const sFiles = Number(h.synced_files || 0);
        const gTip = h.gdrive_path ? `目标: ${h.gdrive_path}` : "Mac rclone bridge";
        if (h.gdrive_synced === false) {
          histDriveCell = `<span class="drive-tag rclone-warn" title="${escHtml(gTip)}">rclone 未完成</span>`;
        } else if (h.gdrive_synced === true || gSeq > 0 || sFiles > 0) {
          histDriveCell = `<span class="drive-tag rclone-ok" title="${escHtml(gTip)}">rclone→Drive${gSeq > 0 ? ` #${gSeq}` : ""}${sFiles > 0 ? ` (${sFiles}文件)` : ""}</span>`;
        } else {
          histDriveCell = `<span class="drive-tag rclone-wait" title="${escHtml(gTip)}">rclone 无产物</span>`;
        }
      } else if (h.rclone_pulled) {
        histDriveCell = `<span class="drive-tag rclone-ok">rclone 已拉取</span>`;
      } else if (h.drive_mounted) {
        histDriveCell = `<span class="drive-tag mounted">Google Drive 已挂载</span>`;
      }
      return `
      <tr>
        <td><strong class="mono-val">${escHtml(h.name)}</strong></td>
        <td>
          ${
            h.thread_id
              ? `<button class="thread-jump-btn hist-jump-btn" data-jump-tid="${escHtml(h.thread_id)}" data-jump-prov="${escHtml(h.thread_provider || "")}">${provBadgeHtml(h.thread_provider)}⚡ ${escHtml(h.thread_title || h.thread_id.slice(0, 6))}</button>`
              : `<span style="color:var(--text-dim)">—</span>`
          }
        </td>
        <td class="mono-val">${escHtml(h.accelerator)} (${escHtml(h.shape)})</td>
        <td class="num mono-val">${h.duration_sec > 0 ? fmtDur(h.duration_sec) : "—"}</td>
        <td class="num">
          <div class="mono-val" style="color:#c084fc">${h.est_ccu_burned > 0 ? `~${Number(h.est_ccu_burned).toFixed(1)} CCU` : "—"}</div>
          ${h.est_ccu_per_hr != null ? `<div class="cell-sub" title="${escHtml(rateSrcNote)}">${Number(h.est_ccu_per_hr).toFixed(2)} CCU/h</div>` : ""}
        </td>
        <td class="num mono-val">${h.exec_count} 次 / ${h.file_ops} 文件${syncPart}</td>
        <td>${histDriveCell}</td>
        <td class="mono-val" style="color:var(--text-muted)">${escHtml(h.reason)}${formatRunPhaseHtml(h)}</td>
        <td class="num mono-val" style="color:var(--text-muted)">${fmtAgo(h.ended_epoch, nowSec)}</td>
      </tr>`;
    })
    .join("");

  histBody.querySelectorAll(".hist-jump-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      actions.jumpToThreadOnTokenPage(btn.dataset.jumpTid, btn.dataset.jumpProv || "");
    });
  });
}

export function renderCcuTimeline(tl, winKey) {
  const wrap = document.getElementById("ccu-timeline-chart");
  const legEl = document.getElementById("ccu-timeline-legend");
  const buckets = tl.buckets || [];
  const series = [...(tl.series || []), { id: "__other__", title: "其他会话" }];
  const colorMap = {};
  series.forEach((s, idx) => {
    colorMap[s.id] = PALETTE[idx % PALETTE.length];
  });

  legEl.innerHTML = series
    .filter((s) => buckets.some((b) => b.by_owner && b.by_owner[s.id] > 0))
    .map(
      (s) => `
      <span class="legend-item">
        <span class="legend-swatch" style="background:${colorMap[s.id]}"></span>
        ${escHtml(s.title.length > 16 ? s.title.slice(0, 15) + "…" : s.title)}
      </span>`
    )
    .join("");

  const W = Math.max(480, wrap.clientWidth || 680);
  const H = 220;
  const padL = 48;
  const padR = 12;
  const padT = 10;
  const padB = 28;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const maxVal = Math.max(0.1, ...buckets.map((b) => Number(b.ccu || 0)));
  const n = Math.max(1, buckets.length);
  const stepW = plotW / n;
  const barW = Math.max(4, stepW * 0.72);

  let gridSvg = "";
  for (let g = 0; g <= 3; g++) {
    const frac = g / 3;
    const y = padT + plotH * (1 - frac);
    const val = maxVal * frac;
    gridSvg += `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="rgba(255,255,255,0.06)" />
      <text x="${padL - 6}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#5d6d87" font-size="10.5" font-family="monospace">${val.toFixed(1)}</text>
    `;
  }

  let barsSvg = "";
  let xLabelsSvg = "";
  const labelStride = Math.max(1, Math.ceil(n / 6));

  buckets.forEach((b, i) => {
    const x = padL + i * stepW + (stepW - barW) / 2;
    const totalCcu = Number(b.ccu || 0);
    if (totalCcu > 0 && b.by_owner) {
      let yCursor = padT + plotH;
      series.forEach((s) => {
        const v = Number(b.by_owner[s.id] || 0);
        if (v <= 0) return;
        const h = (v / maxVal) * plotH;
        yCursor -= h;
        barsSvg += `<rect x="${x.toFixed(1)}" y="${yCursor.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1, h).toFixed(1)}" fill="${colorMap[s.id]}" rx="1.5" />`;
      });
    }
    barsSvg += `<rect class="ccu-hit" data-idx="${i}" x="${(padL + i * stepW).toFixed(1)}" y="${padT}" width="${stepW.toFixed(1)}" height="${plotH}" fill="transparent" />`;

    if (i % labelStride === 0 || i === n - 1) {
      const dObj = new Date(b.ts * 1000);
      const lbl =
        winKey === "7d" || winKey === "all"
          ? `${dObj.getMonth() + 1}/${dObj.getDate()} ${String(dObj.getHours()).padStart(2, "0")}:00`
          : `${String(dObj.getHours()).padStart(2, "0")}:${String(dObj.getMinutes()).padStart(2, "0")}`;
      xLabelsSvg += `<text x="${(x + barW / 2).toFixed(1)}" y="${H - 8}" text-anchor="middle" fill="#5d6d87" font-size="10.5" font-family="monospace">${lbl}</text>`;
    }
  });

  wrap.innerHTML = `<svg width="100%" height="${H}" viewBox="0 0 ${W} ${H}">${gridSvg}${barsSvg}${xLabelsSvg}</svg>`;

  const tip = document.getElementById("chart-tooltip");
  wrap.querySelectorAll(".ccu-hit").forEach((el) => {
    el.addEventListener("mousemove", (ev) => {
      const b = buckets[Number(el.dataset.idx)];
      if (!b) return;
      const tStart = new Date(b.ts * 1000).toLocaleString("zh-CN", {
        month: "numeric",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      });
      const rows = series
        .filter((s) => b.by_owner && b.by_owner[s.id] > 0)
        .sort((a, c) => (b.by_owner[c.id] || 0) - (b.by_owner[a.id] || 0))
        .map(
          (s) =>
            `<div style="display:flex;justify-content:space-between;gap:12px;margin-top:2px;">
              <span style="color:${colorMap[s.id]}">● ${escHtml(s.title)}</span>
              <span style="font-family:monospace">${Number(b.by_owner[s.id]).toFixed(2)} CCU</span>
            </div>`
        )
        .join("");
      tip.innerHTML = `
        <div style="font-weight:600;margin-bottom:3px;">${tStart}</div>
        <div style="color:var(--text-muted);font-size:11px;margin-bottom:3px;">时间片合计消耗: <b>${Number(b.ccu || 0).toFixed(2)} CCU</b></div>
        ${rows}
      `;
      tip.hidden = false;
      tip.style.left = Math.min(window.innerWidth - 240, ev.clientX + 14) + "px";
      tip.style.top = Math.max(12, ev.clientY - 20) + "px";
    });
    el.addEventListener("mouseleave", () => {
      tip.hidden = true;
    });
  });
}

export function renderCcuBreakdown(byThread, bySku, byProvider = null) {
  const el = document.getElementById("ccu-breakdown-list");
  const rows = [];
  byThread.forEach((t, idx) => {
    const color = PALETTE[idx % PALETTE.length];
    const liveStr = t.burn_rate_hourly > 0 ? ` · 🔥 ${Number(t.burn_rate_hourly).toFixed(2)} CCU/h` : "";
    const tagHtml = provBadgeHtml(t.provider) || `<span class="pool-tag pool-colab">终端</span>`;
    const nameHtml = t.thread_id
      ? `<button class="ccu-jump-btn" data-jump-tid="${escHtml(t.thread_id)}" data-jump-prov="${escHtml(t.provider || "")}" title="跳转查看该终端 Token 明细">${escHtml(t.title)}</button>`
      : escHtml(t.title);
    rows.push(`
      <div class="model-row">
        <div class="model-row-top">
          <span class="model-name">${tagHtml} ${nameHtml}</span>
          <span class="model-stats">${fmtPct(t.share, 1)} · ${t.win_ccu.toFixed(1)} CCU (${t.win_hours.toFixed(1)}卡时)${escHtml(liveStr)}</span>
        </div>
        <div class="model-bar-track">
          <div class="model-bar-fill" style="width:${Math.max(2, t.share * 100).toFixed(1)}%;background:${color}"></div>
        </div>
      </div>
    `);
  });
  if (byProvider) {
    const parts = [];
    for (const [key, label] of Object.entries({subscription: "订阅通道", vertex: "Vertex AI", aistudio: "AI Studio", codex: "Codex", deepseek: "DeepSeek", unattributed: "未归因"})) {
      const usage = byProvider[key];
      if (usage && (usage.win_ccu > 0 || usage.active_gpus > 0)) {
        parts.push(`${label}: ${(usage.win_ccu || 0).toFixed(1)} CCU (${fmtPct(usage.share || 0, 0)})`);
      }
    }
    if (parts.length > 0) {
      rows.push(
        `<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--border-subtle);font-size:11.5px;font-family:var(--font-mono);color:var(--text-muted);">按通道汇总: ${parts.join("  ·  ")}</div>`
      );
    }
  }
  if (bySku.length > 0) {
    const skuLine = bySku
      .map((s) => {
        const ratePart = s.burn_rate_hourly > 0 ? ` [${Number(s.burn_rate_hourly).toFixed(2)} CCU/h]` : "";
        return `${escHtml(s.sku)}: ${s.win_ccu.toFixed(1)} CCU (${fmtPct(s.share, 0)})${ratePart}`;
      })
      .join("  ·  ");
    rows.push(
      `<div style="margin-top:6px;padding-top:6px;border-top:1px solid var(--border-subtle);font-size:11.5px;font-family:var(--font-mono);color:var(--text-muted);">按卡型汇总: ${skuLine}</div>`
    );
  }
  el.innerHTML = rows.join("") || `<div style="color:var(--text-muted);padding:16px 0;">当前时间窗口暂无 CCU 消耗</div>`;

  el.querySelectorAll(".ccu-jump-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      actions.jumpToThreadOnTokenPage(btn.dataset.jumpTid, btn.dataset.jumpProv || "");
    });
  });
}

export function renderColab(colab, nowSec, winKey = "5h") {
  if (!colab) return;

  const tunEl = document.getElementById("colab-tunnel-pill");
  if (colab.us_tunnel_online) {
    tunEl.className = "tunnel-pill online";
    tunEl.textContent = "🟢 US 10808 隧道在线";
    tunEl.title = "本地 SSH SOCKS5 127.0.0.1:10808 已连接，colab new 可直通美区 GPU 池";
  } else {
    tunEl.className = "tunnel-pill";
    tunEl.textContent = "⚪ US 10808 隧道未开启";
    tunEl.title = "美区 SOCKS5 隧道未运行（仅在 colab new 申请新实例时需要）";
  }

  const ccu = colab.ccu || {};
  const fleet = colab.fleet || {};
  const vms = colab.active_vms || [];

  const slotsEl = document.getElementById("colab-slots-pill");
  if (slotsEl) {
    const slotsUsed = Number(fleet.slots_used ?? vms.length ?? 0);
    const slotsLim = Number(fleet.slots_limit || 5);
    const a100HmUsed = Number(fleet.a100_hm_used || 0);
    const a100HmLim = Number(fleet.a100_hm_limit || 2);
    slotsEl.className =
      "tunnel-pill" +
      (slotsUsed >= slotsLim ? " full" : slotsUsed >= slotsLim - 1 || a100HmUsed >= a100HmLim ? " warn" : slotsUsed > 0 ? " online" : "");
    slotsEl.textContent =
      a100HmUsed > 0 ? `并发槽位 ${slotsUsed}/${slotsLim} · A100-hm ${a100HmUsed}/${a100HmLim}` : `并发槽位 ${slotsUsed}/${slotsLim}`;
    slotsEl.title = `当前在线 Colab 实例 ${slotsUsed}/${slotsLim}（账户总上限 5 并发）；A100 High-RAM (80GB) ${a100HmUsed}/${a100HmLim}`;
  }

  const entitleEl = document.getElementById("colab-entitle-note");
  entitleEl.textContent = ccu.eligible_gpus && ccu.eligible_gpus.length > 0 ? `已授权 GPU: ${ccu.eligible_gpus.join(" / ")}` : "";

  const metaEl = document.getElementById("colab-meta");
  if (colab.fetching) {
    metaEl.textContent = "正在后台同步 Colab CCU 与 nvidia-smi 遥测…";
  } else if (colab.fetched_at) {
    metaEl.textContent = `云端遥测同步于 ${fmtAgo(colab.fetched_at, nowSec)}`;
  } else if (colab.error) {
    metaEl.textContent = `提示: ${colab.error}`;
  } else {
    metaEl.textContent = "仅本地状态";
  }

  const balEl = document.getElementById("colab-ccu-bal");
  if (ccu.balance != null) {
    const sparkSpan = Number(ccu.balance_sparkline_span_sec || 0);
    const sparkStart = ccu.balance_start != null ? Number(ccu.balance_start).toFixed(2) : null;
    const sparkTip =
      sparkSpan > 0 && sparkStart != null
        ? `近 ${fmtDur(sparkSpan)} 余额趋势：${sparkStart} → ${Number(ccu.balance).toFixed(2)} CCU`
        : "实时 CCU 余额变化曲线";
    balEl.innerHTML = `${Number(ccu.balance).toFixed(2)}<span title="${escHtml(sparkTip)}">${buildSparklineSvg(ccu.balance_sparkline, 56, 16)}</span>`;
  } else {
    balEl.textContent = "—";
  }
  const obsBurn = Number(ccu.observed_burned_ccu || 0);
  const obsSpan = Number(ccu.observed_span_sec || 0);
  document.getElementById("colab-ccu-obs").textContent =
    obsBurn > 0.01 ? `近 ${obsSpan > 0 ? fmtDur(obsSpan) + " " : ""}账单实扣 Δ -${obsBurn.toFixed(2)} CCU` : "持续采样记录真实 CCU 扣减曲线";

  const rate = Number(ccu.burn_rate_hourly || 0);
  document.getElementById("colab-ccu-rate").textContent = `${rate.toFixed(2)} CCU/h`;
  const skuParts = Object.entries(fleet.sku_breakdown || {}).map(([k, cnt]) => `${cnt}× ${k}`);
  document.getElementById("colab-ccu-daily").textContent =
    skuParts.length > 0
      ? `${skuParts.join(" · ")} (日折算 ~${Number(ccu.daily_projected_ccu || 0).toFixed(0)} CCU)`
      : "当前 0 台计费实例运行";

  const rh = ccu.runway_hours != null ? Number(ccu.runway_hours) : null;
  const runwayValEl = document.getElementById("colab-ccu-runway-val");
  if (rh != null && rate > 0) {
    runwayValEl.textContent = `${rh.toFixed(1)} 小时`;
    runwayValEl.style.color = rh < 8 ? "var(--red)" : rh < 20 ? "var(--amber)" : "var(--text)";
    document.getElementById("colab-ccu-runway-sub").textContent =
      rh >= 24 ? `约 ${Math.floor(rh / 24)}天 ${Math.round(rh % 24)}小时 后耗尽` : "按当前在线实例燃烧速率推算";
  } else {
    runwayValEl.textContent = vms.length === 0 ? "∞" : "—";
    runwayValEl.style.color = "var(--text)";
    document.getElementById("colab-ccu-runway-sub").textContent = vms.length === 0 ? "0 CCU/h 消耗中" : "等待云端算力余额返回…";
  }

  const winTitleMap = { "1h": "1小时", "5h": "5小时", "24h": "24小时", "7d": "7天", all: "全部" };
  document.getElementById("colab-win-ccu-label").textContent = `${winTitleMap[winKey] || winKey}窗口已耗 CCU`;
  const winUsed = Number(ccu.win_used_ccu || 0);
  document.getElementById("colab-win-ccu").textContent = `${winUsed.toFixed(2)} CCU`;
  document.getElementById("colab-win-ccu-sub").textContent =
    `在跑 ${Number(ccu.win_active_ccu || 0).toFixed(1)} + 已结束 ${Number(ccu.win_hist_ccu || 0).toFixed(1)} · 累计 ${Number(ccu.all_used_ccu || 0).toFixed(1)} CCU`;

  const hwVms = vms.filter((v) => Number(v.vram_total_mib || 0) > 0);
  const busyCount = vms.filter((v) => v.kernel_state === "busy").length;
  if (fleet.vram_total_mib > 0) {
    const usedG = (fleet.vram_used_mib / 1024).toFixed(1);
    const totG = (fleet.vram_total_mib / 1024).toFixed(1);
    const pct = ((fleet.vram_used_mib / fleet.vram_total_mib) * 100).toFixed(0);
    const sampleNote = hwVms.length > 0 && hwVms.length < vms.length ? `（已采样 ${hwVms.length}/${vms.length} 台）` : "";
    document.getElementById("colab-vram-sum").textContent = `${usedG} / ${totG} GB`;
    document.getElementById("colab-gpu-util-avg").textContent =
      `显存占用 ${pct}%` +
      (fleet.avg_gpu_util_pct != null ? ` · 平均算力利用率 ${fleet.avg_gpu_util_pct.toFixed(0)}%` : "") +
      sampleNote;
  } else {
    document.getElementById("colab-vram-sum").textContent = busyCount > 0 ? "运行中 (采样…)" : vms.length > 0 ? "采样中…" : "0 GB";
    document.getElementById("colab-gpu-util-avg").textContent =
      busyCount > 0 ? `检测到 ${busyCount}/${vms.length} 台 Kernel BUSY · 等待遥测返回` : vms.length > 0 ? "等待 nvidia-smi 遥测返回" : "暂无在线显卡";
  }

  document.getElementById("colab-active-sub").textContent =
    `（当前 ${vms.length} 台在线实例 · 并发采集 nvidia-smi / Terminal PTY / colab-run 心跳 / 保活连接）`;

  renderColabLifecycle(colab, nowSec, winKey);

  const vmsGrid = document.getElementById("colab-vms-grid");
  const openProgress = new Set(Array.from(vmsGrid.querySelectorAll("details.vm-stage[open]"), el => el.dataset.progressKey));
  const focusedProgress = document.activeElement?.closest(".vm-stage summary")?.parentElement.dataset.progressKey;
  if (vms.length === 0) {
    vmsGrid.innerHTML = `<div class="quota-card" style="grid-column: 1 / -1; color: var(--text-muted);">
      ${colab.fetching && !colab.cloud_available ? "⏳ 正在后台检测账号在线 Colab GPU 实例…" : "当前账号无正在运行的 Colab GPU 实例（0 CCU/h 消耗）。"}
    </div>`;
  } else {
    vmsGrid.innerHTML = vms
      .map((vm) => {
        const isBusy = vm.kernel_state === "busy";
        const isWarmHold = Boolean(vm.warm_hold);
        const isBootstrapping = Boolean(vm.bootstrapping);
        const noKeepalive = vm.keepalive_count === 0 && vm.kernel_connections === 0 && !isWarmHold && !isBootstrapping;
        const zeroGpu =
          !noKeepalive &&
          !isWarmHold &&
          !isBootstrapping &&
          vm.gpu_util_pct != null &&
          Number(vm.gpu_util_pct) === 0 &&
          Number(vm.vram_used_mib || 0) < 512 &&
          vm.uptime_sec >= 300;
        const hasTaskWarn = Array.isArray(vm.tasks) && vm.tasks.some((t) => t.role === "parallel" && isGpuTaskWarn(t));
        const warnCls = noKeepalive || zeroGpu || hasTaskWarn ? "vm-warn" : isWarmHold ? "vm-hold" : "";

        const skuCls = vm.accelerator === "H100" ? "sku-h100" : vm.accelerator === "T4" ? "sku-t4" : "";
        const shapeTag =
          vm.accelerator === "A100"
            ? vm.shape === "High-RAM"
              ? "A100 80GB"
              : "A100 40GB"
            : vm.shape === "High-RAM"
            ? `${vm.accelerator} High-RAM`
            : vm.accelerator;

        const utilVal = vm.gpu_util_pct != null ? Number(vm.gpu_util_pct) : null;
        const utilPendingBusy = utilVal == null && isBusy;
        const utilBarW = utilVal != null ? Math.max(2, Math.min(100, utilVal)) : 0;
        const utilColor =
          utilVal != null
            ? utilVal >= 35
              ? "var(--green)"
              : utilVal > 0
              ? "var(--accent)"
              : "var(--amber)"
            : isBusy
            ? "var(--amber)"
            : "var(--text-dim)";
        const utilText =
          utilVal != null
            ? `${utilVal.toFixed(0)}%`
            : isBusy
            ? "Kernel BUSY · 采集中…"
            : isBootstrapping
            ? "启动上传中…"
            : isWarmHold
            ? "暖保留待命中"
            : "—";

        const tpArr = [];
        if (vm.temp_c != null) tpArr.push(`${Math.round(vm.temp_c)}°C`);
        if (vm.power_w != null) tpArr.push(`${Math.round(vm.power_w)}W`);
        const tpStr = tpArr.length ? ` · ${tpArr.join(" / ")}` : "";

        const vramUsed = vm.vram_used_mib != null ? Number(vm.vram_used_mib) : null;
        const vramTot = vm.vram_total_mib ? Number(vm.vram_total_mib) : 0;
        const vramPendingBusy = (vramUsed == null || vramTot <= 0) && isBusy;
        const vramPct = vramUsed != null && vramTot > 0 ? Math.min(100, (vramUsed / vramTot) * 100) : 0;
        const vramLabel =
          vramUsed != null && vramTot > 0
            ? `${(vramUsed / 1024).toFixed(1)} / ${(vramTot / 1024).toFixed(1)} GB (${vramPct.toFixed(0)}%)`
            : isBusy
            ? "Kernel 运行中 · 等待显存采样…"
            : isBootstrapping
            ? "准备脚本/环境…"
            : isWarmHold
            ? "暖保留待命中"
            : "等待采样…";

        const hwSourceMap = {
          ssh: "SSH nvidia-smi",
          terminal: "Jupyter Terminal PTY nvidia-smi",
          colab_run_state: "本地 colab-run 心跳状态",
          task_log: "AGY 后台任务日志心跳",
        };
        const hwTitle = vm.hw_source ? `遥测来源: ${hwSourceMap[vm.hw_source] || vm.hw_source}` : "";

        const sysParts = [];
        if (vm.ram_used_mib != null && vm.ram_total_mib) {
          sysParts.push(`RAM ${(vm.ram_used_mib / 1024).toFixed(1)}/${(vm.ram_total_mib / 1024).toFixed(0)}G`);
        }
        if (vm.disk_used_mib != null && vm.disk_total_mib) {
          sysParts.push(`磁盘 ${(vm.disk_used_mib / 1024).toFixed(0)}/${(vm.disk_total_mib / 1024).toFixed(0)}G`);
        }

        const cr = vm.colab_run || null;
        const progressKey = JSON.stringify([vm.endpoint || vm.name, cr?.run_id || ""]);
        const job = cr?.run_id && (colab.agent_jobs_all || colab.agent_jobs || []).find(item =>
          item.run_id === cr.run_id && item.session === vm.name && !item.is_archived_attempt);
        const logTail = job?.log_tail || [];
        const progressHtml = vm.stage ? `
          <details class="vm-stage" data-progress-key="${escHtml(progressKey)}"${openProgress.has(progressKey) ? " open" : ""}>
            <summary><span>${escHtml(vm.stage)}</span><span class="vm-stage-hint">进度详情</span></summary>
            <p class="vm-stage-text">${escHtml(vm.stage)}</p>
            ${logTail.length ? `<p>本次运行最近日志 · ${escHtml(cr.run_id)}</p><pre class="lc-log-tail">${escHtml(logTail.join("\n"))}</pre>`
              : `<p>暂无可确认属于本次运行的日志片段。</p>`}
          </details>` : "";
        let driveBadge = "";
        if (cr && cr.sync_mode === "host_rclone_bridge") {
          const gSeq = Number(cr.gdrive_synced_seq || 0);
          const hSeq = Number(cr.host_pulled_seq || 0);
          const vSeq = Number(cr.vm_sync_seq || 0);
          const sFiles = Number(cr.synced_files || 0);
          const szLbl = cr.synced_bytes_label ? ` · ${cr.synced_bytes_label}` : "";
          const gPathTip = cr.gdrive_path ? `目标 ${cr.gdrive_path}` : "Mac rclone 增量同步";
          if (cr.sync_issue) {
            driveBadge = `<span class="drive-tag rclone-warn" title="${escHtml(gPathTip)}">rclone 同步告警 (#${gSeq}/${hSeq})</span>`;
          } else if (gSeq > 0) {
            driveBadge = `<span class="drive-tag rclone-ok" title="${escHtml(gPathTip)} · 最近 ${escHtml(cr.last_gdrive_sync_local || "")}">rclone→Drive #${gSeq} (${sFiles}文件${escHtml(szLbl)})</span>`;
          } else if (hSeq > 0 || vSeq > 0) {
            driveBadge = `<span class="drive-tag rclone-wait" title="${escHtml(gPathTip)}">rclone 同步中 (VM#${vSeq}/Mac#${hSeq})</span>`;
          } else {
            driveBadge = `<span class="drive-tag rclone-wait" title="${escHtml(gPathTip)}">rclone 待首次快照</span>`;
          }
        } else if (vm.drive_mounted === true) {
          driveBadge = `<span class="drive-tag mounted" title="远程 /content/drive/MyDrive 已挂载">Google Drive 已挂载</span>`;
        } else if (vm.drive_mounted === false) {
          driveBadge = `<span class="drive-tag unmounted" title="远程 /content/drive/MyDrive 未挂载，stop 前确认产物已回传">Google Drive 未挂载</span>`;
        }

        const vmStages = Array.isArray(vm.stages) ? vm.stages : [];
        const miniStepperHtml =
          vmStages.length === 6
            ? `<div class="vm-mini-stepper">${vmStages
                .map((st) => {
                  const sCls = `st-${escHtml(st.status || "pending")}`;
                  const timeTxt = formatLcStepTimeText(st, { is_live: true }, nowSec);
                  const tip = `${st.step}. ${st.label}: ${st.summary || ""}${timeTxt ? " (" + timeTxt + ")" : ""}`;
                  return `<span class="vm-mini-step ${sCls}" title="${escHtml(tip)}">${escHtml(st.step)}.${escHtml(lcStepIcon(st.status, st.step))} ${escHtml(st.label.slice(0, 4))}</span>`;
                })
                .join("")}</div>`
            : "";

        const threadJump = vm.thread_id
          ? `<button class="thread-jump-btn" data-jump-tid="${escHtml(vm.thread_id)}" data-jump-prov="${escHtml(vm.thread_provider || "")}" title="切换至对应通道 Token 页并定位发起会话">${provBadgeHtml(vm.thread_provider)}⚡ ${escHtml(vm.thread_title || vm.thread_id.slice(0, 6))}</button>`
          : `<span class="region-tag">未关联终端</span>`;

        const kaText = noKeepalive
          ? `<span style="color:var(--red)">⚠️ 无保活连接</span>`
          : isBootstrapping
          ? `<span style="color:var(--accent)">⏳ 启动/上传中 (${escHtml(vm.colab_run_phase || "BOOTSTRAPPING")})</span>`
          : isWarmHold
          ? `<span style="color:var(--amber)">⏸️ 早败暖保留 (Kernel ${escHtml(vm.kernel_state.toUpperCase())})</span>`
          : `Kernel ${escHtml(vm.kernel_state.toUpperCase())} (WS:${vm.kernel_connections})`;

        const ccuPerHr = Number(vm.est_ccu_per_hr || 0);
        const baseCcuPerHr = Number(vm.base_ccu_per_hr || ccuPerHr);
        const rateSrc = vm.rate_source || (vm.ccu_rate_calibrated ? "calibrated" : "catalog");
        const ccuRateTitle =
          rateSrc === "observed"
            ? `实时算力消耗速率：${ccuPerHr.toFixed(2)} CCU/h（单卡/增量实测校准自 Google CCU 扣率）`
            : vm.ccu_rate_calibrated
            ? `实时算力消耗速率：${ccuPerHr.toFixed(2)} CCU/h（已按 Google 云端总燃烧速率校准，卡型基准 ~${baseCcuPerHr.toFixed(2)} CCU/h）`
            : `估算算力消耗速率：${ccuPerHr.toFixed(2)} CCU/h（按 ${shapeTag} 卡型经验费率）`;
        const procs = Array.isArray(vm.gpu_procs) ? vm.gpu_procs : [];
        const procsHtml =
          procs.length > 0
            ? `<div class="vm-procs-row">${procs
                .map((p) => {
                  const memMib = Number(p.vram_mib ?? p.mem_mib ?? 0);
                  const memLbl = memMib >= 1024 ? `${(memMib / 1024).toFixed(1)}G` : `${Math.round(memMib)}M`;
                  return `<span class="proc-pill" title="PID ${escHtml(p.pid || "?")} · 显存 ${Math.round(memMib)} MiB">${escHtml(p.name || "proc")} (${memLbl})</span>`;
                })
                .join("")}</div>`
            : "";

        return `
          <div class="colab-vm-card ${warnCls}">
            <div class="vm-top-row">
              <div class="vm-ident">
                <span class="status-dot ${isBusy && !noKeepalive ? "active" : "idle"}" style="margin-top:0"></span>
                <span class="vm-name">${escHtml(vm.name)}</span>
                <span class="sku-badge ${skuCls}">${escHtml(shapeTag)}</span>
                <span class="ccu-rate-badge" title="${escHtml(ccuRateTitle)}">${ccuPerHr.toFixed(2)} CCU/h</span>
                <span class="region-tag">${escHtml(vm.region)}</span>
              </div>
              ${threadJump}
            </div>

            <div class="vm-meters" title="${escHtml(hwTitle)}">
              <div class="vm-meter">
                <div class="vm-meter-label">
                  <span>GPU 算力利用率${escHtml(tpStr)}</span>
                  <span style="color:${utilColor};font-weight:600">${escHtml(utilText)}</span>
                </div>
                <div class="vm-bar-track">
                  <div class="vm-bar-fill ${utilPendingBusy ? "vm-bar-pending" : ""}" style="width:${utilBarW.toFixed(1)}%;background:${utilColor}"></div>
                </div>
              </div>

              <div class="vm-meter">
                <div class="vm-meter-label">
                  <span>显存 (VRAM)</span>
                  <span>${escHtml(vramLabel)}</span>
                </div>
                <div class="vm-bar-track">
                  <div class="vm-bar-fill ${vramPendingBusy ? "vm-bar-pending" : ""}" style="width:${Math.max(vramUsed ? 2 : 0, vramPct).toFixed(1)}%;background:#38bdf8"></div>
                </div>
              </div>
            </div>

            <div class="vm-meta-row">
              <span>${kaText}</span>
              <span>${escHtml(sysParts.join(" · "))} ${vm.tasks?.length > 1 ? "" : driveBadge}</span>
            </div>

            ${procsHtml}
            ${renderGpuTasks(vm.tasks, nowSec)}
            ${miniStepperHtml}
            ${progressHtml}

            <div class="vm-foot-actions">
              <span class="cell-sub" title="${escHtml(ccuRateTitle)}">已运行 ${fmtDur(vm.uptime_sec)} · 约耗 ${Number(vm.est_ccu_burned || 0).toFixed(1)} CCU · ${ccuPerHr.toFixed(2)} CCU/h</span>
              ${
                !vm.is_orphan
                  ? `<div class="vm-actions-group">
                      <button class="btn-xs colab-copy-btn" data-copy="colab status -s ${escHtml(vm.name)}" title="复制状态检查命令">status</button>
                      <button class="btn-xs colab-copy-btn" data-copy="colab stop -s ${escHtml(vm.name)}" title="复制释放实例命令（不会自动执行）">stop 命令</button>
                    </div>`
                  : ""
              }
            </div>
          </div>
        `;
      })
      .join("");

    bindCopyButtons(vmsGrid, ".colab-copy-btn");
    if (focusedProgress) {
      Array.from(vmsGrid.querySelectorAll(".vm-stage")).find(el => el.dataset.progressKey === focusedProgress)
        ?.querySelector("summary").focus({ preventScroll: true });
    }

    vmsGrid.querySelectorAll(".thread-jump-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        actions.jumpToThreadOnTokenPage(btn.dataset.jumpTid, btn.dataset.jumpProv || "");
      });
    });
  }

  if (state.page === "colab") {
    renderCcuTimeline(ccu.timeline || {}, winKey);
  }
  renderCcuBreakdown(ccu.by_thread || [], ccu.by_sku || [], ccu.by_provider || null);

  renderColabHistoryTable(colab, nowSec, winKey);
}
