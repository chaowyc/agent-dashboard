"""Remote Control & Away Mode operations with AGY Dashboard primary API and local fallback."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from .env_config import BASE_DIR
from .terminal_ctl import _run_cmd, redact_secrets, resolve_agy_bin

_DEFAULT_DASHBOARD_URL = "http://127.0.0.1:8795"
_PORTAL_URL = "https://antigravity.google.com/remote"

_DAEMON_STATE_RE = re.compile(r"^\s*Daemon\s+state\s*=\s*(\S+)\s*$", re.IGNORECASE)
_DAEMON_PID_RE = re.compile(r"^\s*Daemon\s+pid\s*=\s*(\d+)\s*$", re.IGNORECASE)
_DAEMON_STATUS_RE = re.compile(r"^\s*Daemon\s+status\s*:\s*(.+?)\s*$", re.IGNORECASE)
_INSTANCE_LINE_RE = re.compile(
    r"^\s*Instance\s+name\s*:\s*([A-Za-z0-9][A-Za-z0-9._-]{1,127})(?:\s*\([^)]*?(https?://[^\s)]+)[^)]*\))?",
    re.IGNORECASE,
)
_CLI_LOG_FILE_RE = re.compile(r"(/[^\r\n]*?/cli-\d+_\d+\.log)\s*$")
_TCP_LINE_RE = re.compile(r"\bTCP\s+(\S+)\s+\((\w+)\)\s*$")
_STAYAWAKE_ON_RE = re.compile(r"StayAwake\s*:\s*ON(?:\s*\(caffeinate\s+PID\s+(\d+)\))?", re.IGNORECASE)


def _resolve_default_dashboard_url() -> str:
    env_url = (os.environ.get("AGY_DASHBOARD_URL") or "").strip().rstrip("/")
    if env_url:
        return env_url
    raw_port = (os.environ.get("AGY_DASHBOARD_PORT") or "").strip()
    if raw_port.isdigit() and 1 <= int(raw_port) <= 65535:
        return f"http://127.0.0.1:{int(raw_port)}"
    return _DEFAULT_DASHBOARD_URL


def _dashboard_base(dashboard_url: str = "") -> str:
    explicit = (dashboard_url or "").strip().rstrip("/")
    if explicit:
        return explicit
    return _resolve_default_dashboard_url()


def _resolve_agy_feishu_cli() -> str:
    for cand in (
        os.path.join(BASE_DIR, "agy-feishu"),
        os.path.expanduser("~/.gemini/feishu_bridge/agy-feishu"),
        shutil.which("agy-feishu") or "",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 8.0,
) -> Tuple[bool, int, Optional[Dict[str, Any]], str]:
    """Perform a proxy-bypassed JSON HTTP request against local Dashboard."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {"Accept": "application/json"}
    data_bytes: Optional[bytes] = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            raw = resp.read().decode("utf-8", errors="replace")
            obj = json.loads(raw) if raw.strip() else {}
            if isinstance(obj, dict):
                return True, status, obj, ""
            return False, status, None, "Dashboard 返回非 JSON 对象"
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 500) or 500)
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            obj = json.loads(raw) if raw.strip() else None
        except Exception:
            obj = None
        if isinstance(obj, dict):
            err_msg = redact_secrets(str(obj.get("message") or obj.get("error") or f"HTTP {status}"))
            return False, status, obj, err_msg
        return False, status, None, redact_secrets(f"Dashboard HTTP {status}: {exc.reason}")
    except Exception as exc:
        return False, 0, None, redact_secrets(str(exc))


def _analyze_cli_log_tail(log_path: str) -> Dict[str, Any]:
    if not log_path or not os.path.isfile(log_path):
        return {"cloud_connected": None, "cloud_state": "unknown", "cloud_reason": ""}
    try:
        sz = os.path.getsize(log_path)
        with open(log_path, "rb") as f:
            if sz > 131072:
                f.seek(sz - 131072)
                f.readline()
            txt = f.read().decode("utf-8", errors="replace")
    except OSError:
        return {"cloud_connected": None, "cloud_state": "unknown", "cloud_reason": ""}

    latest_ok = -1
    latest_down = -1
    latest_auth_err = -1
    latest_auth_ok = -1
    latest_enabled = -1
    for idx, ln in enumerate(txt.splitlines()):
        if (
            "Connection status: Connected" in ln
            or "Applying refreshed authorized key bundle" in ln
            or "Upgraded to authenticated WebRTC DataChannel" in ln
        ):
            latest_ok = idx
        if "Remote control enabled, starting connection" in ln:
            latest_enabled = idx
        if "has_token=true" in ln or "Headless auth: authenticated" in ln or "Auth succeeded" in ln:
            latest_auth_ok = idx
        if (
            "has_token=false" in ln
            or "You are not logged into Antigravity" in ln
            or "Auth mode is unspecified" in ln
        ):
            latest_auth_err = idx
        if (
            "Remote control disabled, stopping connection" in ln
            or "WebChannel OnClose callback triggered" in ln
            or "Connection loop exited" in ln
            or "Polling loop terminated cleanly" in ln
            or "Connection ended with error:" in ln
        ):
            latest_down = idx

    if latest_auth_err > max(latest_ok, latest_auth_ok):
        return {
            "cloud_connected": False,
            "cloud_state": "auth_lost",
            "cloud_reason": "CLI 日志检测到登录凭证失效/未认证，需重新登录 agy 或检查认证状态",
        }
    if latest_down > latest_ok:
        return {
            "cloud_connected": False,
            "cloud_state": "disconnected",
            "cloud_reason": "CLI 日志检测到 WebChannel 连接已关闭",
        }
    if latest_ok >= 0:
        return {"cloud_connected": True, "cloud_state": "connected", "cloud_reason": ""}
    if latest_enabled >= 0 or latest_auth_ok >= 0:
        return {"cloud_connected": None, "cloud_state": "starting", "cloud_reason": ""}
    return {"cloud_connected": None, "cloud_state": "unknown", "cloud_reason": ""}


def _probe_remote_fallback() -> Dict[str, Any]:
    """Direct CLI fallback probe when AGY Dashboard is unreachable."""
    agy_bin = resolve_agy_bin()
    if not agy_bin:
        return {
            "installed": False,
            "running": False,
            "status": "unavailable",
            "state_label": "未安装 agy",
            "cloud_connected": None,
            "cloud_state": "unknown",
            "cloud_reason": "未找到可执行 agy 二进制",
            "pid": None,
            "instance_name": "",
            "portal_url": _PORTAL_URL,
            "outbound_conns": None,
            "error": "未找到 agy CLI",
            "auto_reconnect": {},
        }

    rc, out, err = _run_cmd([agy_bin, "remote-control", "status"], timeout=5.0)
    combined = (out or "") + "\n" + (err or "")
    daemon_states: List[str] = []
    pid: Optional[int] = None
    instance_name = ""
    portal_url = ""
    status_text = ""

    for raw_ln in combined.splitlines():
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
            status_text = m_stat.group(1).strip()
            continue
        m_inst = _INSTANCE_LINE_RE.match(ln)
        if m_inst:
            cand = m_inst.group(1).strip()
            if cand.lower() != "not":
                instance_name = cand
                if m_inst.group(2):
                    portal_url = m_inst.group(2).strip()

    pid_alive = False
    if pid and pid > 0:
        rc_ps, out_ps, _ = _run_cmd(["/bin/ps", "-p", str(pid), "-o", "pid="], timeout=2.0)
        pid_alive = rc_ps == 0 and bool(out_ps.strip())

    outbound_conns: Optional[int] = None
    cli_log_path = ""
    if pid_alive and pid:
        lsof_bin = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else (shutil.which("lsof") or "lsof")
        rc_l, out_l, _ = _run_cmd([lsof_bin, "-nP", "-p", str(pid)], timeout=3.0)
        if rc_l == 0 and out_l:
            conns = 0
            for ln in out_l.splitlines():
                if not cli_log_path:
                    m_cf = _CLI_LOG_FILE_RE.search(ln)
                    if m_cf:
                        cli_log_path = m_cf.group(1).strip()
                m_tcp = _TCP_LINE_RE.search(ln)
                if m_tcp and m_tcp.group(2).upper() == "ESTABLISHED":
                    ep = m_tcp.group(1)
                    remote = ep.split("->", 1)[1] if "->" in ep else ep
                    if not (
                        remote.startswith("127.0.0.1:")
                        or remote.startswith("[::1]:")
                        or remote.startswith("localhost:")
                    ):
                        conns += 1
            outbound_conns = conns

    log_health = _analyze_cli_log_tail(cli_log_path) if pid_alive else {
        "cloud_connected": False if ("running" in daemon_states or status_text) else None,
        "cloud_state": "stopped",
        "cloud_reason": "",
    }
    cloud_connected = log_health["cloud_connected"]
    cloud_state = log_health["cloud_state"]
    cloud_reason = log_health["cloud_reason"]

    if pid_alive:
        if cloud_connected is False:
            st = "degraded"
            lbl = "云端断连 (本地存活)"
        elif cloud_connected is True:
            st = "running"
            lbl = "云端在线"
        else:
            st = "running"
            lbl = "运行中 (检测中)"
    elif "running" in daemon_states:
        st = "degraded"
        lbl = "守护进程异常退出"
        cloud_connected = False
        cloud_state = "process_crashed"
        cloud_reason = "launchd 记录运行中但进程未存活"
    else:
        st = "stopped"
        lbl = "未启动"
        cloud_connected = None
        cloud_state = "stopped"

    err_msg = ""
    if rc != 0 and not pid_alive and not combined.strip():
        err_msg = f"agy remote-control status 退出码 {rc}"

    return {
        "installed": True,
        "running": pid_alive,
        "status": st,
        "state_label": lbl,
        "cloud_connected": cloud_connected,
        "cloud_state": cloud_state,
        "cloud_reason": redact_secrets(cloud_reason),
        "pid": pid if pid_alive else None,
        "instance_name": instance_name,
        "portal_url": portal_url or _PORTAL_URL,
        "outbound_conns": outbound_conns,
        "error": redact_secrets(err_msg),
        "auto_reconnect": {},
    }


def get_remote_control_status(
    *,
    refresh: bool = True,
    dashboard_url: str = "",
) -> Dict[str, Any]:
    """Query `agy remote-control` status via Dashboard (with offline CLI fallback)."""
    base = _dashboard_base(dashboard_url)
    url = f"{base}/api/remote-control?refresh={1 if refresh else 0}"
    ok_http, _, data, err = _http_json(url, method="GET", timeout=6.0)
    if ok_http and isinstance(data, dict) and isinstance(data.get("remote_control"), dict):
        rc = dict(data["remote_control"])
        return {
            "ok": True,
            "source": "dashboard",
            "fallback": False,
            "message": "",
            "remote_control": rc,
            "error": "",
        }

    rc_fb = _probe_remote_fallback()
    return {
        "ok": bool(rc_fb.get("installed")),
        "source": "fallback",
        "fallback": True,
        "message": f"Dashboard 离线 ({err or '连接失败'})，已回退本地直连探测",
        "remote_control": rc_fb,
        "error": redact_secrets(err),
    }


def force_restart_remote_control(
    *,
    wait_sec: float = 12.0,
    dashboard_url: str = "",
) -> Dict[str, Any]:
    """Force reset circuit breaker & restart `agy remote-control`, waiting briefly for cloud handshake."""
    base = _dashboard_base(dashboard_url)
    ok_http, status_code, data, err = _http_json(
        f"{base}/api/remote-control",
        method="POST",
        payload={"action": "reset_breaker", "reconnect": True},
        timeout=18.0,
    )

    if isinstance(data, dict) and isinstance(data.get("remote_control"), dict):
        rc = dict(data["remote_control"])
        msg = redact_secrets(str(data.get("message") or ""))
        deadline = time.monotonic() + max(0.0, float(wait_sec))
        while rc.get("running") and rc.get("cloud_connected") is None and time.monotonic() < deadline:
            time.sleep(1.5)
            ok_poll, _, poll_data, _ = _http_json(f"{base}/api/remote-control?refresh=1", method="GET", timeout=5.0)
            if ok_poll and isinstance(poll_data, dict) and isinstance(poll_data.get("remote_control"), dict):
                rc = dict(poll_data["remote_control"])
                if rc.get("cloud_connected") is not None or not rc.get("running"):
                    break
        return {
            "ok": bool(data.get("ok", ok_http)) and bool(rc.get("running")),
            "source": "dashboard",
            "fallback": False,
            "message": msg or ("已强制重启 Remote Control" if rc.get("running") else "Remote 重启未就绪"),
            "remote_control": rc,
            "error": redact_secrets(str(data.get("error") or err or "")) if not data.get("ok", ok_http) else "",
        }

    # Dashboard unreachable -> direct CLI fallback
    agy_bin = resolve_agy_bin()
    if not agy_bin:
        return {
            "ok": False,
            "source": "fallback",
            "fallback": True,
            "message": f"Dashboard 离线 ({err}) 且未找到 agy CLI，无法强制重连",
            "remote_control": _probe_remote_fallback(),
            "error": redact_secrets(err or "agy not installed"),
        }

    _run_cmd([agy_bin, "remote-control", "stop"], timeout=10.0)
    rc_start, out_s, err_s = _run_cmd([agy_bin, "remote-control", "start"], timeout=12.0)
    rc_fb = _probe_remote_fallback()
    deadline = time.monotonic() + max(0.0, min(float(wait_sec), 10.0))
    while time.monotonic() < deadline and rc_fb.get("running") and rc_fb.get("cloud_connected") is None:
        time.sleep(1.5)
        rc_fb = _probe_remote_fallback()

    raw_line = next((ln.strip() for ln in ((err_s or out_s) or "").splitlines() if ln.strip()), "")
    ok_res = (rc_start == 0) and bool(rc_fb.get("running"))
    return {
        "ok": ok_res,
        "source": "fallback",
        "fallback": True,
        "message": redact_secrets(
            f"Dashboard 离线（{err or f'HTTP {status_code}'}），已通过本机 CLI 直接强制重启 Remote Control"
            + (f"：{raw_line}" if raw_line else "")
        ),
        "remote_control": rc_fb,
        "error": "" if ok_res else redact_secrets(raw_line or f"exit {rc_start}"),
    }


def connect_remote_control(
    *,
    wait_sec: float = 12.0,
    dashboard_url: str = "",
) -> Dict[str, Any]:
    """On-demand connect: idempotently start or recover `agy remote-control` only when needed."""
    base = _dashboard_base(dashboard_url)
    ok_http, status_code, data, err = _http_json(
        f"{base}/api/remote-control",
        method="POST",
        payload={"action": "connect"},
        timeout=18.0,
    )

    if isinstance(data, dict) and isinstance(data.get("remote_control"), dict):
        rc = dict(data["remote_control"])
        msg = redact_secrets(str(data.get("message") or ""))
        deadline = time.monotonic() + max(0.0, float(wait_sec))
        while rc.get("running") and rc.get("cloud_connected") is None and time.monotonic() < deadline:
            time.sleep(1.5)
            ok_poll, _, poll_data, _ = _http_json(f"{base}/api/remote-control?refresh=1", method="GET", timeout=5.0)
            if ok_poll and isinstance(poll_data, dict) and isinstance(poll_data.get("remote_control"), dict):
                rc = dict(poll_data["remote_control"])
                if rc.get("cloud_connected") is not None or not rc.get("running"):
                    break
        inst = str(rc.get("instance_name") or "").strip()
        if rc.get("running") and rc.get("cloud_connected") is True:
            final_msg = f"🟢 Remote 已连接{f' ({inst})' if inst else ''} · 用完可点「断开 Remote」节省资源"
        else:
            final_msg = msg or ("🔵 Remote 启动中，请稍候片刻再打开网页端" if rc.get("running") else "⚠️ Remote 连接未就绪")
        return {
            "ok": bool(data.get("ok", ok_http)) and bool(rc.get("running")),
            "source": "dashboard",
            "fallback": False,
            "message": redact_secrets(final_msg),
            "remote_control": rc,
            "error": redact_secrets(str(data.get("error") or err or "")) if not data.get("ok", ok_http) else "",
        }

    # Dashboard unreachable -> direct CLI fallback
    agy_bin = resolve_agy_bin()
    if not agy_bin:
        return {
            "ok": False,
            "source": "fallback",
            "fallback": True,
            "message": f"Dashboard 离线 ({err}) 且未找到 agy CLI，无法按需连接 Remote",
            "remote_control": _probe_remote_fallback(),
            "error": redact_secrets(err or "agy not installed"),
        }

    pre = _probe_remote_fallback()
    if pre.get("running") and pre.get("cloud_connected") is True:
        inst = str(pre.get("instance_name") or "").strip()
        return {
            "ok": True,
            "source": "fallback",
            "fallback": True,
            "message": redact_secrets(f"🟢 Remote 已在线{f' ({inst})' if inst else ''}（直连探测）"),
            "remote_control": pre,
            "error": "",
        }
    if pre.get("running") or pre.get("status") == "degraded":
        _run_cmd([agy_bin, "remote-control", "stop"], timeout=10.0)
    rc_start, out_s, err_s = _run_cmd([agy_bin, "remote-control", "start"], timeout=12.0)
    rc_fb = _probe_remote_fallback()
    deadline = time.monotonic() + max(0.0, min(float(wait_sec), 10.0))
    while time.monotonic() < deadline and rc_fb.get("running") and rc_fb.get("cloud_connected") is None:
        time.sleep(1.5)
        rc_fb = _probe_remote_fallback()

    raw_line = next((ln.strip() for ln in ((err_s or out_s) or "").splitlines() if ln.strip()), "")
    ok_res = (rc_start == 0) and bool(rc_fb.get("running"))
    inst = str(rc_fb.get("instance_name") or "").strip()
    return {
        "ok": ok_res,
        "source": "fallback",
        "fallback": True,
        "message": redact_secrets(
            (f"🟢 已按需连接 Remote{f' ({inst})' if inst else ''}（Dashboard 离线直连）" if ok_res else f"⚠️ 按需启动 Remote 失败：{raw_line or err or f'HTTP {status_code}'}")
        ),
        "remote_control": rc_fb,
        "error": "" if ok_res else redact_secrets(raw_line or f"exit {rc_start}"),
    }


def stop_remote_control(
    *,
    dashboard_url: str = "",
) -> Dict[str, Any]:
    """On-demand disconnect: cleanly stop `agy remote-control` when user finishes using Remote."""
    base = _dashboard_base(dashboard_url)
    ok_http, status_code, data, err = _http_json(
        f"{base}/api/remote-control",
        method="POST",
        payload={"action": "stop"},
        timeout=15.0,
    )
    if isinstance(data, dict) and isinstance(data.get("remote_control"), dict):
        rc = dict(data["remote_control"])
        stopped_ok = bool(data.get("ok", ok_http)) and not bool(rc.get("running"))
        msg = "🔌 已断开并停止 Remote Control（按需待命，不再后台空转重连）" if stopped_ok else redact_secrets(str(data.get("message") or "停止未完全确认"))
        return {
            "ok": bool(data.get("ok", ok_http)),
            "source": "dashboard",
            "fallback": False,
            "message": msg,
            "remote_control": rc,
            "error": redact_secrets(str(data.get("error") or err or "")) if not data.get("ok", ok_http) else "",
        }

    agy_bin = resolve_agy_bin()
    if not agy_bin:
        return {
            "ok": False,
            "source": "fallback",
            "fallback": True,
            "message": f"Dashboard 离线 ({err}) 且未找到 agy CLI，无法断开 Remote",
            "remote_control": _probe_remote_fallback(),
            "error": redact_secrets(err or "agy not installed"),
        }
    rc_stop, out_s, err_s = _run_cmd([agy_bin, "remote-control", "stop"], timeout=10.0)
    rc_fb = _probe_remote_fallback()
    raw_line = next((ln.strip() for ln in ((err_s or out_s) or "").splitlines() if ln.strip()), "")
    ok_res = (rc_stop == 0) or (not bool(rc_fb.get("running")))
    return {
        "ok": ok_res,
        "source": "fallback",
        "fallback": True,
        "message": redact_secrets(
            "🔌 已通过本机 CLI 断开 Remote Control（按需待命）"
            if ok_res
            else f"⚠️ 停止 Remote 失败（{err or f'HTTP {status_code}'}）：{raw_line}"
        ),
        "remote_control": rc_fb,
        "error": "" if ok_res else redact_secrets(raw_line or f"exit {rc_stop}"),
    }


def _probe_stayawake_fallback() -> Tuple[bool, Optional[int], str]:
    cli = _resolve_agy_feishu_cli()
    if not cli:
        return False, None, "未找到 agy-feishu CLI"
    rc, out, err = _run_cmd([cli, "stayawake", "status"], timeout=4.0)
    txt = redact_secrets(((out or "") + "\n" + (err or "")).strip())
    m = _STAYAWAKE_ON_RE.search(txt)
    if m:
        cpid = int(m.group(1)) if m.group(1) else None
        return True, cpid, txt
    return False, None, txt or f"exit {rc}"


def _read_local_away_enabled(away_state_path: str) -> Optional[bool]:
    if not away_state_path or not os.path.isfile(away_state_path):
        return None
    try:
        with open(away_state_path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        if isinstance(obj, dict) and "enabled" in obj:
            return bool(obj.get("enabled"))
    except Exception:
        pass
    return None


def _away_mode_fallback(act: str, dash_err: str, away_state_path: str = "") -> Dict[str, Any]:
    cli = _resolve_agy_feishu_cli()
    agy_bin = resolve_agy_bin()
    rc_started = False

    if act == "enter":
        if cli:
            _run_cmd([cli, "stayawake", "on"], timeout=6.0)
        enabled = True
    elif act == "exit":
        if cli:
            _run_cmd([cli, "stayawake", "off"], timeout=6.0)
        enabled = False
    else:
        saved = _read_local_away_enabled(away_state_path)
        stay_on_pre, _, _ = _probe_stayawake_fallback()
        enabled = saved if saved is not None else stay_on_pre

    stay_on, cpid, _ = _probe_stayawake_fallback()
    rc_fb = _probe_remote_fallback()

    checks: List[Dict[str, str]] = [
        {
            "id": "stayawake",
            "label": "防休眠",
            "status": "pass" if stay_on else ("fail" if enabled else "idle"),
            "detail": f"caffeinate -dimsu 运行中 (PID {cpid})" if stay_on else "未启用系统防休眠",
        },
        {
            "id": "remote",
            "label": "Remote 隧道",
            "status": (
                "pass"
                if (rc_fb.get("running") and rc_fb.get("cloud_connected") is True)
                else ("warn" if rc_fb.get("running") or rc_fb.get("status") == "degraded" else "idle")
            ),
            "detail": (
                f"在线 · {rc_fb.get('instance_name') or 'Remote'} (PID {rc_fb.get('pid')})"
                if rc_fb.get("running") and rc_fb.get("cloud_connected") is True
                else (
                    "按需连接 · 当前未开启（需要时点「🔗 连接 Remote」）"
                    if rc_fb.get("status") == "stopped" and not rc_fb.get("running")
                    else (rc_fb.get("cloud_reason") or rc_fb.get("state_label") or "未运行")
                )
            ),
        },
        {
            "id": "feishu",
            "label": "飞书桥接",
            "status": "pass",
            "detail": "飞书长连接当前在线（直接响应本指令）",
        },
        {
            "id": "approvals",
            "label": "确认强提醒",
            "status": "warn" if enabled else "idle",
            "detail": (
                "Dashboard 离线：仅飞书 Watchdog 6s 极速巡检生效（缺少 Dashboard 进程监控）"
                if enabled
                else "未开启离开模式"
            ),
        },
    ]

    statuses = [c["status"] for c in checks]
    overall = "idle" if not enabled else ("error" if "fail" in statuses else ("warn" if "warn" in statuses else "ok"))

    if act == "enter":
        msg = "Dashboard 离线，已降级开启本机防休眠 + 6s 飞书强巡检" + ("（并已拉起 Remote）" if rc_started else "")
    elif act == "exit":
        msg = "Dashboard 离线，已降级关闭本机防休眠与飞书强巡检"
    else:
        msg = f"Dashboard 离线 ({dash_err or '未运行'})，已返回本地降级状态"

    return {
        "ok": True,
        "action": act,
        "source": "fallback",
        "fallback": True,
        "message": redact_secrets(msg),
        "away_mode": {
            "enabled": enabled,
            "active_duration_sec": 0,
            "checklist": {
                "overall": overall,
                "checks": checks,
                "power": {"on_ac": None, "source": "unknown", "label": "Dashboard 离线未探测电源"},
                "pending_count": 0,
                "checked_at": int(time.time()),
            },
            "stats": {},
        },
        "remote_control": rc_fb,
        "feishu_bridge": {"stay_awake": stay_on, "caffeinate_pid": cpid},
        "error": redact_secrets(dash_err),
    }


def away_mode_command(
    action: str = "status",
    *,
    dashboard_url: str = "",
    away_state_path: str = "",
) -> Dict[str, Any]:
    """Read, check, enable, or disable Away Mode via Dashboard (`suppress_feishu_notify=True`) with fallback."""
    raw_act = (action or "status").strip().lower()
    alias = {
        "on": "enter",
        "enable": "enter",
        "start": "enter",
        "enter": "enter",
        "off": "exit",
        "disable": "exit",
        "stop": "exit",
        "exit": "exit",
        "check": "check",
        "verify": "check",
        "status": "status",
    }
    act = alias.get(raw_act, "status")
    base = _dashboard_base(dashboard_url)

    if act in ("enter", "exit", "check"):
        ok_http, _, data, err = _http_json(
            f"{base}/api/away-mode",
            method="POST",
            payload={"action": act, "suppress_feishu_notify": True},
            timeout=18.0,
        )
        if isinstance(data, dict) and isinstance(data.get("away_mode"), dict):
            return {
                "ok": bool(data.get("ok", ok_http)),
                "action": act,
                "source": "dashboard",
                "fallback": False,
                "message": redact_secrets(str(data.get("message") or "")),
                "away_mode": dict(data["away_mode"]),
                "remote_control": dict(data.get("remote_control") or {}),
                "feishu_bridge": dict(data.get("feishu_bridge") or {}),
                "error": redact_secrets(str(data.get("error") or err or "")) if not data.get("ok", ok_http) else "",
            }
        return _away_mode_fallback(act, err, away_state_path=away_state_path)

    # act == "status"
    ok_http, _, data, err = _http_json(f"{base}/api/away-mode?refresh=1", method="GET", timeout=10.0)
    if ok_http and isinstance(data, dict) and isinstance(data.get("away_mode"), dict):
        rc_info: Dict[str, Any] = {}
        ok_rc, _, rc_data, _ = _http_json(f"{base}/api/remote-control?refresh=0", method="GET", timeout=4.0)
        if ok_rc and isinstance(rc_data, dict) and isinstance(rc_data.get("remote_control"), dict):
            rc_info = dict(rc_data["remote_control"])
        return {
            "ok": True,
            "action": "status",
            "source": "dashboard",
            "fallback": False,
            "message": "",
            "away_mode": dict(data["away_mode"]),
            "remote_control": rc_info,
            "feishu_bridge": {},
            "error": "",
        }
    return _away_mode_fallback("status", err, away_state_path=away_state_path)
