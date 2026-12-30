"""Monitoring and start/stop control for the `agy remote-control` daemon."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from typing import Any, Callable

from .utils import (
    enqueue_feishu_notice,
    parse_etime_seconds,
    redact_all_text as _redact_all,
    resolve_default_data_dir,
    run_cmd_pg,
)


CmdRunner = Callable[[list[str], float], tuple[int, str, str]]

_DAEMON_STATE_RE = re.compile(r"^\s*Daemon\s+state\s*=\s*(\S+)\s*$", re.IGNORECASE)
_DAEMON_PID_RE = re.compile(r"^\s*Daemon\s+pid\s*=\s*(\d+)\s*$", re.IGNORECASE)
_DAEMON_STATUS_RE = re.compile(r"^\s*Daemon\s+status\s*:\s*(.+?)\s*$", re.IGNORECASE)
_LOGS_PATH_RE = re.compile(r"^\s*Logs\s*:\s*(.+?)\s*$", re.IGNORECASE)
_INSTANCE_LINE_RE = re.compile(
    r"^\s*Instance\s+name\s*:\s*([A-Za-z0-9][A-Za-z0-9._-]{1,127})(?:\s*\([^)]*?(https?://[^\s)]+)[^)]*\))?",
    re.IGNORECASE,
)
_LAUNCHCTL_PID_RE = re.compile(r'"PID"\s*=\s*(\d+)\s*;')
_LAUNCHCTL_EXIT_RE = re.compile(r'"LastExitStatus"\s*=\s*(\d+)\s*;')
_VALID_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CLI_LOG_FILE_RE = re.compile(r"(/[^\r\n]*?/cli-\d+_\d+\.log)\s*$")
_TCP_LINE_RE = re.compile(r"\bTCP\s+(\S+)\s+\((\w+)\)\s*$")
_GLOG_TS_RE = re.compile(r"^[IWEF](\d{2})(\d{2})\s+(\d{2}:\d{2}:\d{2})")


def resolve_agy_binary(explicit_bin: str | None = None) -> str | None:
    """Resolve the `agy` CLI executable path on macOS."""
    cands: list[str] = []
    if explicit_bin:
        cands.append(os.path.expanduser(explicit_bin))
    which_hit = shutil.which("agy")
    if which_hit:
        cands.append(which_hit)
    cands.extend(
        [
            os.path.expanduser("~/.local/bin/agy"),
            "/usr/local/bin/agy",
            "/opt/homebrew/bin/agy",
        ]
    )
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def _default_cmd_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
    return run_cmd_pg(argv, timeout=timeout, timeout_label="command timed out")


class RemoteControlMonitor:
    """Thread-safe telemetry monitor & Start/Stop controller for `agy remote-control`."""

    DEFAULT_LAUNCHD_LABEL = "com.google.antigravity-cli-daemon"
    DEFAULT_LOG_PATH = os.path.expanduser("~/Library/Logs/antigravity-cli-daemon.log")
    DEFAULT_PORTAL_URL = "https://antigravity.google.com"
    DEFAULT_CONFIG_PATH = os.path.join(
        resolve_default_data_dir(),
        "remote_control_config.json",
    )
    DEFAULT_FEISHU_QUEUE_DIR = os.path.expanduser("~/.gemini/feishu_bridge/queue")
    DEFAULT_FEISHU_WAKE_SOCK = os.path.expanduser("~/.gemini/feishu_bridge/run/wake.sock")

    TERMINAL_ISSUES = frozenset({"auth_lost", "process_crashed"})
    STARTUP_GRACE_SEC = 30
    UNHEALTHY_STRIKES_REQUIRED = 2
    BACKOFF_SCHEDULE_SEC = (30, 120, 300, 600)
    MAX_CONSECUTIVE_FAILURES = 5
    RELAPSE_WINDOW_SEC = 300
    STABLE_RESET_SEC = 300
    VERIFY_MAX_POLLS = 6
    VERIFY_POLL_INTERVAL_SEC = 2.0
    FEISHU_RECOVER_COOLDOWN_SEC = 300

    def __init__(
        self,
        agy_bin: str | None = None,
        log_path: str | None = None,
        launchctl_label: str = DEFAULT_LAUNCHD_LABEL,
        cmd_runner: CmdRunner | None = None,
        cache_ttl_sec: float = 10.0,
        enable_probe: bool = True,
        config_path: str | None = None,
        feishu_queue_dir: str | None = None,
        feishu_wake_sock: str | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self._explicit_agy_bin = agy_bin
        self.log_path = os.path.expanduser(log_path) if log_path else self.DEFAULT_LOG_PATH
        self.launchctl_label = launchctl_label
        self._cmd_runner = cmd_runner or _default_cmd_runner
        self.cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self.enable_probe = enable_probe
        self._sleep_fn = sleep_fn or time.sleep
        self._time_fn = time_fn or time.time

        if config_path is not None:
            self.config_path = os.path.expanduser(config_path) if config_path else ""
        elif cmd_runner is None and enable_probe:
            self.config_path = self.DEFAULT_CONFIG_PATH
        else:
            self.config_path = ""

        if feishu_queue_dir is not None:
            self.feishu_queue_dir = os.path.expanduser(feishu_queue_dir) if feishu_queue_dir else ""
        elif cmd_runner is None and enable_probe:
            self.feishu_queue_dir = self.DEFAULT_FEISHU_QUEUE_DIR
        else:
            self.feishu_queue_dir = ""

        if feishu_wake_sock is not None:
            self.feishu_wake_sock = os.path.expanduser(feishu_wake_sock) if feishu_wake_sock else ""
        elif cmd_runner is None and enable_probe:
            self.feishu_wake_sock = self.DEFAULT_FEISHU_WAKE_SOCK
        else:
            self.feishu_wake_sock = ""

        self._lock = threading.Lock()
        self._cfg_lock = threading.Lock()
        self._toggle_lock = threading.Lock()
        self._cached: dict[str, Any] | None = None
        self._cached_at: float = 0.0
        self._cache_gen: int = 0
        self._inflight_event: threading.Event | None = None

        self._config: dict[str, Any] = self._load_config()
        self._consecutive_unhealthy: int = 0
        self._stable_since_at: int = 0
        self._last_feishu_recovered_at: int = 0
        self._last_feishu_breaker_at: int = 0
        self._notify_seq: int = 0

    @classmethod
    def _default_config(cls) -> dict[str, Any]:
        return {
            "auto_reconnect_enabled": False,
            "feishu_notify_enabled": True,
            "user_stopped": False,
            "last_start_options": {"session": False, "name": ""},
            "circuit_open": False,
            "circuit_reason": "",
            "circuit_opened_at": 0,
            "consecutive_failures": 0,
            "backoff_sec": 0,
            "next_retry_at": 0,
            "last_auto_reconnect_at": 0,
            "last_auto_reconnect_ok": None,
            "last_auto_reconnect_msg": "",
            "total_auto_reconnects": 0,
        }

    def _load_config(self) -> dict[str, Any]:
        cfg = self._default_config()
        if not self.config_path or not os.path.isfile(self.config_path):
            return cfg
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return cfg
        if not isinstance(raw, dict):
            return cfg

        if "auto_reconnect_enabled" in raw:
            cfg["auto_reconnect_enabled"] = bool(raw["auto_reconnect_enabled"])
        if "feishu_notify_enabled" in raw:
            cfg["feishu_notify_enabled"] = bool(raw["feishu_notify_enabled"])
        if "user_stopped" in raw:
            cfg["user_stopped"] = bool(raw["user_stopped"])

        raw_opts = raw.get("last_start_options")
        if isinstance(raw_opts, dict):
            sess = bool(raw_opts.get("session", False))
            cand_name = str(raw_opts.get("name") or "").strip()
            if cand_name and not _VALID_NAME_RE.match(cand_name):
                cand_name = ""
            cfg["last_start_options"] = {"session": sess, "name": cand_name}

        cfg["circuit_open"] = bool(raw.get("circuit_open", False))
        cfg["circuit_reason"] = _redact_all(str(raw.get("circuit_reason") or ""))[:260]
        for int_key in (
            "circuit_opened_at",
            "consecutive_failures",
            "backoff_sec",
            "next_retry_at",
            "last_auto_reconnect_at",
            "total_auto_reconnects",
        ):
            try:
                cfg[int_key] = max(0, int(raw.get(int_key) or 0))
            except (TypeError, ValueError):
                cfg[int_key] = 0

        last_ok = raw.get("last_auto_reconnect_ok")
        cfg["last_auto_reconnect_ok"] = bool(last_ok) if isinstance(last_ok, bool) else None
        cfg["last_auto_reconnect_msg"] = _redact_all(str(raw.get("last_auto_reconnect_msg") or ""))[:220]
        return cfg

    def _save_config_locked(self) -> None:
        if not self.config_path:
            return
        parent = os.path.dirname(self.config_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{self.config_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._config, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.config_path)
            os.chmod(self.config_path, 0o600)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _auto_reconnect_snapshot(self) -> dict[str, Any]:
        with self._cfg_lock:
            cfg = dict(self._config)
            opts = dict(cfg.get("last_start_options") or {"session": False, "name": ""})
            strikes = int(self._consecutive_unhealthy)
        return {
            "enabled": bool(cfg["auto_reconnect_enabled"]),
            "feishu_notify_enabled": bool(cfg["feishu_notify_enabled"]),
            "user_stopped": bool(cfg["user_stopped"]),
            "circuit_open": bool(cfg["circuit_open"]),
            "circuit_reason": _redact_all(str(cfg["circuit_reason"]))[:260],
            "circuit_opened_at": int(cfg["circuit_opened_at"] or 0),
            "consecutive_failures": int(cfg["consecutive_failures"] or 0),
            "max_failures": self.MAX_CONSECUTIVE_FAILURES,
            "consecutive_unhealthy": strikes,
            "unhealthy_strikes_required": self.UNHEALTHY_STRIKES_REQUIRED,
            "backoff_sec": int(cfg["backoff_sec"] or 0),
            "next_retry_at": int(cfg["next_retry_at"] or 0),
            "last_attempt_at": int(cfg["last_auto_reconnect_at"] or 0),
            "last_attempt_ok": cfg["last_auto_reconnect_ok"],
            "last_attempt_msg": _redact_all(str(cfg["last_auto_reconnect_msg"]))[:220],
            "total_reconnects": int(cfg["total_auto_reconnects"] or 0),
            "last_start_options": opts,
        }

    def _sync_cached_auto_reconnect(self) -> None:
        snap = self._auto_reconnect_snapshot()
        with self._lock:
            if self._cached is not None:
                self._cached["auto_reconnect"] = snap

    def _reset_breaker_state_locked(self, *, clear_user_stopped: bool = False) -> bool:
        changed = False
        for key, target in (
            ("circuit_open", False),
            ("circuit_reason", ""),
            ("circuit_opened_at", 0),
            ("consecutive_failures", 0),
            ("backoff_sec", 0),
            ("next_retry_at", 0),
        ):
            if self._config.get(key) != target:
                self._config[key] = target
                changed = True
        if clear_user_stopped and self._config.get("user_stopped"):
            self._config["user_stopped"] = False
            changed = True
        return changed

    def _emit_feishu_notification(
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
        with self._cfg_lock:
            notify_on = bool(self._config.get("feishu_notify_enabled", True))
        if not notify_on or not self.feishu_queue_dir:
            return False

        ts_ms = int(float(self._time_fn()) * 1000)
        with self._cfg_lock:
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
            max_summary_len=400,
            max_dedupe_len=120,
            max_detail_len=180,
            redact_fn=_redact_all,
            socket_cls=socket.socket,
        )

    def _read_log_tail(self, path: str, max_lines: int = 18, max_bytes: int = 16384) -> list[str]:
        raw = self._read_text_tail(path, max_bytes=max_bytes)
        if not raw:
            return []
        lines: list[str] = []
        for ln in raw.splitlines():
            clean = _redact_all(ln).strip()
            if clean:
                lines.append(clean[:220])
        return lines[-max_lines:]

    @staticmethod
    def _read_text_tail(path: str, max_bytes: int = 262144) -> str:
        if not path or not os.path.isfile(path):
            return ""
        try:
            st = os.stat(path)
            with open(path, "rb") as f:
                if st.st_size > max_bytes:
                    f.seek(st.st_size - max_bytes)
                    # Skip partial leading UTF-8/line fragment when seeking mid-file
                    f.readline()
                return f.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    @classmethod
    def parse_lsof_output(cls, rc: int, text: str) -> dict[str, Any]:
        """Extract open `cli-*.log` path and TCP socket summary from `lsof -nP -p <pid>`."""
        if rc != 0 or not (text or "").strip():
            return {
                "lsof_ok": False,
                "cli_log_path": "",
                "outbound_conns": None,
                "listen_ports": [],
            }
        cli_log_path = ""
        outbound_conns = 0
        listen_ports: list[str] = []
        for raw_ln in text.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            m_log = _CLI_LOG_FILE_RE.search(ln)
            if m_log and not cli_log_path:
                cli_log_path = m_log.group(1).strip()
            m_tcp = _TCP_LINE_RE.search(ln)
            if m_tcp:
                endpoint = m_tcp.group(1)
                state = m_tcp.group(2).upper()
                if state == "LISTEN":
                    if endpoint not in listen_ports:
                        listen_ports.append(endpoint)
                elif state == "ESTABLISHED":
                    if "->" in endpoint:
                        _, remote = endpoint.split("->", 1)
                        if not (
                            remote.startswith("127.0.0.1:")
                            or remote.startswith("[::1]:")
                            or remote.startswith("localhost:")
                        ):
                            outbound_conns += 1
                    else:
                        outbound_conns += 1
        return {
            "lsof_ok": True,
            "cli_log_path": cli_log_path,
            "outbound_conns": outbound_conns,
            "listen_ports": listen_ports[:8],
        }

    @staticmethod
    def _extract_glog_ts(line: str) -> str:
        m = _GLOG_TS_RE.match(line or "")
        if m:
            return f"{m.group(1)}-{m.group(2)} {m.group(3)}"
        m_iso = re.match(r"^(\d{4}[/-]\d{2}[/-]\d{2}\s+\d{2}:\d{2}:\d{2})", line or "")
        return m_iso.group(1) if m_iso else ""

    @classmethod
    def analyze_cli_log(cls, text: str) -> dict[str, Any]:
        """Analyze `agy remote-control serve` glog runtime tail for WebChannel/auth liveness."""
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        if not lines:
            return {
                "cloud_connected": None,
                "cloud_state": "unknown",
                "cloud_reason": "",
                "last_disconnect_at": "",
            }

        latest_conn_ok = -1
        latest_conn_down = -1
        latest_enabled = -1
        latest_auth_ok = -1
        latest_auth_err = -1
        latest_wif_empty = -1
        latest_rc_disabled = -1
        events: list[tuple[int, str, str]] = []

        for idx, ln in enumerate(lines):
            if (
                "Connection status: Connected" in ln
                or "Applying refreshed authorized key bundle" in ln
                or "Upgraded to authenticated WebRTC DataChannel" in ln
            ):
                latest_conn_ok = idx
            if "Remote control enabled, starting connection" in ln:
                latest_enabled = idx
            if (
                "has_token=true" in ln
                or "Headless auth: authenticated" in ln
                or "Auth succeeded" in ln
            ):
                latest_auth_ok = idx
            if 'SetWIFProvider called with wifProvider: ""' in ln:
                latest_wif_empty = idx
            if (
                "has_token=false" in ln
                or "You are not logged into Antigravity" in ln
                or "Auth mode is unspecified" in ln
            ):
                latest_auth_err = idx
                events.append((idx, "auth_err", ln))
            if "Remote control disabled, stopping connection" in ln:
                latest_rc_disabled = idx
                latest_conn_down = idx
                events.append((idx, "conn_down", ln))
            elif (
                "WebChannel OnClose callback triggered" in ln
                or "Connection loop exited" in ln
                or "Polling loop terminated cleanly" in ln
                or "Connection ended with error:" in ln
            ):
                latest_conn_down = idx
                events.append((idx, "conn_down", ln))

        # Ignore initial SetWIFProvider("") before first auth/connection; catch runtime WIF wipe
        if latest_wif_empty > max(latest_auth_ok, latest_conn_ok) and max(latest_auth_ok, latest_conn_ok) >= 0:
            if latest_wif_empty > latest_auth_err:
                latest_auth_err = latest_wif_empty
                events.append((latest_wif_empty, "auth_err", lines[latest_wif_empty]))
                events.sort(key=lambda item: item[0])

        conn_broken = latest_conn_down > latest_conn_ok
        auth_broken = latest_auth_err > max(latest_auth_ok, latest_conn_ok)
        rc_disabled = latest_rc_disabled > latest_conn_ok
        if conn_broken or auth_broken:
            after_ok_events = [e for e in events if e[0] > latest_conn_ok]
            first_ts = ""
            for _, _, ln in after_ok_events:
                ts = cls._extract_glog_ts(ln)
                if ts:
                    first_ts = ts
                    break
            if not first_ts and after_ok_events:
                first_ts = cls._extract_glog_ts(after_ok_events[-1][2])
            if auth_broken or rc_disabled or (
                latest_auth_err >= 0
                and latest_auth_err >= latest_auth_ok
                and latest_auth_err >= latest_conn_ok
            ):
                when_txt = f"自 {first_ts} 起" if first_ts else "近期"
                return {
                    "cloud_connected": False,
                    "cloud_state": "auth_lost",
                    "cloud_reason": (
                        f"{when_txt}后台进程丢失认证状态（认证状态为空 / You are not logged into Antigravity），"
                        "WebChannel 隧道已主动关闭但本地进程未退出，手机端会显示 instance disconnected；建议停止后重启或重新登录 agy"
                    ),
                    "last_disconnect_at": first_ts,
                }
            when_txt = f"自 {first_ts} 起" if first_ts else "近期"
            return {
                "cloud_connected": False,
                "cloud_state": "disconnected",
                "cloud_reason": (
                    f"{when_txt}云端 WebChannel 连接已关闭（本地进程仍存活），手机端将显示 instance disconnected；建议重启守护进程"
                ),
                "last_disconnect_at": first_ts,
            }

        if latest_conn_ok >= 0:
            return {
                "cloud_connected": True,
                "cloud_state": "connected",
                "cloud_reason": "",
                "last_disconnect_at": "",
            }

        if latest_enabled >= 0 or latest_auth_ok >= 0:
            return {
                "cloud_connected": None,
                "cloud_state": "starting",
                "cloud_reason": "",
                "last_disconnect_at": "",
            }

        return {
            "cloud_connected": None,
            "cloud_state": "unknown",
            "cloud_reason": "",
            "last_disconnect_at": "",
        }

    @classmethod
    def parse_status_output(cls, text: str) -> dict[str, Any]:
        """Parse stdout/stderr from `agy remote-control status`."""
        daemon_states: list[str] = []
        daemon_status_text = ""
        pid: int | None = None
        logs_path = ""
        instance_name = ""
        portal_url = ""

        for raw_ln in (text or "").splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            m_st = _DAEMON_STATE_RE.match(ln)
            if m_st:
                daemon_states.append(m_st.group(1).lower())
                continue
            m_pid = _DAEMON_PID_RE.match(ln)
            if m_pid:
                try:
                    pid = int(m_pid.group(1))
                except ValueError:
                    pass
                continue
            m_stat = _DAEMON_STATUS_RE.match(ln)
            if m_stat:
                daemon_status_text = m_stat.group(1).strip()
                continue
            m_log = _LOGS_PATH_RE.match(ln)
            if m_log:
                logs_path = m_log.group(1).strip()
                continue
            m_inst = _INSTANCE_LINE_RE.match(ln)
            if m_inst:
                cand_name = m_inst.group(1).strip()
                # When not running/unassigned, CLI outputs "not assigned yet; ..."
                if cand_name.lower() != "not":
                    instance_name = cand_name
                    if m_inst.group(2):
                        portal_url = m_inst.group(2).strip()
                continue

        return {
            "daemon_states": daemon_states,
            "daemon_status_text": daemon_status_text,
            "pid": pid,
            "logs_path": logs_path,
            "instance_name": instance_name,
            "portal_url": portal_url or (cls.DEFAULT_PORTAL_URL if instance_name else ""),
        }

    @classmethod
    def parse_launchctl_output(cls, rc: int, text: str) -> dict[str, Any]:
        """Parse `launchctl list <label>` output."""
        if rc != 0:
            return {"loaded": False, "pid": None, "last_exit": None}
        pid: int | None = None
        last_exit: int | None = None
        m_pid = _LAUNCHCTL_PID_RE.search(text or "")
        if m_pid:
            try:
                pid = int(m_pid.group(1))
            except ValueError:
                pid = None
        m_exit = _LAUNCHCTL_EXIT_RE.search(text or "")
        if m_exit:
            try:
                last_exit = int(m_exit.group(1))
            except ValueError:
                last_exit = None
        return {"loaded": True, "pid": pid, "last_exit": last_exit}

    def _inspect_pid(self, pid: int) -> dict[str, Any]:
        if pid <= 0:
            return {"alive": False, "ppid": None, "uptime_sec": 0, "rss_mib": None, "command": ""}
        rc, out, _ = self._cmd_runner(
            ["ps", "-p", str(pid), "-o", "pid=,ppid=,etime=,rss=,command="],
            2.0,
        )
        if rc != 0 or not out.strip():
            return {"alive": False, "ppid": None, "uptime_sec": 0, "rss_mib": None, "command": ""}
        line = out.strip().splitlines()[0].strip()
        parts = line.split(None, 4)
        if len(parts) < 4:
            return {"alive": False, "ppid": None, "uptime_sec": 0, "rss_mib": None, "command": ""}
        try:
            ppid = int(parts[1])
        except ValueError:
            ppid = None
        uptime_sec = parse_etime_seconds(parts[2])
        try:
            rss_mib = round(int(parts[3]) / 1024.0, 1)
        except ValueError:
            rss_mib = None
        cmd = _redact_all(parts[4] if len(parts) >= 5 else "")[:180]
        return {
            "alive": True,
            "ppid": ppid,
            "uptime_sec": uptime_sec,
            "rss_mib": rss_mib,
            "command": cmd,
        }

    def _inspect_pid_lsof(self, pid: int) -> dict[str, Any]:
        if pid <= 0:
            return {
                "lsof_ok": False,
                "cli_log_path": "",
                "outbound_conns": None,
                "listen_ports": [],
            }
        rc, out, _ = self._cmd_runner(["lsof", "-nP", "-p", str(pid)], 2.5)
        return self.parse_lsof_output(rc, out)

    def _collect_uncached(self, now_sec: int | None = None) -> dict[str, Any]:
        now = int(now_sec if now_sec is not None else time.time())
        agy_bin = resolve_agy_binary(self._explicit_agy_bin)

        if not self.enable_probe:
            return {
                "installed": bool(agy_bin),
                "agy_bin": agy_bin or "",
                "status": "stopped",
                "running": False,
                "state_label": "已禁用探测",
                "cloud_connected": None,
                "cloud_state": "stopped",
                "cloud_reason": "",
                "last_disconnect_at": "",
                "outbound_conns": None,
                "listen_ports": [],
                "pid": None,
                "ppid": None,
                "uptime_sec": 0,
                "rss_mib": None,
                "command": "",
                "launchd_label": self.launchctl_label,
                "launchd_loaded": False,
                "launchd_pid": None,
                "launchd_last_exit": None,
                "daemon_states": [],
                "instance_name": "",
                "portal_url": "",
                "logs_path": self.log_path,
                "log_tail": [],
                "cli_log_path": "",
                "cli_log_tail": [],
                "checked_at": now,
                "error": "",
                "auto_reconnect": self._auto_reconnect_snapshot(),
            }

        if not agy_bin:
            return {
                "installed": False,
                "agy_bin": "",
                "status": "unavailable",
                "running": False,
                "state_label": "未安装 agy",
                "cloud_connected": None,
                "cloud_state": "unknown",
                "cloud_reason": "",
                "last_disconnect_at": "",
                "outbound_conns": None,
                "listen_ports": [],
                "pid": None,
                "ppid": None,
                "uptime_sec": 0,
                "rss_mib": None,
                "command": "",
                "launchd_label": self.launchctl_label,
                "launchd_loaded": False,
                "launchd_pid": None,
                "launchd_last_exit": None,
                "daemon_states": [],
                "instance_name": "",
                "portal_url": "",
                "logs_path": self.log_path,
                "log_tail": [],
                "cli_log_path": "",
                "cli_log_tail": [],
                "checked_at": now,
                "error": "未找到可执行 agy 二进制",
                "auto_reconnect": self._auto_reconnect_snapshot(),
            }

        rc_st, out_st, err_st = self._cmd_runner([agy_bin, "remote-control", "status"], 3.0)
        parsed = self.parse_status_output((out_st or "") + "\n" + (err_st or ""))

        rc_lc, out_lc, _ = self._cmd_runner(["launchctl", "list", self.launchctl_label], 2.0)
        lc_info = self.parse_launchctl_output(rc_lc, out_lc)

        cand_pid = parsed["pid"] or lc_info["pid"]
        ps_info = self._inspect_pid(cand_pid) if cand_pid else {
            "alive": False,
            "ppid": None,
            "uptime_sec": 0,
            "rss_mib": None,
            "command": "",
        }
        lsof_info = (
            self._inspect_pid_lsof(cand_pid)
            if (cand_pid and ps_info["alive"])
            else {
                "lsof_ok": False,
                "cli_log_path": "",
                "outbound_conns": None,
                "listen_ports": [],
            }
        )

        cli_log_path = lsof_info["cli_log_path"]
        cli_log_raw = self._read_text_tail(cli_log_path, max_bytes=262144) if cli_log_path else ""
        cloud_info = self.analyze_cli_log(cli_log_raw)
        cli_log_tail: list[str] = []
        if cli_log_raw:
            for ln in cli_log_raw.splitlines():
                clean = _redact_all(ln).strip()
                if clean:
                    cli_log_tail.append(clean[:220])
            cli_log_tail = cli_log_tail[-24:]

        dstates = parsed["daemon_states"]
        cli_says_running = "running" in dstates
        cli_says_not_running = "not running" in parsed["daemon_status_text"].lower() or "stopped" in dstates
        errors: list[str] = []

        if rc_st != 0 and not cli_says_running and not cli_says_not_running:
            status = "degraded"
            state_label = "状态检查异常"
            running = False
            msg = _redact_all((err_st or out_st or f"exit {rc_st}").strip())
            if msg:
                errors.append(msg[:180])
        elif cli_says_running and cand_pid and ps_info["alive"]:
            running = True
            if cloud_info["cloud_connected"] is False:
                status = "degraded"
                state_label = (
                    "进程存活 · 认证失效断连"
                    if cloud_info["cloud_state"] == "auth_lost"
                    else "进程存活 · 云端已断连"
                )
                if cloud_info["cloud_reason"]:
                    errors.append(cloud_info["cloud_reason"])
            elif (
                cloud_info["cloud_state"] == "unknown"
                and lsof_info["lsof_ok"]
                and lsof_info["outbound_conns"] == 0
                and ps_info["uptime_sec"] > 90
            ):
                status = "degraded"
                state_label = "进程存活 · 无出站连接"
                cloud_info["cloud_connected"] = False
                cloud_info["cloud_state"] = "disconnected"
                cloud_info["cloud_reason"] = (
                    "未检测到活跃出站 TCP 长连接（仅监听本地端口），手机端可能显示 instance disconnected"
                )
                errors.append(cloud_info["cloud_reason"])
            else:
                status = "running"
                state_label = "运行中"
        elif cli_says_running and cand_pid and not ps_info["alive"]:
            status = "degraded"
            state_label = "进程异常退出"
            running = False
            errors.append(f"status 报告 pid={cand_pid}，但系统进程不存在")
        elif cli_says_running and not cand_pid:
            status = "degraded"
            state_label = "缺少 PID"
            running = False
            errors.append("daemon 状态为 running 但未解析到 PID")
        elif lc_info["loaded"] and lc_info["pid"] and ps_info["alive"]:
            status = "degraded"
            state_label = "Launchd 活跃 · 状态待对齐"
            running = True
            errors.append(f"launchd PID {lc_info['pid']} 存活，status 返回: {parsed['daemon_status_text'] or 'unknown'}")
        else:
            status = "stopped"
            with self._cfg_lock:
                ar_on = bool(self._config.get("auto_reconnect_enabled", False))
            state_label = "已停止" if ar_on else "已停止 (按需待命)"
            running = False
            if cloud_info["cloud_state"] == "unknown":
                cloud_info["cloud_state"] = "stopped"
            if (
                lc_info["loaded"]
                and lc_info["last_exit"] not in (None, 0)
                and not parsed["daemon_status_text"]
            ):
                errors.append(f"launchd 上次退出码 {lc_info['last_exit']}")

        logs_path = parsed["logs_path"] or self.log_path
        log_tail = self._read_log_tail(logs_path)

        return {
            "installed": True,
            "agy_bin": agy_bin,
            "status": status,
            "running": running,
            "state_label": state_label,
            "cloud_connected": cloud_info["cloud_connected"],
            "cloud_state": cloud_info["cloud_state"],
            "cloud_reason": _redact_all(cloud_info["cloud_reason"])[:260],
            "last_disconnect_at": cloud_info["last_disconnect_at"],
            "outbound_conns": lsof_info["outbound_conns"],
            "listen_ports": lsof_info["listen_ports"],
            "pid": cand_pid if (running or status == "degraded") else None,
            "ppid": ps_info["ppid"],
            "uptime_sec": ps_info["uptime_sec"] if running else 0,
            "rss_mib": ps_info["rss_mib"] if running else None,
            "command": ps_info["command"],
            "launchd_label": self.launchctl_label,
            "launchd_loaded": lc_info["loaded"],
            "launchd_pid": lc_info["pid"],
            "launchd_last_exit": lc_info["last_exit"],
            "daemon_states": dstates,
            "instance_name": parsed["instance_name"],
            "portal_url": parsed["portal_url"],
            "logs_path": logs_path,
            "log_tail": log_tail,
            "cli_log_path": cli_log_path,
            "cli_log_tail": cli_log_tail,
            "checked_at": now,
            "error": _redact_all(" · ".join(errors))[:320],
            "auto_reconnect": self._auto_reconnect_snapshot(),
        }

    def collect(
        self,
        *,
        force_refresh: bool = False,
        now_sec: int | None = None,
    ) -> dict[str, Any]:
        """Return cached or fresh `agy remote-control` daemon telemetry (with singleflight coalescing)."""
        now_mono = time.monotonic()
        wait_event: threading.Event | None = None
        my_event: threading.Event | None = None
        start_gen = 0
        with self._lock:
            if (
                not force_refresh
                and self._cached is not None
                and (now_mono - self._cached_at) < self.cache_ttl_sec
            ):
                return dict(self._cached)
            start_gen = self._cache_gen
            if not force_refresh and self._inflight_event is not None:
                wait_event = self._inflight_event
            elif self._inflight_event is None:
                my_event = threading.Event()
                self._inflight_event = my_event

        if wait_event is not None:
            wait_event.wait(timeout=8.0)
            with self._lock:
                if (
                    self._cached is not None
                    and (time.monotonic() - self._cached_at) < self.cache_ttl_sec
                ):
                    return dict(self._cached)
            with self._lock:
                start_gen = self._cache_gen
                if self._inflight_event is None:
                    my_event = threading.Event()
                    self._inflight_event = my_event

        try:
            data = self._collect_uncached(now_sec=now_sec)
            with self._lock:
                if force_refresh or self._cache_gen == start_gen:
                    self._cached = dict(data)
                    self._cached_at = time.monotonic()
            return data
        finally:
            if my_event is not None:
                with self._lock:
                    if self._inflight_event is my_event:
                        self._inflight_event = None
                    my_event.set()

    def update_config(
        self,
        *,
        auto_reconnect_enabled: bool | None = None,
        feishu_notify_enabled: bool | None = None,
        reset_breaker: bool = False,
    ) -> dict[str, Any]:
        """Update persistent auto-reconnect settings and optionally reset circuit breaker."""
        now = int(self._time_fn())
        with self._cfg_lock:
            changed = False
            if auto_reconnect_enabled is not None:
                val = bool(auto_reconnect_enabled)
                if self._config.get("auto_reconnect_enabled") != val:
                    self._config["auto_reconnect_enabled"] = val
                    changed = True
                if val:
                    if self._reset_breaker_state_locked(clear_user_stopped=False):
                        changed = True
                self._consecutive_unhealthy = 0
            if feishu_notify_enabled is not None:
                val_f = bool(feishu_notify_enabled)
                if self._config.get("feishu_notify_enabled") != val_f:
                    self._config["feishu_notify_enabled"] = val_f
                    changed = True
            if reset_breaker:
                if self._reset_breaker_state_locked(clear_user_stopped=False):
                    changed = True
                self._consecutive_unhealthy = 0
                self._last_feishu_breaker_at = 0
            if changed:
                self._save_config_locked()

        self._sync_cached_auto_reconnect()
        snap = self._auto_reconnect_snapshot()
        parts: list[str] = []
        if auto_reconnect_enabled is not None:
            parts.append("已开启断联自动重连" if snap["enabled"] else "已暂停断联自动重连")
        if feishu_notify_enabled is not None:
            parts.append("已开启飞书异常通知" if snap["feishu_notify_enabled"] else "已关闭飞书异常通知")
        if reset_breaker:
            parts.append("已重置重连熔断状态")
        if not parts:
            parts.append("自动重连配置已更新")
        return {
            "ok": True,
            "action": "set_auto_reconnect",
            "checked_at": now,
            "message": " · ".join(parts),
            "remote_control": self.collect(force_refresh=False),
        }

    def reset_breaker_and_reconnect(
        self,
        *,
        session: bool | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Clear circuit breaker & failure streak, then immediately execute reconnect."""
        with self._cfg_lock:
            self._reset_breaker_state_locked(clear_user_stopped=True)
            self._consecutive_unhealthy = 0
            self._last_feishu_breaker_at = 0
            opts = dict(self._config.get("last_start_options") or {})
            self._save_config_locked()

        eff_session = bool(opts.get("session", False)) if session is None else bool(session)
        eff_name = str(opts.get("name") or "") if name is None else str(name or "")
        return self.reconnect(session=eff_session, name=eff_name)

    def connect(
        self,
        *,
        session: bool | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """On-demand connect: idempotent start or recover `agy remote-control` only when requested."""
        with self._cfg_lock:
            opts = dict(self._config.get("last_start_options") or {})
        eff_session = bool(opts.get("session", False)) if session is None else bool(session)
        eff_name = str(opts.get("name") or "").strip() if name is None else str(name or "").strip()
        if eff_name and not _VALID_NAME_RE.match(eff_name):
            return {
                "ok": False,
                "action": "connect",
                "error": "invalid_name",
                "message": "实例名称仅支持字母、数字、点、下划线和连字符（1~64位）",
                "remote_control": self.collect(),
            }

        cur = self.collect(force_refresh=True)
        ar = cur.get("auto_reconnect") or {}
        if cur.get("running") and cur.get("cloud_connected") is True and cur.get("status") == "running":
            inst = cur.get("instance_name") or "Remote Control"
            return {
                "ok": True,
                "action": "connect",
                "already_connected": True,
                "message": f"Remote Control 已在线 ({inst} · PID {cur.get('pid') or '?'})",
                "remote_control": cur,
            }
        if cur.get("running") and cur.get("cloud_connected") is None and cur.get("status") == "running":
            return {
                "ok": True,
                "action": "connect",
                "already_connected": False,
                "message": f"Remote Control 已在运行并正在握手云端 (PID {cur.get('pid') or '?'})",
                "remote_control": cur,
            }
        if ar.get("circuit_open") or cur.get("status") == "degraded" or cur.get("running"):
            res = self.reset_breaker_and_reconnect(session=eff_session, name=eff_name)
            res["action"] = "connect"
            return res
        res = self.toggle("start", session=eff_session, name=eff_name)
        res["action"] = "connect"
        return res

    def _classify_health_issue(self, rc: dict[str, Any]) -> str:
        """Return 'healthy', 'settling', 'stopped', or an unhealthy reason string."""
        if not self.enable_probe or not rc.get("installed"):
            return "stopped"
        status = str(rc.get("status") or "stopped")
        running = bool(rc.get("running"))
        cloud_connected = rc.get("cloud_connected")
        cloud_state = str(rc.get("cloud_state") or "")

        if running:
            if cloud_connected is False:
                return cloud_state or "disconnected"
            if cloud_connected is True and status == "running":
                return "healthy"
            return "settling"

        # Daemon is not running: distinguish unexpected crash vs clean/manual stop
        dstates = rc.get("daemon_states") or []
        if status == "degraded" and (rc.get("launchd_loaded") or "running" in dstates):
            return "process_crashed"
        return "stopped"

    def maybe_auto_reconnect(self, now_sec: int | None = None) -> dict[str, Any]:
        """Background supervision step: detect tunnel disconnect & safely auto-reconnect."""
        now = int(now_sec if now_sec is not None else self._time_fn())
        if not self.enable_probe:
            return {"attempted": False, "skipped_reason": "probe_disabled", "checked_at": now}

        if self._toggle_lock.locked():
            return {"attempted": False, "skipped_reason": "busy", "checked_at": now}

        with self._cfg_lock:
            if not self._config.get("auto_reconnect_enabled", False):
                self._consecutive_unhealthy = 0
                return {"attempted": False, "skipped_reason": "disabled", "checked_at": now}

        rc = self.collect(force_refresh=True, now_sec=now)
        issue = self._classify_health_issue(rc)

        if issue == "stopped":
            with self._cfg_lock:
                self._consecutive_unhealthy = 0
                self._stable_since_at = 0
                if self._config.get("next_retry_at") or self._config.get("backoff_sec"):
                    self._config["next_retry_at"] = 0
                    self._config["backoff_sec"] = 0
                    self._save_config_locked()
            self._sync_cached_auto_reconnect()
            return {"attempted": False, "skipped_reason": "stopped", "checked_at": now}

        if issue == "healthy":
            pending_recovery_details: dict[str, Any] | None = None
            with self._cfg_lock:
                self._consecutive_unhealthy = 0
                changed = False
                if self._config.get("user_stopped"):
                    self._config["user_stopped"] = False
                    changed = True

                # Confirm recovery when an earlier auto-reconnect finished in 'starting' state
                last_at = int(self._config.get("last_auto_reconnect_at") or 0)
                if (
                    self._config.get("last_auto_reconnect_ok") is None
                    and last_at > 0
                    and (now - last_at) <= 90
                ):
                    self._config["last_auto_reconnect_ok"] = True
                    self._config["last_auto_reconnect_msg"] = (
                        f"自动重连已恢复云端连接 (PID {rc.get('pid') or '?'})"
                    )
                    self._config["total_auto_reconnects"] = (
                        int(self._config.get("total_auto_reconnects") or 0) + 1
                    )
                    self._config["backoff_sec"] = 0
                    self._config["next_retry_at"] = 0
                    changed = True
                    if (now - self._last_feishu_recovered_at) >= self.FEISHU_RECOVER_COOLDOWN_SEC:
                        self._last_feishu_recovered_at = now
                        pending_recovery_details = {
                            "reason": "recovered",
                            "pid": rc.get("pid"),
                            "instance_name": rc.get("instance_name") or "",
                            "outbound_conns": rc.get("outbound_conns"),
                            "total_reconnects": self._config["total_auto_reconnects"],
                            "consecutive_failures": self._config.get("consecutive_failures") or 0,
                        }

                if self._stable_since_at == 0:
                    self._stable_since_at = now
                if (now - self._stable_since_at) >= self.STABLE_RESET_SEC and (
                    int(self._config.get("consecutive_failures") or 0) > 0
                    or self._config.get("circuit_open")
                ):
                    if self._reset_breaker_state_locked(clear_user_stopped=False):
                        changed = True
                if changed:
                    self._save_config_locked()

            if pending_recovery_details is not None:
                self._emit_feishu_notification(
                    kind="remote_control_reconnected",
                    severity="info",
                    title="AGY Remote Control 已自动重连",
                    summary=(
                        "后台监测到云端 WebChannel 隧道短暂断开，已自动执行重连并恢复在线。"
                    ),
                    details=pending_recovery_details,
                    dedupe_key=f"rc_reconnected:{rc.get('pid') or 0}",
                    now_sec=now,
                )
            self._sync_cached_auto_reconnect()
            return {"attempted": False, "skipped_reason": "healthy", "checked_at": now}

        if issue == "settling":
            with self._cfg_lock:
                self._consecutive_unhealthy = 0
            return {"attempted": False, "skipped_reason": "settling", "checked_at": now}

        confirm_strikes = 0
        # Unhealthy ('auth_lost', 'disconnected', 'process_crashed')
        with self._cfg_lock:
            self._stable_since_at = 0
            if not self._config.get("auto_reconnect_enabled", False):
                self._consecutive_unhealthy = 0
                return {"attempted": False, "skipped_reason": "disabled", "checked_at": now, "issue": issue}

            if self._config.get("user_stopped"):
                self._consecutive_unhealthy = 0
                return {"attempted": False, "skipped_reason": "user_stopped", "checked_at": now, "issue": issue}

            if self._config.get("circuit_open"):
                self._consecutive_unhealthy = 0
                return {"attempted": False, "skipped_reason": "circuit_open", "checked_at": now, "issue": issue}

            uptime_sec = int(rc.get("uptime_sec") or 0)
            if rc.get("running") and 0 < uptime_sec < self.STARTUP_GRACE_SEC:
                self._consecutive_unhealthy = 0
                return {"attempted": False, "skipped_reason": "startup_grace", "checked_at": now, "issue": issue}

            next_retry_at = int(self._config.get("next_retry_at") or 0)
            if next_retry_at > 0 and now < next_retry_at:
                return {
                    "attempted": False,
                    "skipped_reason": "backoff",
                    "next_retry_at": next_retry_at,
                    "checked_at": now,
                    "issue": issue,
                }

            req_strikes = 1 if issue in self.TERMINAL_ISSUES else self.UNHEALTHY_STRIKES_REQUIRED
            self._consecutive_unhealthy += 1
            if self._consecutive_unhealthy < req_strikes:
                confirm_strikes = self._consecutive_unhealthy
            else:
                confirm_strikes = 0

        if confirm_strikes > 0:
            self._sync_cached_auto_reconnect()
            return {
                "attempted": False,
                "skipped_reason": "confirming",
                "strikes": confirm_strikes,
                "checked_at": now,
                "issue": issue,
            }

        with self._cfg_lock:
            # Trigger confirmed: check if disconnecting again soon after previous recovery (relapse)
            self._consecutive_unhealthy = 0
            last_at = int(self._config.get("last_auto_reconnect_at") or 0)
            is_relapse = (
                last_at > 0
                and (now - last_at) < self.RELAPSE_WINDOW_SEC
                and self._config.get("last_auto_reconnect_ok") is True
            )
            if is_relapse:
                self._config["consecutive_failures"] = int(self._config.get("consecutive_failures") or 0) + 1
                if int(self._config["consecutive_failures"]) >= self.MAX_CONSECUTIVE_FAILURES:
                    self._config["circuit_open"] = True
                    self._config["circuit_opened_at"] = now
                    self._config["circuit_reason"] = (
                        f"自动重连后反复在 {self.RELAPSE_WINDOW_SEC // 60} 分钟内断连（{issue}），"
                        f"已达上限 {self.MAX_CONSECUTIVE_FAILURES} 次并熔断"
                    )
                    self._config["backoff_sec"] = 0
                    self._config["next_retry_at"] = 0
                    self._save_config_locked()
                    need_breaker_alert = (now - self._last_feishu_breaker_at) >= 60
                    if need_breaker_alert:
                        self._last_feishu_breaker_at = now
                else:
                    need_breaker_alert = False
            else:
                need_breaker_alert = False

            if is_relapse and self._config.get("circuit_open"):
                breaker_reason = str(self._config.get("circuit_reason") or "")
                fail_cnt = int(self._config.get("consecutive_failures") or 0)
            else:
                breaker_reason = ""
                fail_cnt = 0

            saved_opts = dict(self._config.get("last_start_options") or {})

        if is_relapse and breaker_reason:
            self._sync_cached_auto_reconnect()
            if need_breaker_alert:
                self._emit_feishu_notification(
                    kind="remote_control_circuit_open",
                    severity="error",
                    title="AGY Remote Control 自动重连已熔断",
                    summary=breaker_reason,
                    details={
                        "reason": issue,
                        "pid": rc.get("pid"),
                        "instance_name": rc.get("instance_name") or "",
                        "outbound_conns": rc.get("outbound_conns"),
                        "consecutive_failures": fail_cnt,
                        "total_reconnects": self._auto_reconnect_snapshot()["total_reconnects"],
                    },
                    dedupe_key=f"rc_circuit_open:{issue}",
                    now_sec=now,
                )
            return {
                "attempted": False,
                "skipped_reason": "circuit_open",
                "circuit_tripped": True,
                "checked_at": now,
                "issue": issue,
            }

        eff_session = bool(saved_opts.get("session", False))
        eff_name = str(saved_opts.get("name") or "").strip()
        if eff_name and not _VALID_NAME_RE.match(eff_name):
            eff_name = ""

        res = self.reconnect(session=eff_session, name=eff_name, _auto=True)
        post_rc = res.get("remote_control") or {}
        if res.get("ok") and post_rc.get("running") and post_rc.get("cloud_connected") is None:
            for _ in range(self.VERIFY_MAX_POLLS):
                self._sleep_fn(self.VERIFY_POLL_INTERVAL_SEC)
                post_rc = self.collect(force_refresh=True, now_sec=int(self._time_fn()))
                if post_rc.get("cloud_connected") is True:
                    break
                if post_rc.get("running") and post_rc.get("cloud_connected") is False:
                    break

        done_ts = int(self._time_fn())
        recovered = bool(res.get("ok") and post_rc.get("running") and post_rc.get("cloud_connected") is True)
        still_starting = bool(res.get("ok") and post_rc.get("running") and post_rc.get("cloud_connected") is None)

        emit_kind = ""
        emit_sev = "info"
        emit_title = ""
        emit_summary = ""
        emit_dedupe = ""
        emit_details: dict[str, Any] = {}

        with self._cfg_lock:
            self._config["last_auto_reconnect_at"] = done_ts
            if recovered:
                self._config["last_auto_reconnect_ok"] = True
                self._config["last_auto_reconnect_msg"] = (
                    f"检测到 {issue} 后已自动重连成功 (PID {post_rc.get('pid') or '?'})"
                )
                self._config["total_auto_reconnects"] = int(self._config.get("total_auto_reconnects") or 0) + 1
                self._config["backoff_sec"] = 0
                self._config["next_retry_at"] = 0
                self._stable_since_at = done_ts
                if (done_ts - self._last_feishu_recovered_at) >= self.FEISHU_RECOVER_COOLDOWN_SEC:
                    self._last_feishu_recovered_at = done_ts
                    emit_kind = "remote_control_reconnected"
                    emit_sev = "info"
                    emit_title = "AGY Remote Control 已自动重连"
                    emit_summary = (
                        f"检测到远程隧道异常 ({issue})，已自动重启 `agy remote-control` 并恢复云端在线。"
                    )
                    emit_dedupe = f"rc_reconnected:{post_rc.get('pid') or 0}"
                    emit_details = {
                        "reason": issue,
                        "pid": post_rc.get("pid"),
                        "instance_name": post_rc.get("instance_name") or "",
                        "outbound_conns": post_rc.get("outbound_conns"),
                        "total_reconnects": self._config["total_auto_reconnects"],
                        "consecutive_failures": int(self._config.get("consecutive_failures") or 0),
                    }
            elif still_starting:
                self._config["last_auto_reconnect_ok"] = None
                self._config["last_auto_reconnect_msg"] = "已重启守护进程，正在等待云端 WebChannel 握手完成"
                wait_s = self.BACKOFF_SCHEDULE_SEC[0]
                self._config["backoff_sec"] = wait_s
                self._config["next_retry_at"] = done_ts + wait_s
            else:
                fails = int(self._config.get("consecutive_failures") or 0) + 1
                self._config["consecutive_failures"] = fails
                self._config["last_auto_reconnect_ok"] = False
                fail_detail = (
                    post_rc.get("cloud_reason")
                    or post_rc.get("error")
                    or res.get("message")
                    or "重连后云端仍未就绪"
                )
                self._config["last_auto_reconnect_msg"] = _redact_all(
                    f"第 {fails}/{self.MAX_CONSECUTIVE_FAILURES} 次自动重连失败: {fail_detail}"
                )[:220]
                if fails >= self.MAX_CONSECUTIVE_FAILURES:
                    self._config["circuit_open"] = True
                    self._config["circuit_opened_at"] = done_ts
                    self._config["circuit_reason"] = _redact_all(
                        f"连续 {fails} 次自动重连失败 ({post_rc.get('cloud_state') or issue})，已熔断暂停重试；"
                        "请回电脑终端检查 `agy` 登录状态后手动恢复"
                    )[:260]
                    self._config["backoff_sec"] = 0
                    self._config["next_retry_at"] = 0
                    if (done_ts - self._last_feishu_breaker_at) >= 60:
                        self._last_feishu_breaker_at = done_ts
                        emit_kind = "remote_control_circuit_open"
                        emit_sev = "error"
                        emit_title = "AGY Remote Control 自动重连已熔断"
                        emit_summary = self._config["circuit_reason"]
                        emit_dedupe = f"rc_circuit_open:{post_rc.get('cloud_state') or issue}"
                        emit_details = {
                            "reason": post_rc.get("cloud_state") or issue,
                            "pid": post_rc.get("pid"),
                            "instance_name": post_rc.get("instance_name") or "",
                            "outbound_conns": post_rc.get("outbound_conns"),
                            "consecutive_failures": fails,
                            "total_reconnects": int(self._config.get("total_auto_reconnects") or 0),
                        }
                else:
                    idx = min(fails - 1, len(self.BACKOFF_SCHEDULE_SEC) - 1)
                    wait_s = self.BACKOFF_SCHEDULE_SEC[idx]
                    self._config["backoff_sec"] = wait_s
                    self._config["next_retry_at"] = done_ts + wait_s

            self._save_config_locked()

        self._sync_cached_auto_reconnect()
        notified = False
        if emit_kind:
            notified = self._emit_feishu_notification(
                kind=emit_kind,
                severity=emit_sev,
                title=emit_title,
                summary=emit_summary,
                details=emit_details,
                dedupe_key=emit_dedupe,
                now_sec=done_ts,
            )

        return {
            "attempted": True,
            "recovered": recovered,
            "still_starting": still_starting,
            "issue": issue,
            "feishu_notified": notified,
            "remote_control": self.collect(force_refresh=False),
            "checked_at": done_ts,
        }

    def reconnect(
        self,
        *,
        session: bool = False,
        name: str = "",
        _auto: bool = False,
    ) -> dict[str, Any]:
        """Stop and restart `agy remote-control` safely under the serialized lock."""
        clean_name = str(name or "").strip()
        if clean_name and not _VALID_NAME_RE.match(clean_name):
            return {
                "ok": False,
                "action": "restart",
                "error": "invalid_name",
                "message": "实例名称仅支持字母、数字、点、下划线和连字符（1~64位）",
                "remote_control": self.collect(),
            }

        agy_bin = resolve_agy_binary(self._explicit_agy_bin)
        if not agy_bin:
            return {
                "ok": False,
                "action": "restart",
                "error": "agy_not_installed",
                "message": "未找到可执行的 agy 二进制文件",
                "remote_control": self.collect(force_refresh=True),
            }

        with self._cfg_lock:
            self._config["last_start_options"] = {"session": bool(session), "name": clean_name}
            self._consecutive_unhealthy = 0
            if not _auto:
                self._reset_breaker_state_locked(clear_user_stopped=True)
                self._last_feishu_breaker_at = 0
            elif self._config.get("user_stopped"):
                self._config["user_stopped"] = False
            self._save_config_locked()

        start_argv = [agy_bin, "remote-control", "start"]
        if session:
            start_argv.append("--session")
        if clean_name:
            start_argv.extend(["--name", clean_name])

        with self._toggle_lock:
            self._cmd_runner([agy_bin, "remote-control", "stop"], 12.0)
            rc, out, err = self._cmd_runner(start_argv, 12.0)
            with self._lock:
                self._cache_gen += 1
                self._cached = None
                self._cached_at = 0.0
            fresh = self.collect(force_refresh=True)

        raw_msg = _redact_all((err or out or "").strip())
        first_line = next((ln.strip() for ln in raw_msg.splitlines() if ln.strip()), "")
        if rc != 0:
            return {
                "ok": False,
                "action": "restart",
                "returncode": rc,
                "error": "command_failed",
                "message": first_line or f"agy remote-control start 返回退出码 {rc}",
                "remote_control": fresh,
            }
        return {
            "ok": True,
            "action": "restart",
            "returncode": rc,
            "message": first_line or (
                f"已重启 Remote Control (PID {fresh['pid']})"
                if fresh.get("pid")
                else "已重启 Remote Control 守护进程"
            ),
            "remote_control": fresh,
        }

    def toggle(
        self,
        action: str,
        *,
        session: bool = False,
        name: str = "",
    ) -> dict[str, Any]:
        """Execute `agy remote-control start|stop` safely under a serialized lock."""
        act = str(action or "").strip().lower()
        if act not in ("start", "stop"):
            return {
                "ok": False,
                "error": "invalid_action",
                "message": "仅支持 start 或 stop 操作",
                "remote_control": self.collect(),
            }

        clean_name = str(name or "").strip()
        if act == "start" and clean_name and not _VALID_NAME_RE.match(clean_name):
            return {
                "ok": False,
                "error": "invalid_name",
                "message": "实例名称仅支持字母、数字、点、下划线和连字符（1~64位）",
                "remote_control": self.collect(),
            }

        agy_bin = resolve_agy_binary(self._explicit_agy_bin)
        if not agy_bin:
            return {
                "ok": False,
                "error": "agy_not_installed",
                "message": "未找到可执行的 agy 二进制文件",
                "remote_control": self.collect(force_refresh=True),
            }

        argv = [agy_bin, "remote-control", act]
        if act == "start":
            if session:
                argv.append("--session")
            if clean_name:
                argv.extend(["--name", clean_name])

        with self._cfg_lock:
            self._consecutive_unhealthy = 0
            self._stable_since_at = 0
            if act == "stop":
                self._config["user_stopped"] = True
                self._config["next_retry_at"] = 0
                self._config["backoff_sec"] = 0
            else:
                self._config["last_start_options"] = {"session": bool(session), "name": clean_name}
                self._reset_breaker_state_locked(clear_user_stopped=True)
                self._last_feishu_breaker_at = 0
            self._save_config_locked()

        with self._toggle_lock:
            rc, out, err = self._cmd_runner(argv, 12.0)
            with self._lock:
                self._cache_gen += 1
                self._cached = None
                self._cached_at = 0.0
            fresh = self.collect(force_refresh=True)

        raw_msg = _redact_all((err or out or "").strip())
        first_line = next((ln.strip() for ln in raw_msg.splitlines() if ln.strip()), "")
        if rc != 0:
            return {
                "ok": False,
                "action": act,
                "returncode": rc,
                "error": "command_failed",
                "message": first_line or f"agy remote-control {act} 返回退出码 {rc}",
                "remote_control": fresh,
            }

        default_msg = (
            f"已启动 Remote Control (PID {fresh['pid']})"
            if act == "start" and fresh.get("pid")
            else ("已启动 Remote Control 守护进程" if act == "start" else "已停止并注销 Remote Control 守护进程")
        )
        return {
            "ok": True,
            "action": act,
            "returncode": rc,
            "message": first_line or default_msg,
            "remote_control": fresh,
        }
