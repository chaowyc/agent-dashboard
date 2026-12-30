"""Unattended 'Away Mode' (离开一会) orchestrator for lock-screen keep-alive, Remote Control health verification, and strong Feishu reminders."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
import time
from typing import Any, Callable

from .utils import (
    enqueue_feishu_notice,
    redact_all_text as _redact_all,
    resolve_default_data_dir,
    run_cmd_pg,
)

PowerProbeFn = Callable[[], dict[str, Any]]

_BATT_PCT_RE = re.compile(r"(\d{1,3})%")


def _fmt_dur_cn(sec: int) -> str:
    s = max(0, int(sec))
    if s < 60:
        return f"{s}秒"
    if s < 3600:
        return f"{s // 60}分钟"
    h = s // 3600
    m = (s % 3600) // 60
    return f"{h}小时{m}分钟" if m else f"{h}小时"


def default_power_probe() -> dict[str, Any]:
    """Inspect macOS power source (`pmset -g batt`) to advise AC vs Battery + lid closure."""
    rc, raw_out, raw_err = run_cmd_pg(["pmset", "-g", "batt"], timeout=2.0)
    if rc in (124, 127) and not raw_out and not raw_err:
        return {"on_ac": None, "source": "unknown", "battery_pct": None, "label": "未知电源"}
    out = (raw_out or "") + "\n" + (raw_err or "")

    low = out.lower()
    m_pct = _BATT_PCT_RE.search(out)
    pct = int(m_pct.group(1)) if m_pct else None
    if "ac power" in low:
        lbl = f"已接通电源 (AC{f' · 电量 {pct}%' if pct is not None else ''})"
        return {"on_ac": True, "source": "ac", "battery_pct": pct, "label": lbl}
    if "battery power" in low or "discharging" in low:
        lbl = f"电池供电 ({f'{pct}%' if pct is not None else '未接电源'})"
        return {"on_ac": False, "source": "battery", "battery_pct": pct, "label": lbl}
    return {"on_ac": None, "source": "unknown", "battery_pct": pct, "label": "未知电源"}


class AwayModeManager:
    """Thread-safe controller coordinating Away Mode safeguards & Feishu strong alerts."""

    DEFAULT_CONFIG_PATH = os.path.join(
        resolve_default_data_dir(),
        "away_mode_config.json",
    )
    DEFAULT_FEISHU_QUEUE_DIR = os.path.expanduser("~/.gemini/feishu_bridge/queue")
    DEFAULT_FEISHU_WAKE_SOCK = os.path.expanduser("~/.gemini/feishu_bridge/run/wake.sock")

    POLL_INTERVAL_AWAY_SEC = 10.0
    VERIFY_HEAL_POLLS = 4
    VERIFY_HEAL_STEP_SEC = 2.0
    REMOTE_WARN_PERSIST_SEC = 45
    REMOTE_WARN_COOLDOWN_SEC = 9000  # 2.5 hours between Remote disconnect warnings
    FEISHU_HEAL_COOLDOWN_SEC = 90

    def __init__(
        self,
        *,
        remote_control_monitor: Any,
        feishu_bridge_monitor: Any,
        config_path: str | None = None,
        feishu_queue_dir: str | None = None,
        feishu_wake_sock: str | None = None,
        enable_probe: bool = True,
        power_probe_fn: PowerProbeFn | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self.rc_monitor = remote_control_monitor
        self.fb_monitor = feishu_bridge_monitor
        self.enable_probe = bool(enable_probe)
        self._sleep_fn = sleep_fn or time.sleep
        self._time_fn = time_fn or time.time
        self._power_probe_fn = power_probe_fn or (
            default_power_probe
            if self.enable_probe
            else (lambda: {"on_ac": None, "source": "unknown", "battery_pct": None, "label": "已禁用探测"})
        )

        if config_path is not None:
            self.config_path = os.path.expanduser(config_path) if config_path else ""
        elif self.enable_probe:
            self.config_path = self.DEFAULT_CONFIG_PATH
        else:
            self.config_path = ""

        if feishu_queue_dir is not None:
            self.feishu_queue_dir = os.path.expanduser(feishu_queue_dir) if feishu_queue_dir else ""
        elif self.enable_probe:
            self.feishu_queue_dir = self.DEFAULT_FEISHU_QUEUE_DIR
        else:
            self.feishu_queue_dir = ""

        if feishu_wake_sock is not None:
            self.feishu_wake_sock = os.path.expanduser(feishu_wake_sock) if feishu_wake_sock else ""
        elif self.enable_probe:
            self.feishu_wake_sock = self.DEFAULT_FEISHU_WAKE_SOCK
        else:
            self.feishu_wake_sock = ""

        self._state_lock = threading.Lock()
        self._transition_lock = threading.Lock()
        self._notify_seq = 0
        self._state: dict[str, Any] = self._load_state()
        # Runtime per-pending-approval reminder tracking: (conv_id, step_idx) -> info
        self._tracked_approvals: dict[tuple[str, int], dict[str, Any]] = {}
        self._remote_down_since: int = 0
        self._last_remote_warn_at: int = max(0, int((self._state.get("stats") or {}).get("last_remote_warn_at") or 0))
        self._last_feishu_heal_at: int = 0

    @classmethod
    def _default_state(cls) -> dict[str, Any]:
        return {
            "enabled": False,
            "activation_id": 0,
            "entered_at": 0,
            "exited_at": 0,
            "baseline_rc_reconnects": 0,
            "previous_stay_awake": False,
            "previous_rc_auto_reconnect": None,
            "previous_rc_feishu_notify": None,
            "stayawake_user_overridden": False,
            "config": {
                "strong_approval_notify": True,
                "approval_repeat_sec": 120,
                "approval_max_repeats": 4,
                "auto_heal_remote": False,
                "auto_heal_feishu": True,
            },
            "stats": {
                "approvals_alerted": 0,
                "approval_repeats_sent": 0,
                "remote_heals_during_away": 0,
                "remote_disconnect_alerts": 0,
                "stayawake_heals": 0,
                "last_remote_warn_at": 0,
                "last_check_at": 0,
                "last_summary": "",
            },
            "last_checklist": {
                "overall": "idle",
                "checks": [],
                "power": {"on_ac": None, "source": "unknown", "battery_pct": None, "label": "未检测"},
                "pending_count": 0,
                "checked_at": 0,
            },
        }

    @staticmethod
    def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
        try:
            n = int(val)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, n))

    def _load_state(self) -> dict[str, Any]:
        st = self._default_state()
        if not self.config_path or not os.path.isfile(self.config_path):
            return st
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return st
        if not isinstance(raw, dict):
            return st

        st["enabled"] = bool(raw.get("enabled", False))
        st["activation_id"] = max(0, int(raw.get("activation_id") or 0))
        st["entered_at"] = max(0, int(raw.get("entered_at") or 0))
        st["exited_at"] = max(0, int(raw.get("exited_at") or 0))
        st["baseline_rc_reconnects"] = max(0, int(raw.get("baseline_rc_reconnects") or 0))
        st["previous_stay_awake"] = bool(raw.get("previous_stay_awake", False))
        for opt_k in ("previous_rc_auto_reconnect", "previous_rc_feishu_notify"):
            v = raw.get(opt_k)
            st[opt_k] = bool(v) if isinstance(v, bool) else None
        st["stayawake_user_overridden"] = bool(raw.get("stayawake_user_overridden", False))

        raw_cfg = raw.get("config")
        if isinstance(raw_cfg, dict):
            cfg = st["config"]
            if "strong_approval_notify" in raw_cfg:
                cfg["strong_approval_notify"] = bool(raw_cfg["strong_approval_notify"])
            if "approval_repeat_sec" in raw_cfg:
                cfg["approval_repeat_sec"] = self._clamp_int(raw_cfg["approval_repeat_sec"], 120, 30, 600)
            if "approval_max_repeats" in raw_cfg:
                cfg["approval_max_repeats"] = self._clamp_int(raw_cfg["approval_max_repeats"], 4, 1, 10)
            if "auto_heal_remote" in raw_cfg:
                cfg["auto_heal_remote"] = bool(raw_cfg["auto_heal_remote"])
            if "auto_heal_feishu" in raw_cfg:
                cfg["auto_heal_feishu"] = bool(raw_cfg["auto_heal_feishu"])

        raw_stats = raw.get("stats")
        if isinstance(raw_stats, dict):
            dst = st["stats"]
            for ik in (
                "approvals_alerted",
                "approval_repeats_sent",
                "remote_heals_during_away",
                "remote_disconnect_alerts",
                "stayawake_heals",
                "last_remote_warn_at",
                "last_check_at",
            ):
                dst[ik] = max(0, int(raw_stats.get(ik) or 0))
            dst["last_summary"] = _redact_all(str(raw_stats.get("last_summary") or ""))[:260]

        raw_chk = raw.get("last_checklist")
        if isinstance(raw_chk, dict):
            st["last_checklist"] = {
                "overall": str(raw_chk.get("overall") or ("ok" if st["enabled"] else "idle")),
                "checks": list(raw_chk.get("checks") or [])[:10],
                "power": dict(raw_chk.get("power") or st["last_checklist"]["power"]),
                "pending_count": max(0, int(raw_chk.get("pending_count") or 0)),
                "checked_at": max(0, int(raw_chk.get("checked_at") or 0)),
            }
        return st

    def _save_state_locked(self) -> None:
        if not self.config_path:
            return
        parent = os.path.dirname(self.config_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{self.config_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._state, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.config_path)
            os.chmod(self.config_path, 0o600)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def is_enabled(self) -> bool:
        with self._state_lock:
            return bool(self._state.get("enabled"))

    def note_manual_stayawake_toggle(self, action: str) -> None:
        """Record manual user changes to StayAwake so Away Mode respects explicit overrides."""
        act = str(action or "").strip().lower()
        if act not in ("stayawake_on", "stayawake_off"):
            return
        with self._state_lock:
            if not self._state.get("enabled"):
                return
            self._state["stayawake_user_overridden"] = (act == "stayawake_off")
            self._save_state_locked()

    def _emit_feishu(
        self,
        *,
        kind: str,
        severity: str,
        title: str,
        summary: str,
        details: dict[str, Any],
        dedupe_key: str,
        now_sec: int,
    ) -> bool:
        ts_ms = int(float(self._time_fn()) * 1000)
        with self._state_lock:
            self._notify_seq += 1
            seq = self._notify_seq
        return enqueue_feishu_notice(
            queue_dir=self.feishu_queue_dir,
            wake_sock=self.feishu_wake_sock,
            kind=kind,
            severity=severity,
            title=title,
            summary=summary,
            details=details,
            dedupe_key=dedupe_key,
            now_sec=now_sec,
            ts_ms=ts_ms,
            seq=seq,
            max_summary_len=420,
            max_dedupe_len=140,
            max_detail_len=480,
            special_detail_limits={"checks_text": 1200},
            redact_fn=_redact_all,
            socket_cls=socket.socket,
        )

    def _build_checklist(
        self,
        *,
        rc: dict[str, Any],
        fb: dict[str, Any],
        power: dict[str, Any],
        pending_count: int,
        enabled: bool,
        strong_notify: bool,
        stayawake_overridden: bool,
        auto_heal_remote: bool = False,
        now: int,
    ) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []

        # 1. StayAwake
        stay_on = bool(fb.get("stay_awake"))
        caff_pid = fb.get("caffeinate_pid")
        if stay_on:
            checks.append(
                {
                    "id": "stayawake",
                    "label": "锁屏防休眠",
                    "status": "pass",
                    "detail": f"caffeinate 运行中{f' (PID {caff_pid})' if caff_pid else ''} · 锁屏不断网",
                }
            )
        elif stayawake_overridden and enabled:
            checks.append(
                {
                    "id": "stayawake",
                    "label": "锁屏防休眠",
                    "status": "warn",
                    "detail": "已被手动关闭；若需锁屏继续运行请重新开启防休眠",
                }
            )
        elif not fb.get("installed") or not fb.get("cli_bin"):
            checks.append(
                {
                    "id": "stayawake",
                    "label": "锁屏防休眠",
                    "status": "fail" if enabled else "idle",
                    "detail": "未检测到 agy-feishu 脚本，无法托管 caffeinate",
                }
            )
        else:
            checks.append(
                {
                    "id": "stayawake",
                    "label": "锁屏防休眠",
                    "status": "fail" if enabled else "idle",
                    "detail": "未开启（点击「离开一会」时将自动拉起 caffeinate）",
                }
            )

        # 2. Power & Lid advisory
        if power.get("on_ac") is True:
            checks.append(
                {
                    "id": "power",
                    "label": "电源与合盖",
                    "status": "pass",
                    "detail": f"{power.get('label', 'AC 电源')} · 请用 ⌃⌘Q 锁屏，勿合上电脑盖子",
                }
            )
        elif power.get("on_ac") is False:
            checks.append(
                {
                    "id": "power",
                    "label": "电源与合盖",
                    "status": "warn",
                    "detail": f"{power.get('label', '电池供电')} · 长时间离开建议插电，且勿合盖",
                }
            )
        else:
            checks.append(
                {
                    "id": "power",
                    "label": "电源与合盖",
                    "status": "info",
                    "detail": "请使用 ⌃⌘Q 锁屏保持运行，勿合盖引发硬件休眠",
                }
            )

        # 3. Remote Control (On-Demand aware)
        rc_running = bool(rc.get("running"))
        rc_cloud = rc.get("cloud_connected")
        rc_status = str(rc.get("status") or ("running" if rc_running else "stopped"))
        rc_inst = str(rc.get("instance_name") or "").strip()
        rc_conns = rc.get("outbound_conns")
        rc_ar = rc.get("auto_reconnect") or {}
        if not rc.get("installed", True):
            checks.append(
                {
                    "id": "remote",
                    "label": "Remote 隧道",
                    "status": "fail" if (enabled and auto_heal_remote) else "idle",
                    "detail": "未检测到 agy 可执行文件",
                }
            )
        elif rc_running and rc_cloud is True:
            conn_tag = f" · {rc_conns} 条出站连接" if rc_conns is not None else ""
            ar_tag = " · 自动重连守护中" if rc_ar.get("enabled") else " · 按需在线（用完可断开）"
            inst_lbl = rc_inst or f"PID {rc.get('pid') or '?'}"
            checks.append(
                {
                    "id": "remote",
                    "label": "Remote 隧道",
                    "status": "pass",
                    "detail": f"云端已连接 ({inst_lbl}{conn_tag}){ar_tag}",
                }
            )
        elif rc_running and rc_cloud is None:
            checks.append(
                {
                    "id": "remote",
                    "label": "Remote 隧道",
                    "status": "warn",
                    "detail": f"进程运行中 (PID {rc.get('pid') or '?'}) · 云端 WebChannel 握手确认中",
                }
            )
        elif rc_status == "stopped" and not rc_running:
            checks.append(
                {
                    "id": "remote",
                    "label": "Remote 隧道",
                    "status": "fail" if (enabled and auto_heal_remote) else "idle",
                    "detail": (
                        "已停止（已启用自动拉起，请排查 agy remote-control）"
                        if (enabled and auto_heal_remote)
                        else "按需连接 · 当前未开启（需要时点飞书「连接 Remote」即可）"
                    ),
                }
            )
        else:
            err_hint = _redact_all(str(rc.get("error") or rc.get("cloud_reason") or rc.get("state_label") or "未连接"))[:140]
            checks.append(
                {
                    "id": "remote",
                    "label": "Remote 隧道",
                    "status": "fail" if (enabled and auto_heal_remote) else "warn",
                    "detail": f"断连/异常: {err_hint}",
                }
            )

        # 4. Feishu Bridge
        fb_running = bool(fb.get("running"))
        fb_ws = bool(fb.get("ws_connected"))
        fb_cfg = fb.get("config") or {}
        fb_paired = bool(fb_cfg.get("owner_paired"))
        if not fb.get("installed"):
            checks.append(
                {
                    "id": "feishu",
                    "label": "飞书桥接",
                    "status": "fail" if enabled else "idle",
                    "detail": "未部署 agy-feishu-bridge",
                }
            )
        elif fb_running and fb_ws and fb_paired:
            checks.append(
                {
                    "id": "feishu",
                    "label": "飞书桥接",
                    "status": "pass",
                    "detail": f"WS 长连接在线 · 已配对主人 ({fb_cfg.get('brand_label') or '飞书'})",
                }
            )
        elif fb_running and fb_ws:
            checks.append(
                {
                    "id": "feishu",
                    "label": "飞书桥接",
                    "status": "warn",
                    "detail": "WS 已连，但尚未在飞书发 /pair 完成主人配对",
                }
            )
        else:
            err_fb = _redact_all(str(fb.get("error") or fb.get("state_label") or "WS 未连"))[:140]
            checks.append(
                {
                    "id": "feishu",
                    "label": "飞书桥接",
                    "status": "fail" if enabled else "warn",
                    "detail": f"未就绪: {err_fb}",
                }
            )

        # 5. Strong Approval Alerts
        if enabled and strong_notify:
            if pending_count > 0:
                checks.append(
                    {
                        "id": "approvals",
                        "label": "确认强提醒",
                        "status": "warn",
                        "detail": f"当前已有 {pending_count} 个待审批操作，已立即触发飞书强提醒！",
                    }
                )
            else:
                checks.append(
                    {
                        "id": "approvals",
                        "label": "确认强提醒",
                        "status": "pass",
                        "detail": "2.5s 极速巡检 + iTerm/tmux 屏幕双保险监控中",
                    }
                )
        elif enabled:
            checks.append(
                {
                    "id": "approvals",
                    "label": "确认强提醒",
                    "status": "warn",
                    "detail": "强提醒开关已关闭（仅 Watchdog 默认提示）",
                }
            )
        else:
            checks.append(
                {
                    "id": "approvals",
                    "label": "确认强提醒",
                    "status": "idle",
                    "detail": "开启离开模式后将自动毫秒级推送红色确认卡片与超时催办",
                }
            )

        statuses = [c["status"] for c in checks]
        if not enabled:
            overall = "idle"
        elif "fail" in statuses:
            overall = "error"
        elif "warn" in statuses:
            overall = "warn"
        else:
            overall = "ok"

        return {
            "overall": overall,
            "checks": checks,
            "power": power,
            "pending_count": max(0, int(pending_count)),
            "checked_at": int(now),
        }

    def get_snapshot(
        self,
        *,
        rc_info: dict[str, Any] | None = None,
        fb_info: dict[str, Any] | None = None,
        pending_count: int | None = None,
        now_sec: int | None = None,
    ) -> dict[str, Any]:
        """Fast, lock-safe status dictionary embedded into /api/stats and /api/away-mode."""
        now = int(now_sec if now_sec is not None else self._time_fn())
        with self._state_lock:
            s = self._state
            raw_chk = s.get("last_checklist") or {}
            chk_copy = {
                "overall": raw_chk.get("overall", "idle"),
                "checks": [dict(c) for c in (raw_chk.get("checks") or [])],
                "power": dict(
                    raw_chk.get("power")
                    or {"on_ac": None, "source": "unknown", "battery_pct": None, "label": "未检测"}
                ),
                "pending_count": int(raw_chk.get("pending_count") or 0),
                "checked_at": int(raw_chk.get("checked_at") or 0),
            }
            st = {
                "enabled": bool(s.get("enabled")),
                "activation_id": int(s.get("activation_id") or 0),
                "entered_at": int(s.get("entered_at") or 0),
                "exited_at": int(s.get("exited_at") or 0),
                "previous_stay_awake": bool(s.get("previous_stay_awake", False)),
                "stayawake_user_overridden": bool(s.get("stayawake_user_overridden", False)),
                "config": dict(s.get("config") or {}),
                "stats": dict(s.get("stats") or {}),
                "last_checklist": chk_copy,
            }
            tracked_cnt = len(self._tracked_approvals)

        enabled = bool(st.get("enabled"))
        entered_at = int(st.get("entered_at") or 0)
        active_duration_sec = max(0, now - entered_at) if (enabled and entered_at > 0) else 0

        checklist = dict(st.get("last_checklist") or {})
        if rc_info is not None and fb_info is not None:
            power = checklist.get("power") or {"on_ac": None, "source": "unknown", "battery_pct": None, "label": "未检测"}
            eff_pending = pending_count if pending_count is not None else int(checklist.get("pending_count") or 0)
            checklist = self._build_checklist(
                rc=rc_info,
                fb=fb_info,
                power=power,
                pending_count=eff_pending,
                enabled=enabled,
                strong_notify=bool(st["config"].get("strong_approval_notify", True)),
                stayawake_overridden=bool(st.get("stayawake_user_overridden", False)),
                auto_heal_remote=bool(st["config"].get("auto_heal_remote", False)),
                now=int(checklist.get("checked_at") or now),
            )

        return {
            "enabled": enabled,
            "activation_id": int(st.get("activation_id") or 0),
            "entered_at": entered_at,
            "exited_at": int(st.get("exited_at") or 0),
            "active_duration_sec": active_duration_sec,
            "previous_stay_awake": bool(st.get("previous_stay_awake", False)),
            "stayawake_user_overridden": bool(st.get("stayawake_user_overridden", False)),
            "tracked_pending_count": tracked_cnt,
            "config": dict(st.get("config") or {}),
            "stats": dict(st.get("stats") or {}),
            "checklist": checklist,
        }

    def _poll_remote_until_connected(self, rc: dict[str, Any]) -> dict[str, Any]:
        cur = rc
        if cur.get("running") and cur.get("cloud_connected") is True:
            return cur
        if not cur.get("running"):
            return cur
        for _ in range(self.VERIFY_HEAL_POLLS):
            self._sleep_fn(self.VERIFY_HEAL_STEP_SEC)
            cur = self.rc_monitor.collect(force_refresh=True, now_sec=int(self._time_fn()))
            if cur.get("cloud_connected") is True:
                return cur
            if cur.get("cloud_connected") is False or not cur.get("running"):
                return cur
        return cur

    def _run_preflight_and_heal(
        self,
        *,
        auto_heal: bool,
        pending_approvals: list[dict[str, Any]],
        now: int,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], int]:
        """Verify StayAwake, Feishu Bridge, Remote Control, and Power Source; heal if auto_heal."""
        with self._state_lock:
            cfg = dict(self._state["config"])
            enabled = bool(self._state["enabled"])
            overridden = bool(self._state.get("stayawake_user_overridden", False))

        heals_delta = 0
        stay_heals_delta = 0

        fb = self.fb_monitor.collect(force_refresh=True, now_sec=now)
        if auto_heal and enabled:
            if not fb.get("stay_awake") and not overridden and fb.get("cli_bin"):
                res_stay = self.fb_monitor.toggle("stayawake_on")
                if res_stay.get("feishu_bridge"):
                    fb = res_stay["feishu_bridge"]
                else:
                    fb = self.fb_monitor.collect(force_refresh=True, now_sec=int(self._time_fn()))
                if res_stay.get("ok") and fb.get("stay_awake"):
                    stay_heals_delta += 1

            if cfg.get("auto_heal_feishu", True) and fb.get("installed") and fb.get("cli_bin"):
                fb_bad = (not fb.get("running")) or (not fb.get("ws_connected")) or (fb.get("status") == "degraded")
                if fb_bad:
                    act_fb = "start" if not fb.get("running") else "restart"
                    res_fb = self.fb_monitor.toggle(act_fb)
                    fb = res_fb.get("feishu_bridge") or self.fb_monitor.collect(force_refresh=True)
                    if not fb.get("ws_connected") and fb.get("running"):
                        for _ in range(3):
                            self._sleep_fn(0.5)
                            fb = self.fb_monitor.collect(force_refresh=True, now_sec=int(self._time_fn()))
                            if fb.get("ws_connected"):
                                break

        rc = self.rc_monitor.collect(force_refresh=True, now_sec=now)
        if auto_heal and enabled and cfg.get("auto_heal_remote", False) and rc.get("installed", True):
            rc_ar = rc.get("auto_reconnect") or {}
            if not rc_ar.get("enabled") or not rc_ar.get("feishu_notify_enabled"):
                self.rc_monitor.update_config(
                    auto_reconnect_enabled=True,
                    feishu_notify_enabled=True,
                )
                rc = self.rc_monitor.collect(force_refresh=True, now_sec=int(self._time_fn()))
                rc_ar = rc.get("auto_reconnect") or {}

            last_opts = rc_ar.get("last_start_options") or {}
            sess_opt = bool(last_opts.get("session", False))
            name_opt = str(last_opts.get("name") or "")

            if rc_ar.get("circuit_open"):
                res_rc = self.rc_monitor.reset_breaker_and_reconnect(session=sess_opt, name=name_opt)
                rc = self._poll_remote_until_connected(res_rc.get("remote_control") or self.rc_monitor.collect(force_refresh=True))
                if res_rc.get("ok"):
                    heals_delta += 1
            elif not rc.get("running"):
                res_rc = self.rc_monitor.toggle("start", session=sess_opt, name=name_opt)
                rc = self._poll_remote_until_connected(res_rc.get("remote_control") or self.rc_monitor.collect(force_refresh=True))
                if res_rc.get("ok"):
                    heals_delta += 1
            elif rc.get("cloud_connected") is False or rc.get("status") == "degraded":
                res_rc = self.rc_monitor.reconnect(session=sess_opt, name=name_opt)
                rc = self._poll_remote_until_connected(res_rc.get("remote_control") or self.rc_monitor.collect(force_refresh=True))
                if res_rc.get("ok"):
                    heals_delta += 1
            elif rc.get("running") and rc.get("cloud_connected") is None:
                rc = self._poll_remote_until_connected(rc)

        power = self._power_probe_fn()
        chk_now = int(self._time_fn())
        checklist = self._build_checklist(
            rc=rc,
            fb=fb,
            power=power,
            pending_count=len(pending_approvals),
            enabled=enabled,
            strong_notify=bool(cfg.get("strong_approval_notify", True)),
            stayawake_overridden=overridden,
            auto_heal_remote=bool(cfg.get("auto_heal_remote", False)),
            now=chk_now,
        )

        with self._state_lock:
            base_rec = int(self._state.get("baseline_rc_reconnects") or 0)
            cur_rec = int((rc.get("auto_reconnect") or {}).get("total_reconnects") or 0)
            cur_enabled = bool(self._state.get("enabled"))
            auto_delta = max(0, cur_rec - base_rec) if cur_enabled else 0
            eff_heals = max(int(self._state["stats"]["remote_heals_during_away"]) + heals_delta, auto_delta)
            self._state["stats"]["remote_heals_during_away"] = eff_heals
            self._state["stats"]["stayawake_heals"] += stay_heals_delta
            self._state["stats"]["last_check_at"] = chk_now
            if auto_heal or cur_enabled == enabled:
                self._state["last_checklist"] = checklist
            self._save_state_locked()

        return checklist, rc, fb, heals_delta

    def enter(
        self,
        *,
        pending_approvals: list[dict[str, Any]] | None = None,
        suppress_feishu_notify: bool = False,
    ) -> dict[str, Any]:
        """Activate Away Mode: enable lock-screen StayAwake, verify/heal Remote & Feishu, push phone proof card."""
        pend = list(pending_approvals or [])
        with self._transition_lock:
            now = int(self._time_fn())
            with self._state_lock:
                was_enabled = bool(self._state.get("enabled"))

            if not was_enabled:
                fb_before = self.fb_monitor.collect(force_refresh=True, now_sec=now)
                rc_before = self.rc_monitor.collect(force_refresh=True, now_sec=now)
                rc_ar_before = rc_before.get("auto_reconnect") or {}
                with self._state_lock:
                    self._state["enabled"] = True
                    self._state["activation_id"] = int(self._state.get("activation_id") or 0) + 1
                    self._state["entered_at"] = now
                    self._state["exited_at"] = 0
                    self._state["baseline_rc_reconnects"] = max(
                        0, int(rc_ar_before.get("total_reconnects") or 0)
                    )
                    self._state["previous_stay_awake"] = bool(fb_before.get("stay_awake"))
                    self._state["previous_rc_auto_reconnect"] = (
                        bool(rc_ar_before["enabled"]) if "enabled" in rc_ar_before else None
                    )
                    self._state["previous_rc_feishu_notify"] = (
                        bool(rc_ar_before["feishu_notify_enabled"])
                        if "feishu_notify_enabled" in rc_ar_before
                        else None
                    )
                    self._state["stayawake_user_overridden"] = False
                    self._state["stats"]["approvals_alerted"] = 0
                    self._state["stats"]["approval_repeats_sent"] = 0
                    self._state["stats"]["remote_heals_during_away"] = 0
                    self._state["stats"]["remote_disconnect_alerts"] = 0
                    self._state["stats"]["stayawake_heals"] = 0
                    self._state["stats"]["last_remote_warn_at"] = 0
                    self._state["stats"]["last_summary"] = ""
                    self._tracked_approvals.clear()
                    self._remote_down_since = 0
                    self._last_remote_warn_at = 0
                    self._save_state_locked()

            checklist, rc, fb, _ = self._run_preflight_and_heal(
                auto_heal=True,
                pending_approvals=pend,
                now=now,
            )

            with self._state_lock:
                act_id = int(self._state.get("activation_id") or 1)
                entered_at = int(self._state.get("entered_at") or now)

            done_now = int(self._time_fn())
            if checklist["overall"] == "ok":
                sev = "info"
                card_title = "已开启「离开一会」全套防护"
            elif checklist["overall"] == "error":
                sev = "error"
                card_title = "「离开一会」已开启（存在未就绪项）"
            else:
                sev = "warning"
                card_title = "「离开一会」已开启（含提醒事项）"

            icon_map = {"pass": "✅", "warn": "⚠️", "fail": "❌", "info": "ℹ️", "idle": "⚪"}
            checks_lines = [
                f"{icon_map.get(c['status'], '•')} {c['label']}: {c['detail']}"
                for c in checklist["checks"]
            ]
            checks_text = "\n".join(checks_lines)

            summary_parts = [
                "锁屏（⌃⌘Q）后电脑将保持运转，不会休眠断网（请勿合上笔记本盖子）。",
            ]
            if pend:
                summary_parts.append(f"注意：当前已有 {len(pend)} 个终端等待权限审批，请留意下一条强提醒卡片。")

            feishu_sent = False
            if not was_enabled and not suppress_feishu_notify:
                feishu_sent = self._emit_feishu(
                    kind="away_mode_enabled",
                    severity=sev,
                    title=card_title,
                    summary=" ".join(summary_parts),
                    details={
                        "activation_id": act_id,
                        "entered_at": entered_at,
                        "overall": checklist["overall"],
                        "instance_name": rc.get("instance_name") or "",
                        "pid": rc.get("pid"),
                        "outbound_conns": rc.get("outbound_conns"),
                        "caffeinate_pid": fb.get("caffeinate_pid"),
                        "stay_awake": bool(fb.get("stay_awake")),
                        "power_source": checklist["power"].get("label", ""),
                        "pending_count": len(pend),
                        "checks_text": checks_text,
                    },
                    dedupe_key=f"away_on:{act_id}:{done_now}",
                    now_sec=done_now,
                )

            if pend:
                self.process_pending_approvals(pend, now_sec=done_now)

            failed_items = [c["label"] for c in checklist["checks"] if c["status"] == "fail"]
            warn_items = [c["label"] for c in checklist["checks"] if c["status"] == "warn"]
            if failed_items:
                msg = f"离开模式已开启，但以下项目需留意: {'、'.join(failed_items)}"
            elif warn_items:
                msg = f"离开模式已开启（提示: {'、'.join(warn_items)}）"
            elif rc.get("running") and rc.get("cloud_connected") is True:
                msg = "离开模式已全面就绪：防休眠已开 · Remote 在线 · 飞书强提醒已就绪"
            else:
                msg = "离开模式已就绪：防休眠已开 · 飞书强提醒已就绪（Remote 按需连接中）"

            with self._state_lock:
                self._state["stats"]["last_summary"] = _redact_all(msg)[:260]
                self._save_state_locked()

            return {
                "ok": True,
                "action": "enter",
                "already_enabled": was_enabled,
                "feishu_confirmation_sent": feishu_sent,
                "message": msg,
                "away_mode": self.get_snapshot(
                    rc_info=rc,
                    fb_info=fb,
                    pending_count=len(pend),
                    now_sec=done_now,
                ),
                "remote_control": rc,
                "feishu_bridge": fb,
            }

    def exit(
        self,
        *,
        pending_approvals: list[dict[str, Any]] | None = None,
        suppress_feishu_notify: bool = False,
    ) -> dict[str, Any]:
        """Deactivate Away Mode and restore pre-away StayAwake / supervision settings."""
        pend = list(pending_approvals or [])
        with self._transition_lock:
            now = int(self._time_fn())
            with self._state_lock:
                was_enabled = bool(self._state.get("enabled"))
                act_id = int(self._state.get("activation_id") or 0)
                entered_at = int(self._state.get("entered_at") or now)
                prev_stay = bool(self._state.get("previous_stay_awake", False))
                prev_rc_ar = self._state.get("previous_rc_auto_reconnect")
                prev_rc_fn = self._state.get("previous_rc_feishu_notify")
                strong_notify_cfg = bool(self._state["config"].get("strong_approval_notify", True))
                auto_heal_remote_cfg = bool(self._state["config"].get("auto_heal_remote", False))
                base_rec = int(self._state.get("baseline_rc_reconnects") or 0)
                stats_snap = dict(self._state.get("stats") or {})

                self._state["enabled"] = False
                self._state["exited_at"] = now
                self._state["stayawake_user_overridden"] = False
                self._state["stats"]["last_remote_warn_at"] = 0
                self._tracked_approvals.clear()
                self._remote_down_since = 0
                self._last_remote_warn_at = 0

            stayawake_restored = False
            fb = self.fb_monitor.collect(force_refresh=True, now_sec=now)
            if was_enabled and not prev_stay and fb.get("stay_awake") and fb.get("cli_bin"):
                res_off = self.fb_monitor.toggle("stayawake_off")
                fb = res_off.get("feishu_bridge") or self.fb_monitor.collect(force_refresh=True)
                stayawake_restored = bool(res_off.get("ok") and not fb.get("stay_awake"))

            if was_enabled and (prev_rc_ar is False or prev_rc_fn is False):
                self.rc_monitor.update_config(
                    auto_reconnect_enabled=prev_rc_ar if prev_rc_ar is False else None,
                    feishu_notify_enabled=prev_rc_fn if prev_rc_fn is False else None,
                )

            rc = self.rc_monitor.collect(force_refresh=True, now_sec=int(self._time_fn()))
            cur_rec = int((rc.get("auto_reconnect") or {}).get("total_reconnects") or 0)
            if was_enabled:
                stats_snap["remote_heals_during_away"] = max(
                    int(stats_snap.get("remote_heals_during_away") or 0),
                    max(0, cur_rec - base_rec),
                )
            power = self._power_probe_fn()
            done_now = int(self._time_fn())

            checklist = self._build_checklist(
                rc=rc,
                fb=fb,
                power=power,
                pending_count=len(pend),
                enabled=False,
                strong_notify=strong_notify_cfg,
                stayawake_overridden=False,
                auto_heal_remote=auto_heal_remote_cfg,
                now=done_now,
            )
            dur_sec = max(0, done_now - entered_at) if (was_enabled and entered_at > 0) else 0
            dur_str = _fmt_dur_cn(dur_sec)
            msg = (
                f"已结束离开模式（共离开 {dur_str} · 强提醒 {int(stats_snap.get('approvals_alerted') or 0)} 次"
                f" · Remote 恢复 {int(stats_snap.get('remote_heals_during_away') or 0)} 次）"
                if was_enabled
                else "离开模式当前处于关闭状态"
            )
            if stayawake_restored:
                msg += " · 已恢复正常防休眠策略 (StayAwake OFF)"

            with self._state_lock:
                self._state["stats"]["remote_heals_during_away"] = int(
                    stats_snap.get("remote_heals_during_away") or 0
                )
                self._state["stats"]["last_check_at"] = done_now
                self._state["stats"]["last_summary"] = _redact_all(msg)[:260]
                self._state["last_checklist"] = checklist
                self._save_state_locked()

            feishu_sent = False
            if was_enabled and not suppress_feishu_notify:
                feishu_sent = self._emit_feishu(
                    kind="away_mode_disabled",
                    severity="info",
                    title="已结束「离开一会」模式 · 欢迎回来",
                    summary=(
                        f"本次离开时长 {dur_str}；期间发送强提醒 {int(stats_snap.get('approvals_alerted') or 0)} 次，"
                        f"Remote 自动恢复 {int(stats_snap.get('remote_heals_during_away') or 0)} 次。"
                        + (" 防休眠已恢复关闭。" if stayawake_restored else "")
                    ),
                    details={
                        "activation_id": act_id,
                        "duration_sec": dur_sec,
                        "duration_label": dur_str,
                        "approvals_alerted": int(stats_snap.get("approvals_alerted") or 0),
                        "remote_heals": int(stats_snap.get("remote_heals_during_away") or 0),
                        "stayawake_restored": stayawake_restored,
                    },
                    dedupe_key=f"away_off:{act_id}:{done_now}",
                    now_sec=done_now,
                )

            return {
                "ok": True,
                "action": "exit",
                "was_enabled": was_enabled,
                "feishu_confirmation_sent": feishu_sent,
                "stayawake_restored": stayawake_restored,
                "message": msg,
                "away_mode": self.get_snapshot(
                    rc_info=rc,
                    fb_info=fb,
                    pending_count=len(pend),
                    now_sec=done_now,
                ),
                "remote_control": rc,
                "feishu_bridge": fb,
            }

    def check(
        self,
        *,
        auto_heal: bool | None = None,
        pending_approvals: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run an explicit pre-flight / health verification (healing only when Away Mode is ON unless auto_heal=True)."""
        pend = list(pending_approvals or [])
        with self._state_lock:
            enabled = bool(self._state.get("enabled"))
        eff_heal = enabled if auto_heal is None else bool(auto_heal)

        def _do_check() -> dict[str, Any]:
            now = int(self._time_fn())
            checklist, rc, fb, _ = self._run_preflight_and_heal(
                auto_heal=eff_heal,
                pending_approvals=pend,
                now=now,
            )
            done_now = int(self._time_fn())
            failed = [c["label"] for c in checklist["checks"] if c["status"] == "fail"]
            warned = [c["label"] for c in checklist["checks"] if c["status"] == "warn"]
            if failed:
                msg = f"自检发现异常项: {'、'.join(failed)}"
            elif warned:
                msg = f"自检完成，有注意项: {'、'.join(warned)}"
            elif rc.get("running") and rc.get("cloud_connected") is True:
                msg = "自检通过：防休眠、Remote 隧道、飞书长连接全部正常"
            else:
                msg = "自检通过：防休眠与飞书长连接正常（Remote 处于按需待命状态）"
            return {
                "ok": True,
                "action": "check",
                "message": msg,
                "away_mode": self.get_snapshot(
                    rc_info=rc,
                    fb_info=fb,
                    pending_count=len(pend),
                    now_sec=done_now,
                ),
                "remote_control": rc,
                "feishu_bridge": fb,
            }

        if eff_heal:
            with self._transition_lock:
                return _do_check()
        return _do_check()

    def update_config(
        self,
        *,
        strong_approval_notify: bool | None = None,
        approval_repeat_sec: int | None = None,
        approval_max_repeats: int | None = None,
        auto_heal_remote: bool | None = None,
        auto_heal_feishu: bool | None = None,
    ) -> dict[str, Any]:
        now = int(self._time_fn())
        with self._state_lock:
            cfg = self._state["config"]
            if strong_approval_notify is not None:
                cfg["strong_approval_notify"] = bool(strong_approval_notify)
            if approval_repeat_sec is not None:
                cfg["approval_repeat_sec"] = self._clamp_int(approval_repeat_sec, 120, 30, 600)
            if approval_max_repeats is not None:
                cfg["approval_max_repeats"] = self._clamp_int(approval_max_repeats, 4, 1, 10)
            if auto_heal_remote is not None:
                cfg["auto_heal_remote"] = bool(auto_heal_remote)
            if auto_heal_feishu is not None:
                cfg["auto_heal_feishu"] = bool(auto_heal_feishu)
            self._save_state_locked()

        return {
            "ok": True,
            "action": "config",
            "message": "离开模式策略已保存",
            "away_mode": self.get_snapshot(now_sec=now),
        }

    def process_pending_approvals(
        self,
        pending_approvals: list[dict[str, Any]],
        now_sec: int | None = None,
    ) -> int:
        """Emit fast, strong Feishu reminders for pending tool confirmations while Away Mode is ON."""
        now = int(now_sec if now_sec is not None else self._time_fn())
        with self._state_lock:
            enabled = bool(self._state.get("enabled"))
            cfg = dict(self._state["config"])
            if not enabled or not cfg.get("strong_approval_notify", True):
                if not pending_approvals and self._tracked_approvals:
                    self._tracked_approvals.clear()
                return 0

            repeat_sec = int(cfg.get("approval_repeat_sec") or 120)
            max_repeats = int(cfg.get("approval_max_repeats") or 4)

            active_keys: set[tuple[str, int]] = set()
            to_send: list[tuple[dict[str, Any], int]] = []

            for item in pending_approvals or []:
                cid = str(item.get("conv_id") or item.get("root_id") or "").strip()
                step_idx = int(item.get("step_idx") or 0)
                if not cid:
                    continue
                k = (cid, step_idx)
                active_keys.add(k)
                tr = self._tracked_approvals.get(k)
                if tr is None:
                    self._tracked_approvals[k] = {
                        "first_seen_at": now,
                        "last_sent_at": now,
                        "remind_count": 1,
                    }
                    self._state["stats"]["approvals_alerted"] += 1
                    to_send.append((dict(item), 1))
                else:
                    cnt = int(tr.get("remind_count") or 1)
                    last_at = int(tr.get("last_sent_at") or 0)
                    if cnt < max_repeats and (now - last_at) >= repeat_sec:
                        cnt += 1
                        tr["remind_count"] = cnt
                        tr["last_sent_at"] = now
                        self._state["stats"]["approvals_alerted"] += 1
                        self._state["stats"]["approval_repeats_sent"] += 1
                        to_send.append((dict(item), cnt))

            for old_k in list(self._tracked_approvals.keys()):
                if old_k not in active_keys:
                    self._tracked_approvals.pop(old_k, None)

            if to_send:
                self._save_state_locked()

        dispatched = 0
        for item, remind_n in to_send:
            tool = str(item.get("tool_name") or "Tool Confirmation")
            title_txt = str(item.get("title") or item.get("short_id") or item.get("conv_id", "")[:8])
            ws_short = str(item.get("workspace_short") or "")
            step_idx = int(item.get("step_idx") or 0)
            surfaced_at = int(item.get("surfaced_at") or now)
            wait_s = max(int(item.get("wait_sec") or 0), max(0, now - surfaced_at))
            cid = str(item.get("conv_id") or "")
            rid = str(item.get("root_id") or cid)

            head_prefix = f"【强提醒·第{remind_n}次】" if remind_n > 1 else "【强提醒】"
            card_title = f"{head_prefix}需要确认操作 · {tool}"
            summary = (
                f"会话「{title_txt}」{f' ({ws_short}) ' if ws_short else ' '}已暂停在 {tool} (Step {step_idx})，"
                f"已等待 {_fmt_dur_cn(wait_s)}。请尽快在飞书卡片确认批准或拒绝以继续执行。"
            )
            ok = self._emit_feishu(
                kind="away_pending_approval",
                severity="error",
                title=card_title,
                summary=summary,
                details={
                    "conv_id": cid,
                    "root_id": rid,
                    "cwd": str(item.get("cwd") or ""),
                    "workspace_short": ws_short,
                    "session_title": title_txt,
                    "tool_name": tool,
                    "step_idx": step_idx,
                    "wait_sec": wait_s,
                    "remind_count": remind_n,
                    "urgent": True,
                },
                dedupe_key=f"away_appr:{cid}:{step_idx}:r{remind_n}",
                now_sec=now,
            )
            if ok:
                dispatched += 1
        return dispatched

    def monitor_tick(
        self,
        *,
        pending_approvals: list[dict[str, Any]] | None = None,
        now_sec: int | None = None,
    ) -> dict[str, Any] | None:
        """Periodic vigilance tick when Away Mode is ON: auto-heal StayAwake/Feishu and warn on persistent Remote failure."""
        if not self.enable_probe:
            return None
        with self._state_lock:
            if not self._state.get("enabled"):
                return None
            cfg = dict(self._state["config"])
            overridden = bool(self._state.get("stayawake_user_overridden", False))

        if not self._transition_lock.acquire(blocking=False):
            return None
        try:
            now = int(now_sec if now_sec is not None else self._time_fn())
            pend = list(pending_approvals or [])
            stay_healed = False

            fb = self.fb_monitor.collect(force_refresh=True, now_sec=now)
            if not fb.get("stay_awake") and not overridden and fb.get("cli_bin"):
                res_stay = self.fb_monitor.toggle("stayawake_on")
                fb = res_stay.get("feishu_bridge") or self.fb_monitor.collect(force_refresh=True)
                if res_stay.get("ok") and fb.get("stay_awake"):
                    stay_healed = True

            if cfg.get("auto_heal_feishu", True) and fb.get("installed") and fb.get("cli_bin"):
                fb_bad = (not fb.get("running")) or (not fb.get("ws_connected")) or (fb.get("status") == "degraded")
                if fb_bad and (now - self._last_feishu_heal_at) >= self.FEISHU_HEAL_COOLDOWN_SEC:
                    self._last_feishu_heal_at = now
                    res_fb = self.fb_monitor.toggle("start" if not fb.get("running") else "restart")
                    fb = res_fb.get("feishu_bridge") or self.fb_monitor.collect(force_refresh=True)

            rc = self.rc_monitor.collect(force_refresh=False, now_sec=now)
            rc_ar = rc.get("auto_reconnect") or {}
            auto_heal_rc = bool(cfg.get("auto_heal_remote", False))
            rc_status = str(rc.get("status") or ("running" if rc.get("running") else "stopped"))
            rc_unhealthy = (
                rc.get("installed", True)
                and not rc_ar.get("user_stopped")
                and (
                    rc_status == "degraded"
                    or rc.get("cloud_connected") is False
                    or (auto_heal_rc and not rc.get("running"))
                )
            )
            emit_warn = False
            warn_reason = ""
            if rc_unhealthy:
                if self._remote_down_since == 0:
                    self._remote_down_since = now
                down_dur = now - self._remote_down_since
                should_warn = (
                    not rc_ar.get("circuit_open")
                    and down_dur >= self.REMOTE_WARN_PERSIST_SEC
                    and (now - self._last_remote_warn_at) >= self.REMOTE_WARN_COOLDOWN_SEC
                )
                if should_warn:
                    self._last_remote_warn_at = now
                    emit_warn = True
                    warn_reason = _redact_all(
                        str(rc.get("cloud_reason") or rc.get("error") or rc.get("state_label") or "Remote 断连")
                    )[:220]
            else:
                self._remote_down_since = 0

            power = self._power_probe_fn()
            chk_now = int(self._time_fn())
            checklist = self._build_checklist(
                rc=rc,
                fb=fb,
                power=power,
                pending_count=len(pend),
                enabled=True,
                strong_notify=bool(cfg.get("strong_approval_notify", True)),
                stayawake_overridden=overridden,
                auto_heal_remote=auto_heal_rc,
                now=chk_now,
            )

            with self._state_lock:
                base_rec = int(self._state.get("baseline_rc_reconnects") or 0)
                cur_rec = int((rc.get("auto_reconnect") or {}).get("total_reconnects") or 0)
                auto_delta = max(0, cur_rec - base_rec)
                if auto_delta > int(self._state["stats"].get("remote_heals_during_away") or 0):
                    self._state["stats"]["remote_heals_during_away"] = auto_delta
                if stay_healed:
                    self._state["stats"]["stayawake_heals"] += 1
                if emit_warn:
                    self._state["stats"]["remote_disconnect_alerts"] += 1
                    self._state["stats"]["last_remote_warn_at"] = int(self._last_remote_warn_at)
                self._state["stats"]["last_check_at"] = chk_now
                self._state["last_checklist"] = checklist
                self._save_state_locked()

            if emit_warn:
                warn_summary = (
                    f"离开期间检测到 Remote 隧道异常（{warn_reason}），自动重连守护正在尝试恢复中。"
                    if rc_ar.get("enabled")
                    else f"检测到 Remote 隧道异常断开（{warn_reason}）；如当前需使用网页端，可点下方「连接/重连 Remote」，暂不使用可忽略或断开。"
                )
                self._emit_feishu(
                    kind="away_health_warning",
                    severity="error",
                    title="【离开模式告警】Remote Control 持续未连接",
                    summary=warn_summary,
                    details={
                        "reason": rc.get("cloud_state") or rc.get("status") or "disconnected",
                        "instance_name": rc.get("instance_name") or "",
                        "pid": rc.get("pid"),
                        "outbound_conns": rc.get("outbound_conns"),
                        "consecutive_failures": rc_ar.get("consecutive_failures", 0),
                    },
                    dedupe_key="away_rc_warn",
                    now_sec=chk_now,
                )

            return {"checked_at": chk_now, "stay_healed": stay_healed, "remote_warn": emit_warn}
        finally:
            self._transition_lock.release()
