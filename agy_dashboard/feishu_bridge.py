"""Monitoring and lifecycle control for the local `agy-feishu-bridge` daemon."""

from __future__ import annotations

import glob
import json
import os
import re
import threading
import time
from typing import Any, Callable

from .utils import parse_etime_seconds, redact_all_text, run_cmd_pg


CmdRunner = Callable[[list[str], float], tuple[int, str, str]]

_LAUNCHCTL_PID_RE = re.compile(r'"PID"\s*=\s*(\d+)\s*;')
_LAUNCHCTL_EXIT_RE = re.compile(r'"LastExitStatus"\s*=\s*(\d+)\s*;')
_WS_CONNECTED_RE = re.compile(
    r"connected to (wss://[^\s?]+)(?:\?\S*)?(?:.*?\[conn_id=([^\]]+)\])?",
    re.IGNORECASE,
)
_LOG_TS_RE = re.compile(r"\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\]")
_FEISHU_URL_SECRET_RE = re.compile(
    r"([?&](?:access_key|ticket|token|secret|auth|signature)=)([^&\s\"'\]]+)",
    re.IGNORECASE,
)
_FEISHU_PAIR_CODE_RE = re.compile(
    r"(/pair\s+#?|Security pairing code[^:]*:\s*)(\d{4,12})",
    re.IGNORECASE,
)
_FEISHU_JSON_SECRET_RE = re.compile(
    r'("(?:app_secret|pairing_code)"\s*:\s*")([^"]*)(")',
    re.IGNORECASE,
)
_FEISHU_ID_RE = re.compile(r"\b((?:ou|oc|on|om|cli)_[0-9a-zA-Z_-]{8,})\b")


def _mask_identifier(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        return "***"
    return f"{s[:6]}…{s[-4:]}"


def _redact_feishu_text(
    text: str,
    extra_literals: tuple[str, ...] = (),
    masked_ids: tuple[str, ...] = (),
) -> str:
    s = str(text or "")
    for lit in extra_literals:
        if lit and len(lit) >= 4:
            s = s.replace(lit, "***")
    for ident in masked_ids:
        if ident and len(ident) >= 4:
            s = s.replace(ident, _mask_identifier(ident))
    s = redact_all_text(s)
    s = _FEISHU_URL_SECRET_RE.sub(r"\1***", s)
    s = _FEISHU_PAIR_CODE_RE.sub(r"\1******", s)
    s = _FEISHU_JSON_SECRET_RE.sub(r"\1***\3", s)
    s = _FEISHU_ID_RE.sub(lambda m: _mask_identifier(m.group(1)), s)
    return s


def _default_cmd_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
    return run_cmd_pg(argv, timeout=timeout, timeout_label="command timed out")


class FeishuBridgeMonitor:
    """Thread-safe monitor & Start/Stop/Restart/StayAwake controller for `agy-feishu-bridge`."""

    DEFAULT_BRIDGE_DIR = os.path.expanduser("~/.gemini/feishu_bridge")
    DEFAULT_LAUNCHD_LABEL = "com.local.agy-feishu-bridge"

    def __init__(
        self,
        bridge_dir: str | None = None,
        launchctl_label: str = DEFAULT_LAUNCHD_LABEL,
        cmd_runner: CmdRunner | None = None,
        cache_ttl_sec: float = 10.0,
        enable_probe: bool = True,
    ) -> None:
        self.bridge_dir = (
            os.path.expanduser(bridge_dir) if bridge_dir else self.DEFAULT_BRIDGE_DIR
        )
        self.launchctl_label = launchctl_label
        self._cmd_runner = cmd_runner or _default_cmd_runner
        self._is_default_runner = cmd_runner is None
        self.cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self.enable_probe = enable_probe

        self.cli_bin = os.path.join(self.bridge_dir, "agy-feishu")
        self.daemon_script = os.path.join(self.bridge_dir, "bridge_daemon.py")
        self.config_path = os.path.join(self.bridge_dir, "config.json")
        self.bridge_log_path = os.path.join(self.bridge_dir, "logs", "bridge.log")
        self.err_log_path = os.path.join(self.bridge_dir, "logs", "launchd.err.log")
        self.lock_path = os.path.join(self.bridge_dir, "run", "bridge.lock")
        self.caffeinate_pid_path = os.path.join(self.bridge_dir, "run", "caffeinate.pid")
        self.sessions_dir = os.path.join(self.bridge_dir, "sessions")

        self._lock = threading.Lock()
        self._toggle_lock = threading.Lock()
        self._cached: dict[str, Any] | None = None
        self._cached_at: float = 0.0
        self._cache_gen: int = 0
        self._inflight_event: threading.Event | None = None
        # (mtime_ns, size, ino, raw_bytes, cfg_dict, secrets_tuple, masked_ids_tuple)
        self._cfg_cache: tuple[int, int, int, bytes, dict[str, Any], tuple[str, ...], tuple[str, ...]] | None = None
        self._sess_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}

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

    @staticmethod
    def _read_pid_file(path: str) -> int | None:
        if not path or not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                raw = f.read(64).strip()
            pid = int(raw.splitlines()[0].strip()) if raw else 0
            return pid if pid > 0 else None
        except (OSError, ValueError):
            return None

    @staticmethod
    def _read_text_tail(path: str, max_bytes: int = 65536) -> str:
        if not path or not os.path.isfile(path):
            return ""
        try:
            st = os.stat(path)
            with open(path, "rb") as f:
                if st.st_size > max_bytes:
                    f.seek(st.st_size - max_bytes)
                    f.readline()
                return f.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _inspect_pid(
        self,
        pid: int | None,
        extra_literals: tuple[str, ...] = (),
        masked_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        if not pid or pid <= 0:
            return {
                "alive": False,
                "ppid": None,
                "uptime_sec": 0,
                "rss_mib": None,
                "command": "",
            }
        rc, out, _ = self._cmd_runner(
            ["ps", "-p", str(pid), "-o", "pid=,ppid=,etime=,rss=,command="],
            2.0,
        )
        if rc != 0 or not out.strip():
            return {
                "alive": False,
                "ppid": None,
                "uptime_sec": 0,
                "rss_mib": None,
                "command": "",
            }
        line = out.strip().splitlines()[0].strip()
        parts = line.split(None, 4)
        if len(parts) < 4:
            return {
                "alive": False,
                "ppid": None,
                "uptime_sec": 0,
                "rss_mib": None,
                "command": "",
            }
        try:
            ppid = int(parts[1])
        except ValueError:
            ppid = None
        uptime_sec = parse_etime_seconds(parts[2])
        try:
            rss_mib = round(int(parts[3]) / 1024.0, 1)
        except ValueError:
            rss_mib = None
        cmd = _redact_feishu_text(
            parts[4] if len(parts) >= 5 else "", extra_literals, masked_ids
        )[:180]
        return {
            "alive": True,
            "ppid": ppid,
            "uptime_sec": uptime_sec,
            "rss_mib": rss_mib,
            "command": cmd,
        }

    def _load_masked_config(
        self,
    ) -> tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]:
        empty_cfg: dict[str, Any] = {
            "config_exists": False,
            "brand": "",
            "brand_label": "未配置",
            "domain": "",
            "app_id_configured": False,
            "app_id_masked": "",
            "app_secret_configured": False,
            "authorized_count": 0,
            "owner_paired": False,
            "owner_open_id_masked": "",
            "owner_chat_id_masked": "",
            "focus_session_id": None,
            "watchdog_interval_sec": 10,
        }
        try:
            st = os.stat(self.config_path)
            if not os.path.isfile(self.config_path):
                return empty_cfg, (), ()
            with open(self.config_path, "rb") as f:
                raw_bytes = f.read()
        except OSError:
            return empty_cfg, (), ()

        with self._lock:
            cached = self._cfg_cache
            if (
                cached is not None
                and cached[0] == st.st_mtime_ns
                and cached[1] == st.st_size
                and cached[2] == st.st_ino
                and cached[3] == raw_bytes
            ):
                return dict(cached[4]), cached[5], cached[6]

        try:
            raw = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except Exception:
            return empty_cfg, (), ()
        if not isinstance(raw, dict):
            return empty_cfg, (), ()

        brand = str(raw.get("brand") or "").strip().lower()
        domain = str(raw.get("domain") or "").strip().rstrip("/")
        if "larksuite.com" in domain and not brand:
            brand = "lark"
        elif "feishu.cn" in domain and not brand:
            brand = "feishu"
        brand_label = (
            "飞书 (Feishu CN)"
            if brand == "feishu"
            else ("Lark (国际版)" if brand == "lark" else (brand or "未知"))
        )

        app_id = str(raw.get("app_id") or "").strip()
        app_secret = str(raw.get("app_secret") or "").strip()
        pairing_code = str(raw.get("pairing_code") or "").strip()
        allowed_raw = raw.get("allowed_open_ids") or []
        allowed = [
            str(x or "").strip()
            for x in (allowed_raw if isinstance(allowed_raw, list) else [])
            if str(x or "").strip()
        ]
        owner_chat_id = str(raw.get("owner_chat_id") or "").strip()
        focus_raw = raw.get("focus_session_id")
        try:
            focus_sid = int(focus_raw) if focus_raw is not None else None
        except (TypeError, ValueError):
            focus_sid = None
        try:
            wd_sec = max(5, int(raw.get("watchdog_interval_sec") or 10))
        except (TypeError, ValueError):
            wd_sec = 10

        secrets_tuple = tuple(x for x in (app_secret, pairing_code) if x)
        masked_ids_tuple = tuple(x for x in (owner_chat_id, app_id, *allowed) if x)
        res_cfg = {
            "config_exists": True,
            "brand": brand,
            "brand_label": brand_label,
            "domain": domain,
            "app_id_configured": bool(app_id),
            "app_id_masked": _mask_identifier(app_id) if app_id else "",
            "app_secret_configured": bool(app_secret),
            "authorized_count": len(allowed),
            "owner_paired": bool(allowed and owner_chat_id),
            "owner_open_id_masked": _mask_identifier(allowed[0]) if allowed else "",
            "owner_chat_id_masked": _mask_identifier(owner_chat_id) if owner_chat_id else "",
            "focus_session_id": focus_sid,
            "watchdog_interval_sec": wd_sec,
        }
        with self._lock:
            self._cfg_cache = (
                st.st_mtime_ns,
                st.st_size,
                st.st_ino,
                raw_bytes,
                dict(res_cfg),
                secrets_tuple,
                masked_ids_tuple,
            )
        return (res_cfg, secrets_tuple, masked_ids_tuple)

    @classmethod
    def analyze_bridge_log(
        cls,
        text: str,
        extra_literals: tuple[str, ...] = (),
        masked_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Analyze `bridge.log` for current boot WebSocket & error state."""
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        if not lines:
            return {
                "ws_connected": None,
                "ws_endpoint": "",
                "conn_id": "",
                "ws_connected_at": "",
                "ws_error": "",
            }

        start_idx = 0
        for idx, ln in enumerate(lines):
            if "Starting agy-feishu-bridge" in ln:
                start_idx = idx
        boot_lines = lines[start_idx:]

        last_ws_idx = -1
        last_down_idx = -1
        ws_endpoint = ""
        conn_id = ""
        ws_connected_at = ""
        ws_error = ""

        for idx, ln in enumerate(boot_lines):
            m_ws = _WS_CONNECTED_RE.search(ln)
            if m_ws:
                last_ws_idx = idx
                ws_endpoint = m_ws.group(1) or ""
                conn_id = m_ws.group(2) or ""
                m_ts = _LOG_TS_RE.search(ln)
                ws_connected_at = m_ts.group(1) if m_ts else ""
                continue

            lower = ln.lower()
            is_err_or_down = (
                "received signal" in lower
                or "shutting down" in lower
                or "1000040351" in ln
                or "incorrect domain name" in lower
                or "connectionclosed" in lower
                or "handshake" in lower and "error" in lower
                or "[error]" in lower
                or "ws client failed" in lower
                or "traceback" in lower
            )
            if is_err_or_down:
                last_down_idx = idx
                ws_error = _redact_feishu_text(ln, extra_literals, masked_ids)[:200]

        if last_ws_idx >= 0 and last_ws_idx > last_down_idx:
            return {
                "ws_connected": True,
                "ws_endpoint": ws_endpoint,
                "conn_id": conn_id,
                "ws_connected_at": ws_connected_at,
                "ws_error": "",
            }
        if last_down_idx >= 0:
            return {
                "ws_connected": False,
                "ws_endpoint": "",
                "conn_id": "",
                "ws_connected_at": "",
                "ws_error": ws_error,
            }
        return {
            "ws_connected": False,
            "ws_endpoint": "",
            "conn_id": "",
            "ws_connected_at": "",
            "ws_error": "",
        }

    def _read_sessions_summary(
        self,
        extra_literals: tuple[str, ...] = (),
        masked_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "total": 0,
            "active": 0,
            "running": 0,
            "idle": 0,
            "waiting_approval": 0,
            "items": [],
        }
        if not os.path.isdir(self.sessions_dir):
            return summary

        items: list[dict[str, Any]] = []
        for path in sorted(glob.glob(os.path.join(self.sessions_dir, "session_*.json"))):
            try:
                st = os.stat(path)
            except OSError:
                continue
            with self._lock:
                cached = self._sess_cache.get(path)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                obj = cached[2]
            else:
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        loaded = json.load(f)
                except Exception:
                    continue
                if not isinstance(loaded, dict):
                    continue
                obj = loaded
                with self._lock:
                    self._sess_cache[path] = (st.st_mtime_ns, st.st_size, obj)
            summary["total"] += 1
            status = str(obj.get("status") or "idle").strip().lower()
            is_active = bool(obj.get("active")) and status != "exited"
            if not is_active:
                continue
            summary["active"] += 1
            if status == "waiting_approval":
                summary["waiting_approval"] += 1
            elif status == "running":
                summary["running"] += 1
            else:
                summary["idle"] += 1
            try:
                sid = int(obj.get("short_id") or 0)
            except (TypeError, ValueError):
                sid = 0
            items.append(
                {
                    "short_id": sid,
                    "project": _redact_feishu_text(
                        str(obj.get("project") or ""), extra_literals, masked_ids
                    )[:64],
                    "status": status,
                    "tty": str(obj.get("tty") or "")[:32],
                    "etime": str(obj.get("etime") or "")[:20],
                    "has_iterm": bool(obj.get("iterm_session_id")),
                    "has_tmux": bool(obj.get("tmux_pane")),
                    "approval_hint": _redact_feishu_text(
                        str(obj.get("approval_hint") or ""), extra_literals, masked_ids
                    )[:120],
                    "screen_snippet": _redact_feishu_text(
                        str(obj.get("screen_snippet") or ""), extra_literals, masked_ids
                    )[:120],
                    "updated_at": int(obj.get("updated_at") or 0),
                }
            )
        items.sort(key=lambda x: (x["short_id"] if x["short_id"] > 0 else 999999, x["project"]))
        summary["items"] = items[:12]
        return summary

    def _collect_uncached(self, now_sec: int | None = None) -> dict[str, Any]:
        now = int(now_sec if now_sec is not None else time.time())
        installed = os.path.isdir(self.bridge_dir) and (
            os.path.isfile(self.cli_bin) or os.path.isfile(self.daemon_script)
        )
        cfg, secrets_tuple, masked_ids_tuple = self._load_masked_config()

        if not self.enable_probe:
            return {
                "installed": installed,
                "bridge_dir": self.bridge_dir,
                "cli_bin": self.cli_bin if os.path.isfile(self.cli_bin) else "",
                "status": "stopped",
                "running": False,
                "state_label": "已禁用探测",
                "pid": None,
                "ppid": None,
                "uptime_sec": 0,
                "rss_mib": None,
                "command": "",
                "launchd_label": self.launchctl_label,
                "launchd_loaded": False,
                "launchd_pid": None,
                "launchd_last_exit": None,
                "ws_connected": None,
                "ws_endpoint": "",
                "conn_id": "",
                "ws_connected_at": "",
                "stay_awake": False,
                "caffeinate_pid": None,
                "config": cfg,
                "sessions": {
                    "total": 0,
                    "active": 0,
                    "running": 0,
                    "idle": 0,
                    "waiting_approval": 0,
                    "items": [],
                },
                "log_path": self.bridge_log_path,
                "log_tail": [],
                "err_log_tail": [],
                "checked_at": now,
                "error": "",
            }

        if not installed:
            return {
                "installed": False,
                "bridge_dir": self.bridge_dir,
                "cli_bin": "",
                "status": "unavailable",
                "running": False,
                "state_label": "未部署飞书桥接",
                "pid": None,
                "ppid": None,
                "uptime_sec": 0,
                "rss_mib": None,
                "command": "",
                "launchd_label": self.launchctl_label,
                "launchd_loaded": False,
                "launchd_pid": None,
                "launchd_last_exit": None,
                "ws_connected": False,
                "ws_endpoint": "",
                "conn_id": "",
                "ws_connected_at": "",
                "stay_awake": False,
                "caffeinate_pid": None,
                "config": cfg,
                "sessions": {
                    "total": 0,
                    "active": 0,
                    "running": 0,
                    "idle": 0,
                    "waiting_approval": 0,
                    "items": [],
                },
                "log_path": self.bridge_log_path,
                "log_tail": [],
                "err_log_tail": [],
                "checked_at": now,
                "error": f"未在 {self.bridge_dir} 检测到 agy-feishu-bridge 部署文件",
            }

        rc_lc, out_lc, _ = self._cmd_runner(["launchctl", "list", self.launchctl_label], 2.0)
        lc_info = self.parse_launchctl_output(rc_lc, out_lc)
        lock_pid = self._read_pid_file(self.lock_path)
        cand_pid = lc_info["pid"] or lock_pid
        ps_info = self._inspect_pid(cand_pid, secrets_tuple, masked_ids_tuple)

        # StayAwake caffeinate probe
        caff_cand_pid = self._read_pid_file(self.caffeinate_pid_path)
        caff_ps = self._inspect_pid(caff_cand_pid, secrets_tuple, masked_ids_tuple)
        caff_cmd_low = (caff_ps["command"] or "").lower()
        stay_awake = bool(caff_ps["alive"] and ("caffeinate" in caff_cmd_low or not caff_cmd_low))
        caffeinate_pid = caff_cand_pid if stay_awake else None

        bridge_log_raw = self._read_text_tail(self.bridge_log_path, max_bytes=65536)
        log_tail: list[str] = []
        if bridge_log_raw:
            for ln in bridge_log_raw.splitlines():
                clean = _redact_feishu_text(ln, secrets_tuple, masked_ids_tuple).strip()
                if clean:
                    log_tail.append(clean[:220])
            log_tail = log_tail[-18:]

        err_log_raw = self._read_text_tail(self.err_log_path, max_bytes=16384)
        err_log_tail: list[str] = []
        if err_log_raw:
            for ln in err_log_raw.splitlines():
                clean = _redact_feishu_text(ln, secrets_tuple, masked_ids_tuple).strip()
                if clean:
                    err_log_tail.append(clean[:220])
            err_log_tail = err_log_tail[-10:]

        ws_info = self.analyze_bridge_log(bridge_log_raw, secrets_tuple, masked_ids_tuple)
        sessions_summary = self._read_sessions_summary(secrets_tuple, masked_ids_tuple)
        errors: list[str] = []

        creds_ready = cfg["app_id_configured"] and cfg["app_secret_configured"]
        if not creds_ready:
            running = bool(ps_info["alive"])
            status = "degraded"
            state_label = "未配置凭证"
            ws_connected = False
            errors.append("config.json 缺少 App ID 或 App Secret")
        elif ps_info["alive"]:
            running = True
            ws_connected = bool(ws_info["ws_connected"])
            if ws_connected:
                status = "running"
                state_label = "已连接 · 已配对" if cfg["owner_paired"] else "已连接 · 待配对"
            elif ws_info["ws_error"]:
                status = "degraded"
                state_label = "进程存活 · WS 异常"
                errors.append(ws_info["ws_error"])
            elif ps_info["uptime_sec"] <= 15:
                status = "running"
                state_label = "启动连接中"
            else:
                status = "degraded"
                state_label = "进程存活 · WS 未连"
                errors.append("守护进程运行中，但 bridge.log 未检测到活跃 WebSocket 长连接")
        else:
            running = False
            status = "stopped"
            state_label = "已停止"
            ws_connected = False
            ws_info["ws_endpoint"] = ""
            ws_info["conn_id"] = ""
            if lc_info["loaded"] and lc_info["last_exit"] not in (None, 0):
                errors.append(f"launchd 上次退出码 {lc_info['last_exit']}")
            if err_log_tail:
                errors.append(err_log_tail[-1])

        return {
            "installed": True,
            "bridge_dir": self.bridge_dir,
            "cli_bin": self.cli_bin if os.path.isfile(self.cli_bin) else "",
            "status": status,
            "running": running,
            "state_label": state_label,
            "pid": cand_pid if running else None,
            "ppid": ps_info["ppid"] if running else None,
            "uptime_sec": ps_info["uptime_sec"] if running else 0,
            "rss_mib": ps_info["rss_mib"] if running else None,
            "command": ps_info["command"] if running else "",
            "launchd_label": self.launchctl_label,
            "launchd_loaded": lc_info["loaded"],
            "launchd_pid": lc_info["pid"],
            "launchd_last_exit": lc_info["last_exit"],
            "ws_connected": ws_connected,
            "ws_endpoint": ws_info["ws_endpoint"] if running else "",
            "conn_id": ws_info["conn_id"] if running else "",
            "ws_connected_at": ws_info["ws_connected_at"] if running else "",
            "stay_awake": stay_awake,
            "caffeinate_pid": caffeinate_pid,
            "config": cfg,
            "sessions": sessions_summary,
            "log_path": self.bridge_log_path,
            "log_tail": log_tail,
            "err_log_tail": err_log_tail,
            "checked_at": now,
            "error": _redact_feishu_text(
                " · ".join(errors), secrets_tuple, masked_ids_tuple
            )[:260],
        }

    def collect(
        self,
        *,
        force_refresh: bool = False,
        now_sec: int | None = None,
    ) -> dict[str, Any]:
        """Return cached or fresh `agy-feishu-bridge` daemon telemetry (with singleflight coalescing)."""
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

    def toggle(self, action: str) -> dict[str, Any]:
        """Execute `agy-feishu start|stop|restart|stayawake on|off` under a serialized lock."""
        act = str(action or "").strip().lower()
        argv_map = {
            "start": ["start"],
            "stop": ["stop"],
            "restart": ["restart"],
            "stayawake_on": ["stayawake", "on"],
            "stayawake_off": ["stayawake", "off"],
        }
        if act not in argv_map:
            return {
                "ok": False,
                "error": "invalid_action",
                "message": "仅支持 start / stop / restart / stayawake_on / stayawake_off 操作",
                "feishu_bridge": self.collect(),
            }

        if not os.path.isfile(self.cli_bin):
            return {
                "ok": False,
                "action": act,
                "error": "not_installed",
                "message": f"未找到控制脚本 {self.cli_bin}",
                "feishu_bridge": self.collect(force_refresh=True),
            }

        argv = [self.cli_bin] + argv_map[act]
        with self._toggle_lock:
            rc, out, err = self._cmd_runner(argv, 15.0)
            with self._lock:
                self._cache_gen += 1
                self._cached = None
                self._cached_at = 0.0
            fresh = self.collect(force_refresh=True)
            if (
                rc == 0
                and act in ("start", "restart")
                and self._is_default_runner
                and not fresh.get("ws_connected")
            ):
                # Give lark_oapi WebSocket handshake up to ~1.2s to write `connected to wss://`
                for _ in range(6):
                    time.sleep(0.2)
                    fresh = self.collect(force_refresh=True)
                    if fresh.get("ws_connected"):
                        break

        _, secrets_tuple, masked_ids_tuple = self._load_masked_config()
        raw_msg = _redact_feishu_text(
            (err or out or "").strip(), secrets_tuple, masked_ids_tuple
        )
        first_line = next((ln.strip() for ln in raw_msg.splitlines() if ln.strip()), "")
        if rc != 0:
            return {
                "ok": False,
                "action": act,
                "returncode": rc,
                "error": "command_failed",
                "message": first_line or f"agy-feishu {act} 返回退出码 {rc}",
                "feishu_bridge": fresh,
            }

        default_msgs = {
            "start": f"已启动飞书桥接 (PID {fresh['pid']})" if fresh.get("pid") else "已启动飞书桥接守护进程",
            "stop": "已停止飞书桥接守护进程",
            "restart": f"已重启飞书桥接 (PID {fresh['pid']})" if fresh.get("pid") else "已重启飞书桥接守护进程",
            "stayawake_on": "已开启防休眠保护 (StayAwake ON)",
            "stayawake_off": "已关闭防休眠保护 (StayAwake OFF)",
        }
        return {
            "ok": True,
            "action": act,
            "returncode": rc,
            "message": first_line or default_msgs[act],
            "feishu_bridge": fresh,
        }
