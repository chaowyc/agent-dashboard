"""Rich ANSI terminal snapshot & live `htop`-style watch view for AGY threads."""

from __future__ import annotations

import os
import shutil
import sys
import time
from datetime import datetime
from typing import Any

from .collector import USD_TO_HKD_RATE, AgyTokenCollector


RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"


def fmt_tok(n: int | float) -> str:
    v = float(n)
    if v >= 1_000_000_000:
        return f"{v / 1e9:.2f}B"
    if v >= 1_000_000:
        return f"{v / 1e6:.2f}M"
    if v >= 1_000:
        return f"{v / 1e3:.1f}K"
    return f"{int(v)}"


def fmt_dur(sec: int | float) -> str:
    s = max(0, int(sec))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    h = s // 3600
    m = (s % 3600) // 60
    return f"{h}h{m:02d}m"


def fmt_ago(epoch: int, now_sec: int) -> str:
    if epoch <= 0:
        return "—"
    diff = max(0, now_sec - epoch)
    if diff < 60:
        return f"{diff}s ago"
    if diff < 3600:
        return f"{diff // 60}m ago"
    if diff < 86400:
        return f"{diff // 3600}h ago"
    return f"{diff // 86400}d ago"


def make_bar(frac: float, width: int = 16, invert_warn: bool = False) -> str:
    frac = max(0.0, min(1.0, frac))
    filled = int(round(frac * width))
    bar_str = "█" * filled + "░" * (width - filled)
    if invert_warn:
        # Remaining quota bar: low remaining = red
        color = RED if frac < 0.25 else (YELLOW if frac < 0.50 else GREEN)
    else:
        # Share bar: high share = red/yellow
        color = RED if frac >= 0.35 else (YELLOW if frac >= 0.18 else CYAN)
    return f"{color}{bar_str}{RESET}"


def render_cli_report(
    payload: dict[str, Any],
    limit: int = 20,
    active_only: bool = False,
    show_children: bool = False,
) -> str:
    lines: list[str] = []
    term_w = shutil.get_terminal_size((120, 40)).columns
    now_sec = payload["generated_at"]
    win = payload["window"]
    summary = payload["summary"]
    quota = payload["quota"]

    ts_str = datetime.fromtimestamp(now_sec).strftime("%Y-%m-%d %H:%M:%S")
    lines.append(
        f"{BOLD}{CYAN}⚡ Agent 资源看板 (Agent Resource Dashboard){RESET}  "
        f"{DIM}Window:{RESET} {BOLD}{win.upper()}{RESET}  "
        f"{DIM}Updated:{RESET} {ts_str} ({payload['elapsed_ms']}ms)"
    )
    lines.append("─" * min(term_w, 118))

    # Quota section
    if quota.get("available") and quota.get("groups"):
        q_parts: list[str] = []
        cap_parts: list[str] = []
        for grp in quota["groups"]:
            gname = "Gemini" if "Gemini" in grp.get("name", "") else "Claude/GPT"
            for b in grp.get("buckets", []):
                rem = float(b.get("remaining_fraction", 0.0))
                w_label = "5h" if b.get("window") == "5h" else "Weekly"
                bar = make_bar(rem, width=10, invert_warn=True)
                q_parts.append(f"{BOLD}{gname} {w_label}:{RESET} {bar} {rem * 100:4.0f}% left")
                est = b.get("estimate") or {}
                tot_est = est.get("total")
                if w_label == "Weekly" and isinstance(tot_est, dict):
                    rem_est = est.get("remaining") or {}
                    cap_parts.append(
                        f"{BOLD}{gname} 100% Weekly:{RESET} ≈{MAGENTA}{fmt_tok(tot_est.get('weighted', 0))}{RESET} eq "
                        f"/ {fmt_tok(tot_est.get('gross_tokens', 0))} gross "
                        f"/ {fmt_tok(tot_est.get('billable_tokens', 0))} uncached+out "
                        f"({GREEN}~${float(tot_est.get('est_cost_usd', 0)):.0f}{RESET}, "
                        f"rem ≈{fmt_tok(rem_est.get('gross_tokens', 0))})"
                    )
        lines.append("  ".join(q_parts[:4]))
        if cap_parts:
            for cp in cap_parts:
                lines.append("  " + cp)
        lines.append("─" * min(term_w, 118))

    # Colab GPU & CCU section
    colab = payload.get("colab") or {}
    ccu = colab.get("ccu") or {}
    fleet = colab.get("fleet") or {}
    active_vms = colab.get("active_vms") or []
    agent_jobs_win = colab.get("agent_jobs") or []
    agent_jobs_live = [j for j in (colab.get("agent_jobs_all") or agent_jobs_win) if j.get("is_live")]
    if colab.get("cloud_available") or active_vms or agent_jobs_live or (ccu.get("win_used_ccu") or 0) > 0:
        bal_str = f"{ccu['balance']:.2f} CCU" if ccu.get("balance") is not None else "—"
        rate_val = float(ccu.get("burn_rate_hourly") or 0.0)
        runway = ccu.get("runway_hours")
        runway_str = f" (~{runway:.1f}h left)" if runway is not None else ""
        win_ccu = float(ccu.get("win_used_ccu") or 0.0)
        all_ccu = float(ccu.get("all_used_ccu") or 0.0)
        obs_ccu = float(ccu.get("observed_burned_ccu") or 0.0)
        obs_str = f" [billed Δ -{obs_ccu:.2f}]" if obs_ccu > 0 else ""
        slots_used = int(fleet.get("slots_used") if fleet.get("slots_used") is not None else len(active_vms))
        slots_limit = int(fleet.get("slots_limit") or 5)
        a100_hm_used = int(fleet.get("a100_hm_used") or 0)
        a100_hm_limit = int(fleet.get("a100_hm_limit") or 2)
        slots_col = RED if slots_used >= slots_limit else (YELLOW if slots_used >= slots_limit - 1 else GREEN)
        slots_str = f"{slots_col}{slots_used}/{slots_limit}{RESET}" + (f" {DIM}(A100-hm {a100_hm_used}/{a100_hm_limit}){RESET}" if a100_hm_used > 0 else "")
        tun_str = f"{GREEN}US-10808 ON{RESET}" if colab.get("us_tunnel_online") else f"{DIM}US-10808 OFF{RESET}"
        lines.append(
            f"{BOLD}{CYAN}🖥️  Colab GPU & CCU:{RESET} {GREEN if active_vms else DIM}{len(active_vms)} VMs{RESET}   "
            f"{BOLD}Slots:{RESET} {slots_str}   "
            f"{BOLD}Balance:{RESET} {bal_str}   "
            f"{BOLD}Burn:{RESET} {YELLOW if rate_val > 0 else DIM}{rate_val:.2f} CCU/hr{RESET}{runway_str}   "
            f"{BOLD}{win.upper()} Used:{RESET} {MAGENTA}{win_ccu:.1f} CCU{RESET} {DIM}(All: {all_ccu:.1f}){obs_str}{RESET}   "
            f"{BOLD}Tunnel:{RESET} {tun_str}"
        )
        for vm in active_vms[:8]:
            st_icon = f"{GREEN}●{RESET}" if vm["kernel_state"] == "busy" else f"{YELLOW}◐{RESET}"
            sku = f"{vm['accelerator']} {'80G' if vm['shape'] == 'High-RAM' and vm['accelerator'] == 'A100' else vm['shape'][:3]}"
            util_s = f"{vm['gpu_util_pct']:4.0f}%" if vm.get("gpu_util_pct") is not None else "   — "
            if vm.get("vram_used_mib") is not None and vm.get("vram_total_mib"):
                vram_s = f"{vm['vram_used_mib']/1024:4.1f}/{vm['vram_total_mib']/1024:4.1f}G"
            else:
                vram_s = "     —    "
            tp_parts = []
            if vm.get("temp_c") is not None:
                tp_parts.append(f"{vm['temp_c']:.0f}°C")
            if vm.get("power_w") is not None:
                tp_parts.append(f"{vm['power_w']:.0f}W")
            tp_s = " ".join(tp_parts) if tp_parts else "—"
            owner = f"-> {vm['thread_title']}" if vm.get("thread_title") else ""
            procs = vm.get("gpu_procs") or []
            proc_tag = f"  {DIM}procs:{len(procs)}({procs[0]['name']}){RESET}" if procs else ""
            lines.append(
                f"   {st_icon} {BOLD}[{vm['name']}]{RESET} {sku:<10} {DIM}{vm['region']:<15}{RESET} "
                f"GPU:{util_s}  VRAM:{vram_s}  {DIM}{tp_s:<10}{RESET} "
                f"Up:{fmt_dur(vm['uptime_sec']):<6} {YELLOW}{vm['est_ccu_per_hr']:>5.2f} CCU/h{RESET} (~{vm['est_ccu_burned']:.1f} CCU)  {CYAN}{owner}{RESET}{proc_tag}"
            )
        by_th = ccu.get("by_thread") or []
        if by_th:
            th_parts = [
                f"{x['title']}: {BOLD}{x['win_ccu']:.1f} CCU{RESET} ({x['share']*100:.0f}%)"
                + (f" [{x['burn_rate_hourly']:.1f}/h]" if x["burn_rate_hourly"] > 0 else "")
                for x in by_th[:5]
            ]
            lines.append(f"   {DIM}CCU by Thread ({win.upper()}):{RESET} " + "  |  ".join(th_parts))
        show_jobs = agent_jobs_live[:6] if agent_jobs_live else agent_jobs_win[:3]
        for job in show_jobs:
            step_cur = int(job.get("current_step") or 1)
            step_icons = []
            for st in (job.get("stages") or []):
                ss = st.get("status")
                if ss == "done":
                    step_icons.append(f"{GREEN}✓{RESET}")
                elif ss == "active":
                    step_icons.append(f"{CYAN}◉{RESET}")
                elif ss in ("hold", "warn"):
                    step_icons.append(f"{YELLOW}⏸{RESET}")
                elif ss in ("failed", "aborted"):
                    step_icons.append(f"{RED}✗{RESET}")
                elif ss == "skipped":
                    step_icons.append(f"{DIM}–{RESET}")
                else:
                    step_icons.append(f"{DIM}·{RESET}")
            pipe_str = " ".join(step_icons)
            att = int(job.get("attempt") or 1)
            att_tag = f" {DIM}#{att}{RESET}" if att > 1 else ""
            sync_seq = job.get("gdrive_synced_seq") or job.get("host_pulled_seq") or job.get("vm_sync_seq") or 0
            sync_tag = f"Sync:#{sync_seq}({job.get('synced_files', 0)}f)" if (sync_seq or job.get("synced_files")) else "Sync:0"
            substep = str(job.get("substep") or "")
            sub_tag = f" | {substep}" if substep else ""
            prog_txt = str(job.get("stage_text") or "")
            prog_tag = f" {CYAN}▶ {prog_txt[:42]}{RESET}" if (prog_txt and (job.get("is_live") or job.get("process_lost"))) else ""
            owner_s = f" -> {job['thread_title']}" if job.get("thread_title") else ""
            lines.append(
                f"   {pipe_str}  {BOLD}[{job['session']}]{RESET}{att_tag} [{step_cur}/6] {job.get('overall_label') or job.get('phase')} "
                f"{DIM}({job.get('sku_label') or '—'} | {sync_tag}{sub_tag}){RESET}{CYAN}{owner_s}{RESET}{prog_tag}"
            )
        lines.append("─" * min(term_w, 118))

    # KPI summary line
    hkd_rate = float(summary.get("usd_to_hkd") or USD_TO_HKD_RATE)
    sub_win_usd = float(summary.get("est_cost_usd") or 0.0)
    sub_all_usd = float(summary.get("all_est_cost_usd") or sub_win_usd)
    lines.append(
        f"{BOLD}Active Terminals:{RESET} {GREEN}{summary['active_terminal_count']}{RESET}/{summary['root_thread_count']}   "
        f"{BOLD}Subagent Runs:{RESET} {summary['total_subagent_runs']}   "
        f"{BOLD}Weighted Eq:{RESET} {MAGENTA}{fmt_tok(summary['weighted_tokens'])}{RESET}   "
        f"{BOLD}Uncached In:{RESET} {YELLOW}{fmt_tok(summary['in_tokens'])}{RESET}   "
        f"{BOLD}Cache Read:{RESET} {fmt_tok(summary['cache_tokens'])} ({summary['cache_hit_rate']*100:.0f}%)   "
        f"{BOLD}Output:{RESET} {CYAN}{fmt_tok(summary['out_tokens'])}{RESET}   "
        f"{BOLD}Calls:{RESET} {summary['calls']}   "
        f"{BOLD}Sub API Equiv:{RESET} {GREEN}~${sub_win_usd:.2f}{RESET} {DIM}(≈HK${round(sub_win_usd * hkd_rate):,} | All: ~${sub_all_usd:.2f} ≈HK${round(sub_all_usd * hkd_rate):,}){RESET}"
    )

    # Diagnostics
    for d in payload.get("diagnostics", [])[:3]:
        sev = d["severity"]
        badge = f"{RED}[HIGH]{RESET}" if sev == "high" else (f"{YELLOW}[WARN]{RESET}" if sev == "medium" else f"{BLUE}[INFO]{RESET}")
        lines.append(f"  {badge} {BOLD}{d['title']}{RESET} — {DIM}{d['detail']}{RESET}")

    # Vertex AI summary line (if any Vertex traffic or sessions exist)
    vtx = payload.get("vertex") or {}
    vtx_s = vtx.get("summary") or {}
    if vtx_s.get("calls") or vtx_s.get("active_terminal_count"):
        vtx_usd = float(vtx_s.get("est_cost_usd") or 0.0)
        hkd_rate = float(vtx_s.get("usd_to_hkd") or USD_TO_HKD_RATE)
        vtx_hkd = round(vtx_usd * hkd_rate)
        vtx_all_usd = sum(float((t.get("all") or {}).get("est_cost_usd") or 0.0) for t in (vtx.get("threads") or []))
        vtx_all_hkd = round(vtx_all_usd * hkd_rate)
        vtx_projs = ",".join(vtx_s.get("quota_projects") or []) or "adc"
        lines.append(
            f"{BOLD}{YELLOW}☁️  Vertex AI ({vtx_projs}):{RESET} "
            f"{GREEN if vtx_s.get('active_terminal_count') else DIM}{vtx_s.get('active_terminal_count', 0)}{RESET}/{vtx_s.get('root_thread_count', 0)} active   "
            f"{BOLD}{win.upper()} Cost:{RESET} {YELLOW}${vtx_usd:.2f}{RESET} {DIM}(≈HK${vtx_hkd:,} | All: ${vtx_all_usd:.2f} ≈HK${vtx_all_hkd:,}){RESET}   "
            f"{BOLD}In:{RESET} {fmt_tok(vtx_s.get('in_tokens', 0))}   "
            f"{BOLD}Cache:{RESET} {fmt_tok(vtx_s.get('cache_tokens', 0))}   "
            f"{BOLD}Out:{RESET} {fmt_tok(vtx_s.get('out_tokens', 0))}   "
            f"{BOLD}Calls:{RESET} {vtx_s.get('calls', 0)}"
        )

    # Google AI Studio API Key summary line
    ais = payload.get("aistudio") or {}
    ais_s = ais.get("summary") or {}
    ais_cfg = ais.get("config") or {}
    if ais_s.get("all_calls") or ais_s.get("active_terminal_count") or ais_cfg.get("status") in ("active", "ready"):
        ais_usd = float(ais_s.get("est_cost_usd") or 0.0)
        hkd_rate = float(ais_s.get("usd_to_hkd") or USD_TO_HKD_RATE)
        ais_hkd = round(ais_usd * hkd_rate)
        ais_all_usd = float(ais_s.get("all_est_cost_usd") or 0.0)
        ais_all_hkd = round(ais_all_usd * hkd_rate)
        ais_status = str(ais_cfg.get("status") or "standby")
        lines.append(
            f"{BOLD}{CYAN}🔑 AI Studio ({ais_status}):{RESET} "
            f"{GREEN if ais_s.get('active_terminal_count') else DIM}{ais_s.get('active_terminal_count', 0)}{RESET}/{ais_s.get('root_thread_count', 0)} active   "
            f"{BOLD}{win.upper()} Paid:{RESET} {CYAN}${ais_usd:.2f}{RESET} {DIM}(≈HK${ais_hkd:,} | All: ${ais_all_usd:.2f} ≈HK${ais_all_hkd:,} | Free: $0){RESET}   "
            f"{BOLD}In:{RESET} {fmt_tok(ais_s.get('in_tokens', 0))}   "
            f"{BOLD}Cache:{RESET} {fmt_tok(ais_s.get('cache_tokens', 0))}   "
            f"{BOLD}Out:{RESET} {fmt_tok(ais_s.get('out_tokens', 0))}   "
            f"{BOLD}Calls:{RESET} {ais_s.get('calls', 0)}/{ais_s.get('all_calls', 0)}"
        )

    # Codex summary line
    cdx = payload.get("codex") or {}
    cdx_s = cdx.get("summary") or {}
    if cdx.get("available") or cdx_s.get("all_calls"):
        cdx_usd = float(cdx_s.get("est_cost_usd") or 0.0)
        cdx_all_usd = float(cdx_s.get("all_est_cost_usd") or 0.0)
        lines.append(
            f"{BOLD}{MAGENTA}🤖 Codex ({cdx.get('model_provider') or 'local'}):{RESET} "
            f"{GREEN if cdx_s.get('active_terminal_count') else DIM}{cdx_s.get('active_terminal_count', 0)}{RESET}/{cdx_s.get('root_thread_count', 0)} active   "
            f"{BOLD}{win.upper()} API Equiv:{RESET} ~${cdx_usd:.2f} {DIM}(All: ~${cdx_all_usd:.2f}){RESET}   "
            f"{BOLD}In:{RESET} {fmt_tok(cdx_s.get('in_tokens', 0))}   "
            f"{BOLD}Cache:{RESET} {fmt_tok(cdx_s.get('cache_tokens', 0))}   "
            f"{BOLD}Out:{RESET} {fmt_tok(cdx_s.get('out_tokens', 0))}   "
            f"{BOLD}Calls:{RESET} {cdx_s.get('calls', 0)}/{cdx_s.get('all_calls', 0)}"
        )

    # DeepSeek summary line
    dsh = payload.get("deepseek") or {}
    dsh_s = dsh.get("summary") or {}
    if dsh.get("available") or dsh_s.get("all_calls"):
        dsh_cny = float(dsh_s.get("est_cost_cny") or 0.0)
        dsh_all_cny = float(dsh_s.get("all_est_cost_cny") or 0.0)
        dsh_usd = float(dsh_s.get("est_cost_usd") or 0.0)
        lines.append(
            f"{BOLD}{CYAN}🐋 DeepSeek Harness:{RESET} "
            f"{GREEN if dsh_s.get('active_terminal_count') else DIM}{dsh_s.get('active_terminal_count', 0)}{RESET}/{dsh_s.get('root_thread_count', 0)} active   "
            f"{BOLD}{win.upper()} Cost:{RESET} ¥{dsh_cny:.2f} (${dsh_usd:.2f}) {DIM}(All: ¥{dsh_all_cny:.2f}){RESET}   "
            f"{BOLD}In:{RESET} {fmt_tok(dsh_s.get('in_tokens', 0))}   "
            f"{BOLD}Cache:{RESET} {fmt_tok(dsh_s.get('cache_tokens', 0))}   "
            f"{BOLD}Out:{RESET} {fmt_tok(dsh_s.get('out_tokens', 0))}   "
            f"{BOLD}Calls:{RESET} {dsh_s.get('calls', 0)}/{dsh_s.get('all_calls', 0)}"
        )

    # Daemons status line (Remote Control & Feishu Bridge)
    rc_info = payload.get("remote_control") or {}
    fb_info = payload.get("feishu_bridge") or {}
    daemon_parts: list[str] = []
    if rc_info.get("installed") and rc_info.get("state_label") != "已禁用探测":
        rc_col = (
            GREEN
            if rc_info.get("status") == "running"
            else (YELLOW if rc_info.get("status") == "degraded" else DIM)
        )
        daemon_parts.append(
            f"Remote: {rc_col}{rc_info.get('state_label') or rc_info.get('status')}{RESET}"
            + (f" ({rc_info['instance_name']})" if rc_info.get("instance_name") else "")
        )
    if fb_info.get("installed") and fb_info.get("state_label") != "已禁用探测":
        fb_col = (
            GREEN
            if fb_info.get("status") == "running"
            else (YELLOW if fb_info.get("status") == "degraded" else DIM)
        )
        fb_sess = fb_info.get("sessions") or {}
        daemon_parts.append(
            f"Feishu: {fb_col}{fb_info.get('state_label') or fb_info.get('status')}{RESET}"
            + (f" ({fb_sess.get('active', 0)} sessions)" if fb_info.get("running") else "")
        )
    if daemon_parts:
        lines.append(f"{BOLD}📡 Daemons:{RESET} " + "   |   ".join(daemon_parts))

    lines.append("─" * min(term_w, 118))

    # Table Header
    header = (
        f"{'ST':<3} {'THREAD TITLE':<24} {'WORKSPACE':<16} {'SUB':>4} "
        f"{'QUOTA SHARE':<19} {'WEIGHTED':>9} {'UNCACHED':>9} {'CACHE RD':>9} "
        f"{'OUTPUT':>8} {'CTX NOW':>8} {'CALLS':>6} {'ACTIVE':>8}"
    )
    lines.append(f"{BOLD}{header}{RESET}")
    lines.append("─" * min(term_w, 118))

    threads = payload["threads"]
    if active_only:
        threads = [t for t in threads if t["is_active"]]

    shown = threads[:limit] if limit > 0 else threads
    for t in shown:
        st_dot = f"{GREEN}●{RESET}  " if t["is_active"] else f"{DIM}○{RESET}  "
        gpu_tag = f" [{t['active_gpu_summary']}]" if t.get("active_gpu_summary") else ""
        title = t["title"] + gpu_tag
        if len(title) > 23:
            title = title[:22] + "…"
        ws = t["workspace_short"] or "—"
        if len(ws) > 15:
            ws = ws[:14] + "…"
        sub_str = f"+{t['subagent_count']}" if t["subagent_count"] > 0 else "—"
        share = t["win"]["share"]
        share_bar = f"{make_bar(share, width=10)} {share * 100:5.1f}%"

        ctx = t["current_context_tokens"]
        ctx_raw = fmt_tok(ctx) if ctx > 0 else "—"
        if ctx >= 180_000:
            ctx_col = f"{RED}{ctx_raw:>8}{RESET}"
        elif ctx >= 100_000:
            ctx_col = f"{YELLOW}{ctx_raw:>8}{RESET}"
        else:
            ctx_col = f"{ctx_raw:>8}"

        w_stat = t["win"]
        lines.append(
            f"{st_dot}{BOLD}{title:<24}{RESET} {DIM}{ws:<16}{RESET} {sub_str:>4} "
            f"{share_bar} {fmt_tok(w_stat['weighted']):>9} {fmt_tok(w_stat['in_tokens']):>9} "
            f"{fmt_tok(w_stat['cache_tokens']):>9} {fmt_tok(w_stat['out_tokens']):>8} "
            f"{ctx_col} {w_stat['calls']:>6} {DIM}{fmt_ago(t['last_active_epoch'], now_sec):>8}{RESET}"
        )

        if show_children and t["children"]:
            for ch in t["children"][:5]:
                cw = ch["win"]
                if cw["calls"] == 0 and win != "all":
                    continue
                c_name = f"└─ {ch['agent_name']} ({ch['id'][:6]})"
                if len(c_name) > 24:
                    c_name = c_name[:23] + "…"
                lines.append(
                    f"   {DIM}{c_name:<24} depth={ch['nesting_depth']:<10} {'':>4} "
                    f"{'':<19} {fmt_tok(cw['weighted']):>9} {fmt_tok(cw['in_tokens']):>9} "
                    f"{fmt_tok(cw['cache_tokens']):>9} {fmt_tok(cw['out_tokens']):>8} "
                    f"{fmt_tok(ch['last_context_tokens']):>8} {cw['calls']:>6} {ch['top_model'][:12]:>8}{RESET}"
                )

    lines.append("─" * min(term_w, 118))
    if payload["models"]:
        m_parts = [
            f"{m['model']}: {BOLD}{m['share']*100:.1f}%{RESET} ({fmt_tok(m['weighted'])})"
            for m in payload["models"][:5]
        ]
        lines.append(f"{DIM}Top Models:{RESET} " + "  |  ".join(m_parts))

    return "\n".join(lines)


def run_cli(
    collector: AgyTokenCollector,
    window: str = "5h",
    watch: bool = False,
    interval: float = 5.0,
    limit: int = 20,
    active_only: bool = False,
    show_children: bool = False,
    with_quota: bool = True,
) -> None:
    if not watch:
        payload = collector.collect(
            window=window,
            refresh_quota=False,
            blocking_quota=with_quota,
        )
        print(
            render_cli_report(
                payload,
                limit=limit,
                active_only=active_only,
                show_children=show_children,
            )
        )
        return

    # Kick off non-blocking quota fetch in watch mode
    try:
        while True:
            payload = collector.collect(window=window, refresh_quota=False, blocking_quota=False)
            out = render_cli_report(
                payload,
                limit=limit,
                active_only=active_only,
                show_children=show_children,
            )
            sys.stdout.write("\033[2J\033[H" + out + f"\n{DIM}Press Ctrl+C to exit watch mode (refreshing every {interval:.0f}s){RESET}\n")
            sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nExited.")
