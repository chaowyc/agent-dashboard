"""Multi-instance agy-cli session discovery, metadata persistence, Hook integration & Watchdog state."""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from .env_config import REGISTRY_PATH, SESSIONS_DIR, ensure_directories
from .terminal_ctl import (
    capture_tmux_tail,
    clean_terminal_tail,
    discover_agy_processes,
    get_iterm_session_tail,
    get_iterm_tails_batch,
    list_iterm_sessions,
    list_tmux_panes,
    redact_secrets,
)

_CLI_DIR = os.path.expanduser("~/.gemini/antigravity-cli")
_PB_TITLE_RE = re.compile(r'title:\s*"((?:[^"\\]|\\.)*)"')

_CLILOG_SURFACING_RE = re.compile(r"Surfacing tool confirmation:\s*(.+?)\s*\(step\s+(\d+)\)")
_CLILOG_RESPONDING_RE = re.compile(
    r"Responding to tool confirmation:\s*conversation\s+([0-9a-f-]{36})\s+step\s+(\d+)"
)
_CLILOG_RESOLVED_CONV_RE = re.compile(
    r"Tool confirmation for conversation\s+([0-9a-f-]{36})\s+step\s+(\d+)\s+already"
)
_CLILOG_SESSION_CONV_RE = re.compile(
    r"(?:Created conversation|Resuming conversation|Loaded conversation|Sending user message to conversation|Forwarding user message to conversation|Tool confirmation for conversation)\s+([0-9a-f-]{36})"
)
_CLILOG_CANCEL_RE = re.compile(r"Cancel(?:Cascade|Workspaces).*?([0-9a-f-]{36})")

# Terminal status detection heuristics
_SPINNER_RE = re.compile(r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]")
_RUNNING_CUES_RE = re.compile(
    r"(?:Running command|Running\s+\(|ctrl\+c to interrupt|esc to interrupt|Thinking\.\.\.|Generating\.\.\.|Responding\.\.\.|steps?\s+·\s+Running|Evaluating|Waiting for tool)",
    re.IGNORECASE,
)
_APPROVAL_CUES_RE = re.compile(
    r"(?:"
    r"\bAllow\s+once\b|\bAlways\s+allow\b|\bAllow\s+this\b|\bDo\s+you\s+want\s+to\b|"
    r"\bApprove\b.*(?:\?|\(|\[|:)|"
    r"\bWaiting\s+for\s+(?:confirmation|approval)\b|"
    r"\bPermission\s+required\b|"
    r"\bEsc\s+to\s+cancel\b|"
    r"\[[yYnN]/[yYnN]\]|\([yYnN]/[yYnN]\)|\((?:yes/no)\)|"
    r"❯\s*(?:1\.|Yes|Allow|Approve)"
    r")",
    re.IGNORECASE,
)
_YN_PROMPT_ONLY_RE = re.compile(
    r"(?:\[[yYnN]/[yYnN]\]|\([yYnN]/[yYnN]\)|\byes/no\b)\s*$",
    re.IGNORECASE,
)
_FEEDBACK_BANNER_RE = re.compile(
    r"(?:How's the CLI experience so far\?|Help us improve:|^\s*\[1\]\s*Good\s+\[2\]\s*Fine\s+\[3\]\s*Bad)",
    re.IGNORECASE,
)
_TIP_CHROME_RE = re.compile(r"^\s*(?:[└↳]?\s*)?Tip:\s+", re.IGNORECASE)
_FOOTER_LINE_RE = re.compile(
    r"(?:\|\s*Ctx:|\|\s*Tokens:|Quota\[|^\s*[─═│┌┐└┘├┤┬┴┼╭╮╰╯━┃\s]+\s*$|shift\+tab to cycle|Press Shift\+Tab|esc to dismiss|Tab to expand\s*·\s*Enter/Esc|ctrl\+o\s+to\s+expand|\?\s+for\s+shortcuts|Tip:\s*Use\s*/feedback)",
    re.IGNORECASE,
)


def _clip(text: str, limit: int) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


def _atomic_write_json(path: str, obj: Any, mode: int = 0o600) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_pbtxt_title(conv_id: str) -> str:
    if not conv_id:
        return ""
    pb = os.path.join(_CLI_DIR, "conversations", f"{conv_id}.pbtxt")
    if not os.path.isfile(pb):
        return ""
    try:
        with open(pb, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read(16384)
        m = _PB_TITLE_RE.search(txt)
        if m:
            raw = m.group(1).replace('\\"', '"').replace("\\\\", "\\")
            return redact_secrets(raw).strip()
    except OSError:
        pass
    return ""


def _read_transcript_latest_intent(conv_id: str) -> str:
    if not conv_id:
        return ""
    tp = os.path.join(_CLI_DIR, "brain", conv_id, ".system_generated", "logs", "transcript.jsonl")
    if not os.path.isfile(tp):
        return ""

    def _scan_lines(lines: List[bytes], rev: bool) -> str:
        seq = reversed(lines) if rev else lines
        for raw_ln in seq:
            s = raw_ln.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except Exception:
                continue
            if isinstance(ev, dict) and ev.get("type") == "USER_INPUT":
                content = str(ev.get("content") or "")
                m = re.findall(r"<USER_REQUEST>\s*(.*?)\s*(?:</USER_REQUEST>|$)", content, flags=re.DOTALL)
                txt = m[-1].strip() if m else re.sub(r"<[^>]+>.*?</[^>]+>", " ", content, flags=re.DOTALL).strip()
                txt = redact_secrets(" ".join(ln.strip() for ln in txt.splitlines() if ln.strip()))
                if txt:
                    return _clip(txt, 120)
        return ""

    try:
        sz = os.path.getsize(tp)
        with open(tp, "rb") as f:
            if sz > 524288:
                f.seek(sz - 524288)
                f.readline()
            tail_hit = _scan_lines(f.read().splitlines(), rev=True)
            if tail_hit:
                return tail_hit
            f.seek(0)
            return _scan_lines(f.read(65536).splitlines(), rev=False)
    except OSError:
        pass
    return ""


_CLILOG_CACHE_LOCK = threading.Lock()
_CLILOG_PARSE_CACHE: "OrderedDict[str, Tuple[int, int, str, Dict[int, Tuple[str, str]]]]" = OrderedDict()
_CLILOG_CACHE_MAX = 64


def _scan_cli_log_confirmations(active_cids: set) -> Dict[str, Dict[str, Any]]:
    """Lightweight incremental tail scan of recent cli-*.log files for open tool confirmations."""
    if not active_cids:
        return {}
    log_dir = os.path.join(_CLI_DIR, "log")
    if not os.path.isdir(log_dir):
        return {}

    now = time.time()
    files: List[Tuple[float, int, int, str]] = []
    for p in glob.glob(os.path.join(log_dir, "cli-*.log")):
        try:
            st = os.stat(p)
        except OSError:
            continue
        if (now - st.st_mtime) <= 43200:
            files.append((st.st_mtime, int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), int(st.st_size), p))
    files.sort(reverse=True)

    pending: Dict[str, Dict[str, Any]] = {}
    for _, mtime_ns, sz, path in files[:25]:
        with _CLILOG_CACHE_LOCK:
            cached = _CLILOG_PARSE_CACHE.get(path)
            if cached is not None and cached[0] == mtime_ns and cached[1] == sz:
                _CLILOG_PARSE_CACHE.move_to_end(path)
                cur_cid = cached[2]
                open_prompts = dict(cached[3])
                cached_hit = True
            else:
                cached_hit = False

        if not cached_hit:
            try:
                with open(path, "rb") as f:
                    if sz > 262144:
                        f.seek(sz - 262144)
                        f.readline()
                    text = f.read().decode("utf-8", errors="replace")
            except OSError:
                continue

            cur_cid = ""
            open_prompts = {}
            for ln in text.splitlines():
                if "Stopping conversation stream" in ln:
                    open_prompts.clear()
                    continue
                m_surf = _CLILOG_SURFACING_RE.search(ln)
                if m_surf:
                    tname = redact_secrets(m_surf.group(1).strip())[:60]
                    sidx = int(m_surf.group(2))
                    open_prompts[sidx] = (cur_cid, tname)
                    continue
                m_resp = _CLILOG_RESPONDING_RE.search(ln)
                if m_resp:
                    cur_cid = m_resp.group(1)
                    open_prompts.pop(int(m_resp.group(2)), None)
                    continue
                if "Tool confirmation for conversation" in ln:
                    m_res = _CLILOG_RESOLVED_CONV_RE.search(ln)
                    if m_res:
                        open_prompts.pop(int(m_res.group(2)), None)
                m_conv = _CLILOG_SESSION_CONV_RE.search(ln)
                if m_conv:
                    cur_cid = m_conv.group(1)
                if "Cancel" in ln:
                    m_can = _CLILOG_CANCEL_RE.search(ln)
                    if m_can:
                        ccid = m_can.group(1)
                        for k in [k for k, (pcid, _) in open_prompts.items() if not pcid or pcid == ccid]:
                            open_prompts.pop(k, None)

            with _CLILOG_CACHE_LOCK:
                _CLILOG_PARSE_CACHE[path] = (mtime_ns, sz, cur_cid, dict(open_prompts))
                _CLILOG_PARSE_CACHE.move_to_end(path)
                while len(_CLILOG_PARSE_CACHE) > _CLILOG_CACHE_MAX:
                    _CLILOG_PARSE_CACHE.popitem(last=False)

        if cur_cid in active_cids and open_prompts:
            last_step = max(open_prompts.keys())
            pcid, tname = open_prompts[last_step]
            target_cid = pcid or cur_cid
            if target_cid in active_cids and target_cid not in pending:
                pending[target_cid] = {
                    "tool_name": tname or "Tool",
                    "step_idx": last_step,
                    "log_file": os.path.basename(path),
                }
    return pending


def _classify_screen_state(tail_text: str, log_pending: Optional[Dict[str, Any]]) -> Tuple[str, str, str]:
    """Return (status, summary_snippet, approval_hint) from cleaned screen tail + log pending info."""
    raw_lines = [ln.strip() for ln in (tail_text or "").splitlines() if ln.strip()]
    content_lines: List[str] = []
    for raw_ln in raw_lines:
        if _FOOTER_LINE_RE.search(raw_ln):
            continue
        stripped_box = re.sub(r"^[│┃\s]+|[│┃\s]+$", "", raw_ln).strip()
        if not stripped_box or _FOOTER_LINE_RE.search(stripped_box):
            continue
        content_lines.append(stripped_box)
    bottom_block = "\n".join(content_lines[-22:])
    recent_block = "\n".join(content_lines[-14:])

    # Extract concise summary snippet ignoring idle `>`, Tips, and unsolicited feedback survey banners
    snippet_candidates = [
        ln
        for ln in content_lines[-20:]
        if ln not in (">", "> ")
        and not re.match(r"^[─═│┌┐└┘├┤┬┴┼\s]+$", ln)
        and not _FEEDBACK_BANNER_RE.search(ln)
        and not _TIP_CHROME_RE.search(ln)
    ]
    has_spinner = bool(_SPINNER_RE.search(bottom_block) or _RUNNING_CUES_RE.search(bottom_block))
    is_idle_prompt = bool(content_lines and content_lines[-1].lstrip().startswith(">") and len(content_lines[-1].strip()) <= 3)

    if has_spinner:
        active_lines = [
            ln
            for ln in snippet_candidates
            if _SPINNER_RE.search(ln) or _RUNNING_CUES_RE.search(ln) or ln.startswith("● ")
        ]
        chosen = active_lines[-2:] if active_lines else snippet_candidates[-2:]
        summary_snippet = _clip(" | ".join(chosen), 120) if chosen else "正在执行中…"
    else:
        summary_snippet = _clip(" | ".join(snippet_candidates[-2:]), 120) if snippet_candidates else "等待指令输入 (> )"

    if log_pending:
        tool_hint = str(log_pending.get("tool_name") or "Tool Confirmation")
        return "waiting_approval", f"⏳ 等待确认: {tool_hint}", tool_hint

    # Screen heuristic for tool confirmation or interactive shell prompt
    if not is_idle_prompt:
        if _YN_PROMPT_ONLY_RE.search("\n".join(content_lines[-3:])):
            return "waiting_approval", _clip(content_lines[-1], 100), "终端确认 [y/n]"
        if _APPROVAL_CUES_RE.search(recent_block) and not has_spinner:
            hint_line = next(
                (ln for ln in reversed(content_lines[-14:]) if _APPROVAL_CUES_RE.search(ln)),
                "等待权限审批",
            )
            return "waiting_approval", _clip(hint_line, 100), _clip(hint_line, 60)

    if has_spinner:
        return "running", summary_snippet, ""

    return "idle", summary_snippet, ""


def _probe_transcript_activity(
    conv_id: str,
    *,
    hook_updated_at: int = 0,
    now: Optional[float] = None,
    cli_dir: str = _CLI_DIR,
) -> Tuple[bool, bool, str]:
    """Infer live turn activity from transcript.jsonl tail (0 tokens, <1ms).

    Returns (is_running, is_error, active_step_hint).
    """
    if not conv_id:
        return False, False, ""
    tp = os.path.join(cli_dir, "brain", conv_id, ".system_generated", "logs", "transcript.jsonl")
    if not os.path.isfile(tp):
        return False, False, ""
    cur_now = float(now if now is not None else time.time())
    try:
        st_res = os.stat(tp)
        sz = int(st_res.st_size)
        tp_mtime = float(st_res.st_mtime)
    except OSError:
        return False, False, ""

    age = max(0.0, cur_now - tp_mtime)
    if age > 600.0:
        return False, False, ""

    try:
        with open(tp, "rb") as f:
            if sz > 65536:
                f.seek(sz - 65536)
                f.readline()
            lines = f.read().splitlines()
    except OSError:
        return False, False, ""

    if not lines:
        return False, False, ""

    saw_turn = False
    has_final_reply = False
    has_running = False
    last_terminated = False
    last_is_system = False
    last_is_error = False
    step_hint = ""

    for raw_ln in lines:
        s = raw_ln.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "")
        st = str(ev.get("status") or "").upper()
        if etype == "USER_INPUT":
            saw_turn = True
            has_final_reply = False
            has_running = False
            last_terminated = False
            last_is_system = False
            last_is_error = False
            step_hint = ""
        elif etype == "PLANNER_RESPONSE":
            saw_turn = True
            last_is_system = False
            tcs = ev.get("tool_calls") or []
            has_tools = bool(isinstance(tcs, list) and any(isinstance(t, dict) and t.get("name") for t in tcs))
            if has_tools:
                last_t = next((t for t in reversed(tcs) if isinstance(t, dict) and t.get("name")), {})
                tname = str(last_t.get("name") or "")
                if tname:
                    step_hint = f"执行 `{tname}`"
            if st in ("CANCELED", "CANCELLED"):
                last_terminated = True
                has_running = False
            elif st == "ERROR":
                last_is_error = True
                last_terminated = True
                has_running = False
            elif st == "RUNNING":
                has_running = True
                has_final_reply = False
                last_terminated = False
                last_is_error = False
            else:
                # Subsequent PLANNER_RESPONSE recovers past transient retry ERROR_MESSAGE events in this turn
                last_terminated = False
                last_is_error = False
                if has_tools:
                    has_final_reply = False
                elif str(ev.get("content") or "").strip():
                    has_final_reply = True
                    has_running = False
        elif etype == "GENERIC":
            last_is_system = False
        elif etype == "SYSTEM_MESSAGE":
            last_is_system = True
        elif etype == "ERROR_MESSAGE":
            last_is_error = True
            last_terminated = True
            has_running = False

    if not saw_turn:
        return False, False, ""
    if last_is_error and hook_updated_at > 0 and tp_mtime <= float(hook_updated_at) + 1.0 and age <= 180.0:
        return False, True, ""
    if has_running and age <= 600.0 and (hook_updated_at <= 0 or tp_mtime >= float(hook_updated_at) - 1.0):
        return True, False, step_hint or "Agent 正在执行步骤"
    if (not has_final_reply) and (not last_terminated) and (not last_is_system):
        if hook_updated_at > 0 and tp_mtime <= float(hook_updated_at) - 1.0:
            return False, False, ""
        if age <= 180.0:
            return True, False, step_hint or "Agent 正在思考或执行工具"
    return False, False, ""


def _hash_tail_bottom(tail_text: str) -> str:
    lines = [ln.rstrip() for ln in (tail_text or "").splitlines() if ln.strip()]
    body = "\n".join(lines[-18:])
    return hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()[:16]


class SessionManager:
    """Thread-safe registry reconciling process tree, iTerm2/tmux screens, and Hook Stop events."""

    def __init__(self, stable_sec: int = 15) -> None:
        self._lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._stable_sec = max(8, int(stable_sec))
        self._next_id = 1
        self._key_to_id: Dict[str, int] = {}
        self._cid_to_key: Dict[str, str] = {}
        self._sessions: Dict[int, Dict[str, Any]] = {}
        # Watchdog state keyed by short_id
        self._tail_cache: Dict[int, str] = {}
        self._watchdog_state: Dict[int, Dict[str, Any]] = {}
        self._dispatched_at: Dict[int, float] = {}
        self._cli_dir: str = _CLI_DIR
        ensure_directories()
        self._load_registry()

    def mark_dispatched(self, short_id: int) -> None:
        """Immediately mark a session as freshly dispatched so status doesn't briefly flash idle."""
        with self._lock:
            sid = int(short_id)
            now = time.time()
            self._dispatched_at[sid] = now
            rec = self._sessions.get(sid)
            if isinstance(rec, dict) and rec.get("active") and rec.get("status") == "idle":
                updated = dict(rec)
                updated["status"] = "running"
                updated["screen_snippet"] = "⚡ 已下发指令，正在启动处理…"
                updated["updated_at"] = int(now)
                self._sessions[sid] = updated

    def get_dispatched_at(self, short_id: int) -> float:
        with self._lock:
            return float(self._dispatched_at.get(int(short_id)) or 0.0)

    def _load_registry(self) -> None:
        if os.path.isfile(REGISTRY_PATH):
            try:
                with open(REGISTRY_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._next_id = max(1, int(data.get("next_id") or 1))
                    raw_map = data.get("key_to_id") or {}
                    if isinstance(raw_map, dict):
                        for k, v in raw_map.items():
                            try:
                                sid = int(v)
                                self._key_to_id[str(k)] = sid
                                self._next_id = max(self._next_id, sid + 1)
                            except (TypeError, ValueError):
                                continue
                    raw_cid_map = data.get("cid_to_key") or {}
                    if isinstance(raw_cid_map, dict):
                        self._cid_to_key = {str(k): str(v) for k, v in raw_cid_map.items()}
            except Exception:
                pass

        for p in glob.glob(os.path.join(SESSIONS_DIR, "session_*.json")):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    rec = json.load(f)
                if isinstance(rec, dict) and rec.get("short_id") is not None:
                    sid = int(rec["short_id"])
                    self._sessions[sid] = rec
                    if rec.get("session_key"):
                        self._key_to_id.setdefault(str(rec["session_key"]), sid)
                        self._next_id = max(self._next_id, sid + 1)
            except Exception:
                continue

    def _save_registry_locked(self) -> None:
        _atomic_write_json(
            REGISTRY_PATH,
            {
                "next_id": self._next_id,
                "key_to_id": self._key_to_id,
                "cid_to_key": dict(list(self._cid_to_key.items())[-200:]),
                "updated_at": int(time.time()),
            },
        )

    def _save_session_locked(self, rec: Dict[str, Any]) -> None:
        sid = int(rec["short_id"])
        _atomic_write_json(os.path.join(SESSIONS_DIR, f"session_{sid}.json"), rec)

    def _assign_id_locked(self, session_key: str) -> int:
        if session_key in self._key_to_id:
            return self._key_to_id[session_key]
        sid = self._next_id
        self._next_id += 1
        self._key_to_id[session_key] = sid
        return sid

    def scan_and_refresh(self, fetch_tails: bool = True) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Scan OS processes + iTerm2 + tmux + cli logs, returning (active_sessions, new_approval_alerts)."""
        with self._scan_lock:
            return self._scan_and_refresh_serialized(fetch_tails=fetch_tails)

    def _scan_and_refresh_serialized(self, fetch_tails: bool = True) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        now = int(time.time())
        procs = discover_agy_processes()
        tmux_panes = list_tmux_panes()
        iterm_sessions, active_iterm_uid = list_iterm_sessions()

        tmux_by_tty = {p["tty"]: p for p in tmux_panes if p.get("tty")}
        iterm_by_tty = {s["tty"]: s for s in iterm_sessions if s.get("tty")}
        iterm_by_uid = {s["unique_id"]: s for s in iterm_sessions if s.get("unique_id")}

        # Index known iTerm mappings by tty so a transient osascript hiccup never spawns duplicate tty:# IDs
        with self._lock:
            known_iterm_by_tty: Dict[str, Dict[str, Any]] = {}
            for rec in self._sessions.values():
                r_tty = str(rec.get("tty") or "")
                r_uid = str(rec.get("iterm_session_id") or "")
                if r_tty and r_uid:
                    prev_k = known_iterm_by_tty.get(r_tty)
                    rec_ts = int(rec.get("updated_at") or 0)
                    if prev_k is None or rec_ts >= int(prev_k.get("updated_at") or 0):
                        known_iterm_by_tty[r_tty] = {
                            "unique_id": r_uid,
                            "name": str(rec.get("iterm_name") or ""),
                            "pid": int(rec.get("pid") or 0),
                            "updated_at": rec_ts,
                        }

        discovered: List[Dict[str, Any]] = []
        active_cids: set = set()
        iterm_uids_to_fetch: List[str] = []

        for proc in procs:
            tty = proc["tty"]
            tm = tmux_by_tty.get(tty)
            it = iterm_by_tty.get(tty)
            if not it:
                known = known_iterm_by_tty.get(tty)
                if known and (
                    not iterm_sessions
                    or known["unique_id"] in iterm_by_uid
                    or (known.get("pid") and known.get("pid") == proc["pid"])
                ):
                    # Preserve previously resolved iTerm UID on transient AppleScript blip / missing tty attr
                    it = known

            tmux_pane = tm["pane_id"] if tm else ""
            iterm_uid = it["unique_id"] if it else ""

            if tmux_pane:
                session_key = f"tmux:{tmux_pane}"
            elif iterm_uid:
                session_key = f"iterm:{iterm_uid}"
            else:
                session_key = f"tty:{tty}"

            cwd = proc.get("cwd") or (tm.get("current_path") if tm else "") or ""
            project = os.path.basename(cwd.rstrip("/")) or cwd or "(unknown)"
            cid = proc.get("conversation_id") or ""
            if cid:
                active_cids.add(cid)

            if fetch_tails and not tmux_pane and iterm_uid:
                iterm_uids_to_fetch.append(iterm_uid)

            discovered.append(
                {
                    "session_key": session_key,
                    "pid": proc["pid"],
                    "tty": tty,
                    "etime": proc["etime"],
                    "command": proc["command"],
                    "cwd": cwd,
                    "project": project,
                    "conversation_id": cid,
                    "iterm_session_id": iterm_uid,
                    "iterm_name": it["name"] if it else "",
                    "tmux_pane": tmux_pane,
                    "tmux_target": tm["target"] if tm else "",
                    "is_focused_iterm": bool(iterm_uid and iterm_uid == active_iterm_uid),
                }
            )

        # Fetch screen tails (one batched osascript call for all iTerm2 sessions + tmux capture)
        iterm_tails: Dict[str, str] = {}
        if fetch_tails and iterm_uids_to_fetch:
            iterm_tails = get_iterm_tails_batch(iterm_uids_to_fetch, max_lines=45)

        log_confirmations = _scan_cli_log_confirmations(active_cids)
        alerts: List[Dict[str, Any]] = []

        with self._lock:
            seen_ids: set = set()
            registry_dirty = False

            for item in discovered:
                skey = item["session_key"]
                is_new = skey not in self._key_to_id
                sid = self._assign_id_locked(skey)
                if is_new:
                    registry_dirty = True
                seen_ids.add(sid)

                prev = dict(self._sessions.get(sid) or {})
                cid = item["conversation_id"] or prev.get("conversation_id") or ""
                if cid and self._cid_to_key.get(cid) != skey:
                    self._cid_to_key[cid] = skey
                    registry_dirty = True

                # Title resolution: custom .pbtxt title -> previous title -> transcript first/last user input -> project
                title = prev.get("title") or ""
                if cid:
                    pb_t = _read_pbtxt_title(cid)
                    if pb_t:
                        title = pb_t
                    elif not title:
                        title = _read_transcript_latest_intent(cid) or ""

                # Fetch screen tail
                tail = ""
                if fetch_tails:
                    if item["tmux_pane"]:
                        tail = capture_tmux_tail(item["tmux_pane"], max_lines=45)
                    elif item["iterm_session_id"]:
                        tail = iterm_tails.get(item["iterm_session_id"], "")
                        if not tail and item["iterm_session_id"] not in iterm_tails:
                            ok_t, t_res = get_iterm_session_tail(item["iterm_session_id"], max_lines=45)
                            if ok_t:
                                tail = t_res
                    if tail:
                        self._tail_cache[sid] = tail
                else:
                    tail = self._tail_cache.get(sid, "")

                if fetch_tails:
                    log_pend = log_confirmations.get(cid) if cid else None
                    status, screen_snip, approval_hint = _classify_screen_state(tail, log_pend)
                else:
                    status = str(prev.get("status") or "idle")
                    screen_snip = str(prev.get("screen_snippet") or "等待指令输入 (> )")
                    approval_hint = str(prev.get("approval_hint") or "")
                    if cid and cid in log_confirmations:
                        log_pend = log_confirmations[cid]
                        status = "waiting_approval"
                        approval_hint = str(log_pend.get("tool_name") or "Tool Confirmation")
                        screen_snip = f"⏳ 等待确认: {approval_hint}"

                hook_ts = int(prev.get("hook_updated_at") or 0)
                if status == "idle":
                    tx_running, tx_error, tx_hint = _probe_transcript_activity(
                        cid,
                        hook_updated_at=hook_ts,
                        cli_dir=self._cli_dir,
                    )
                    if tx_running:
                        status = "running"
                        if tx_hint and (not screen_snip or screen_snip == "等待指令输入 (> )"):
                            screen_snip = f"⚙️ {tx_hint}"
                    elif tx_error:
                        status = "error"
                    else:
                        disp_at = float(self._dispatched_at.get(sid) or 0.0)
                        if disp_at > 0 and (time.time() - disp_at) <= 15.0 and disp_at > float(hook_ts):
                            status = "running"
                            if not screen_snip or screen_snip == "等待指令输入 (> )":
                                screen_snip = "⚡ 已下发指令，等待首条输出…"

                # If Stop hook recently marked this session idle/done cleanly and no new running activity is seen
                hook_summary = str(prev.get("last_summary") or "").strip()
                last_reason = str(prev.get("last_reason") or "").strip()

                # Watchdog change-tracking & deduplicated approval alert
                wstate = self._watchdog_state.setdefault(
                    sid,
                    {"tail_hash": "", "changed_at": now, "alerted_hash": ""},
                )
                cur_hash = _hash_tail_bottom(tail) if tail else str(prev.get("tail_hash") or "")
                if cur_hash and cur_hash != wstate["tail_hash"]:
                    wstate["tail_hash"] = cur_hash
                    wstate["changed_at"] = now
                    if status != "waiting_approval":
                        wstate["alerted_hash"] = ""

                stable_duration = now - int(wstate.get("changed_at") or now)
                if status == "waiting_approval" and cur_hash:
                    if stable_duration >= self._stable_sec and wstate.get("alerted_hash") != cur_hash:
                        wstate["alerted_hash"] = cur_hash
                        alerts.append(
                            {
                                "short_id": sid,
                                "session_key": skey,
                                "conversation_id": cid,
                                "project": item["project"],
                                "cwd": item["cwd"],
                                "title": title,
                                "tool_hint": approval_hint or "等待权限审批",
                                "tail": clean_terminal_tail(tail, max_lines=28),
                                "stable_sec": stable_duration,
                            }
                        )
                elif status != "waiting_approval":
                    wstate["alerted_hash"] = ""

                rec: Dict[str, Any] = {
                    "short_id": sid,
                    "session_key": skey,
                    "active": True,
                    "pid": item["pid"],
                    "tty": item["tty"],
                    "etime": item["etime"],
                    "cwd": item["cwd"],
                    "project": item["project"],
                    "title": title,
                    "conversation_id": cid,
                    "iterm_session_id": item["iterm_session_id"],
                    "iterm_name": item["iterm_name"],
                    "tmux_pane": item["tmux_pane"],
                    "tmux_target": item["tmux_target"],
                    "status": status,
                    "approval_hint": approval_hint,
                    "screen_snippet": screen_snip,
                    "last_summary": hook_summary,
                    "last_reason": last_reason,
                    "hook_updated_at": prev.get("hook_updated_at", 0),
                    "tail_hash": cur_hash,
                    "updated_at": now,
                }
                self._sessions[sid] = rec
                self._save_session_locked(rec)

            # Mark disappeared sessions inactive on disk and prune ephemeral caches
            for sid, old_rec in list(self._sessions.items()):
                if sid not in seen_ids:
                    self._tail_cache.pop(sid, None)
                    self._watchdog_state.pop(sid, None)
                    disp_ts = float(self._dispatched_at.get(sid) or 0.0)
                    if disp_ts <= 0.0 or (time.time() - disp_ts) > 600.0:
                        self._dispatched_at.pop(sid, None)
                    if old_rec.get("active"):
                        old_rec = dict(old_rec)
                        old_rec["active"] = False
                        old_rec["status"] = "exited"
                        old_rec["updated_at"] = now
                        self._sessions[sid] = old_rec
                        self._save_session_locked(old_rec)

            if registry_dirty:
                self._save_registry_locked()

            active_list = sorted(
                (dict(self._sessions[sid]) for sid in seen_ids),
                key=lambda x: x["short_id"],
            )
            return active_list, alerts

    def list_cached_active_sessions(self) -> List[Dict[str, Any]]:
        with self._lock:
            return sorted(
                (dict(r) for r in self._sessions.values() if r.get("active")),
                key=lambda x: x["short_id"],
            )

    def get_active_sessions(self) -> List[Dict[str, Any]]:
        sessions, _ = self.scan_and_refresh(fetch_tails=True)
        return sessions

    def get_session_by_id(
        self,
        short_id: int,
        refresh: bool = True,
        refresh_live: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if refresh_live:
            refreshed = self.refresh_session_live(short_id)
            if refreshed is not None:
                return refreshed
        if refresh:
            self.scan_and_refresh(fetch_tails=False)
        with self._lock:
            rec = self._sessions.get(int(short_id))
            if rec and rec.get("active"):
                return dict(rec)
            return None

    def refresh_session_live(self, short_id: int) -> Optional[Dict[str, Any]]:
        """Fast single-session live status refresh (1 terminal tail + transcript probe, ~40ms)."""
        sid = int(short_id)
        with self._lock:
            rec = dict(self._sessions.get(sid) or {})
        if not rec or not rec.get("active"):
            return None
        cid = str(rec.get("conversation_id") or "").strip()
        hook_ts = int(rec.get("hook_updated_at") or 0)
        ok_t, raw_tail = self.fetch_live_tail(rec, max_lines=35)
        log_pend = _scan_cli_log_confirmations({cid}).get(cid) if cid else None
        if ok_t and raw_tail:
            status, screen_snip, approval_hint = _classify_screen_state(raw_tail, log_pend)
            cur_hash = _hash_tail_bottom(raw_tail)
            rec["tail_hash"] = cur_hash
        elif log_pend:
            status = "waiting_approval"
            approval_hint = str(log_pend.get("tool_name") or "Tool Confirmation")
            screen_snip = f"⏳ 等待确认: {approval_hint}"
        else:
            status = str(rec.get("status") or "idle")
            screen_snip = str(rec.get("screen_snippet") or "")
            approval_hint = str(rec.get("approval_hint") or "")

        if status == "idle":
            tx_running, tx_error, tx_hint = _probe_transcript_activity(
                cid,
                hook_updated_at=hook_ts,
                cli_dir=self._cli_dir,
            )
            if tx_running:
                status = "running"
                if tx_hint:
                    screen_snip = f"⚙️ {tx_hint}"
            elif tx_error:
                status = "error"
            else:
                disp_at = float(self._dispatched_at.get(sid) or 0.0)
                if disp_at > 0 and (time.time() - disp_at) <= 15.0 and disp_at > float(hook_ts):
                    status = "running"

        rec["status"] = status
        rec["approval_hint"] = approval_hint
        if screen_snip:
            rec["screen_snippet"] = screen_snip
        rec["updated_at"] = int(time.time())
        with self._lock:
            if ok_t and raw_tail:
                self._tail_cache[sid] = raw_tail
            if sid in self._sessions and self._sessions[sid].get("active"):
                self._sessions[sid] = rec
            return dict(rec)

    def match_session_for_notice(
        self,
        conv_id: str = "",
        root_id: str = "",
        cwd: str = "",
        refresh_if_miss: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Match a dashboard pending-approval notice (conv_id/root_id/cwd) to an active TTY session."""
        cid = str(conv_id or "").strip()
        rid = str(root_id or "").strip()
        cwd_abs = os.path.abspath(cwd.strip()) if cwd and str(cwd).strip() else ""

        def _find_locked() -> Optional[Dict[str, Any]]:
            active_recs = [r for r in self._sessions.values() if r.get("active")]
            if not active_recs:
                return None
            if cid:
                hit = next((r for r in active_recs if r.get("conversation_id") == cid), None)
                if hit is not None:
                    return dict(hit)
                if cid in self._cid_to_key:
                    sid = self._key_to_id.get(self._cid_to_key[cid])
                    if sid and sid in self._sessions and self._sessions[sid].get("active"):
                        return dict(self._sessions[sid])
            if rid and rid != cid:
                hit = next((r for r in active_recs if r.get("conversation_id") == rid), None)
                if hit is not None:
                    return dict(hit)
                if rid in self._cid_to_key:
                    sid = self._key_to_id.get(self._cid_to_key[rid])
                    if sid and sid in self._sessions and self._sessions[sid].get("active"):
                        return dict(self._sessions[sid])
            if cwd_abs:
                cwd_hits = [
                    r
                    for r in active_recs
                    if r.get("cwd") and os.path.abspath(str(r.get("cwd") or "")) == cwd_abs
                ]
                if len(cwd_hits) == 1:
                    return dict(cwd_hits[0])
            return None

        with self._lock:
            hit = _find_locked()
        if hit is not None or not refresh_if_miss:
            return hit

        try:
            self.scan_and_refresh(fetch_tails=False)
        except Exception:
            return None
        with self._lock:
            return _find_locked()

    def register_or_lookup_launched(self, launched_info: Dict[str, Any]) -> Dict[str, Any]:
        """Ensure a newly launched `/new` iTerm2 session gets an immediate short_id."""
        # First run a full scan so live pid/cwd/tty settle if ready
        self.scan_and_refresh(fetch_tails=False)
        skey = str(launched_info.get("session_key") or "")
        with self._lock:
            if skey in self._key_to_id and self._sessions.get(self._key_to_id[skey]):
                sid = self._key_to_id[skey]
                return dict(self._sessions[sid])
            sid = self._assign_id_locked(skey)
            cwd = str(launched_info.get("cwd") or "")
            rec = {
                "short_id": sid,
                "session_key": skey,
                "active": True,
                "pid": 0,
                "tty": str(launched_info.get("tty") or ""),
                "etime": "00:01",
                "cwd": cwd,
                "project": os.path.basename(cwd.rstrip("/")) or cwd,
                "title": "",
                "conversation_id": "",
                "iterm_session_id": str(launched_info.get("iterm_session_id") or ""),
                "iterm_name": "agy",
                "tmux_pane": "",
                "tmux_target": "",
                "status": "running",
                "approval_hint": "",
                "screen_snippet": "刚刚通过 /new 启动",
                "last_summary": "",
                "last_reason": "",
                "hook_updated_at": 0,
                "tail_hash": "",
                "updated_at": int(time.time()),
            }
            self._sessions[sid] = rec
            self._save_session_locked(rec)
            self._save_registry_locked()
            return dict(rec)

    def fetch_live_tail(self, session: Dict[str, Any], max_lines: int = 40) -> Tuple[bool, str]:
        tmux_pane = str(session.get("tmux_pane") or "").strip()
        if tmux_pane:
            txt = capture_tmux_tail(tmux_pane, max_lines=max_lines)
            return (bool(txt), txt or "(tmux 窗格无输出)")
        iterm_uid = str(session.get("iterm_session_id") or "").strip()
        if iterm_uid:
            ok, txt = get_iterm_session_tail(iterm_uid, max_lines=max_lines, max_chars=7500)
            return ok, txt or "(iTerm2 会话无可见输出)"
        return False, "会话没有可抓取的终端句柄"

    def ingest_stop_hook_event(self, event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Reconcile a Stop hook event with live sessions, update metadata, and return completion info."""
        # Refresh process table cleanly so newly opened processes or locks match immediately
        self.scan_and_refresh(fetch_tails=False)

        cid = str(event.get("conversation_id") or "").strip()
        raw_iterm = str(event.get("iterm_session_id") or "").strip()
        iterm_uid = raw_iterm.split(":", 1)[1] if ":" in raw_iterm else (raw_iterm.split(".", 1)[1] if "." in raw_iterm else raw_iterm)
        tmux_pane = str(event.get("tmux_pane") or "").strip()
        tty = str(event.get("tty") or "").strip()
        cwd = str(event.get("cwd") or "").strip()
        reason = str(event.get("termination_reason") or "model_stop").strip()
        now = int(time.time())

        intent = redact_secrets(str(event.get("intent") or "").strip())
        actions_summary = redact_secrets(str(event.get("actions_summary") or "").strip())
        outcome = redact_secrets(str(event.get("outcome") or "").strip())
        project = str(event.get("project") or os.path.basename(cwd.rstrip("/")) or cwd or "(project)")

        with self._lock:
            matched: Optional[Dict[str, Any]] = None
            active_recs = [r for r in self._sessions.values() if r.get("active")]

            # Priority 1: Exact conversation_id match (via presence/*.lock lsof)
            if cid:
                matched = next((r for r in active_recs if r.get("conversation_id") == cid), None)
                if matched is None and cid in self._cid_to_key:
                    skey = self._cid_to_key[cid]
                    sid = self._key_to_id.get(skey)
                    if sid and sid in self._sessions:
                        matched = self._sessions[sid]

            # Priority 2: TMUX_PANE / ITERM_SESSION_ID unique ID
            if matched is None and tmux_pane:
                matched = next((r for r in active_recs if r.get("tmux_pane") == tmux_pane), None)
            if matched is None and iterm_uid:
                matched = next((r for r in active_recs if r.get("iterm_session_id") == iterm_uid), None)

            # Priority 3: tty
            if matched is None and tty:
                matched = next((r for r in active_recs if r.get("tty") == tty), None)

            # Priority 4: unique cwd match among active sessions
            if matched is None and cwd:
                cwd_hits = [r for r in active_recs if os.path.abspath(r.get("cwd") or "") == os.path.abspath(cwd)]
                if len(cwd_hits) == 1:
                    matched = cwd_hits[0]

            if matched is None:
                # Create fallback record keyed by iterm/tmux/tty/cid
                if tmux_pane:
                    skey = f"tmux:{tmux_pane}"
                elif iterm_uid:
                    skey = f"iterm:{iterm_uid}"
                elif tty:
                    skey = f"tty:{tty}"
                else:
                    skey = f"cid:{cid or now}"
                sid = self._assign_id_locked(skey)
                matched = {
                    "short_id": sid,
                    "session_key": skey,
                    "active": True,
                    "pid": int(event.get("ppid") or 0),
                    "tty": tty,
                    "etime": "",
                    "cwd": cwd,
                    "project": project,
                    "title": "",
                    "conversation_id": cid,
                    "iterm_session_id": iterm_uid,
                    "iterm_name": "",
                    "tmux_pane": tmux_pane,
                    "tmux_target": "",
                    "status": "idle",
                    "approval_hint": "",
                    "screen_snippet": "",
                    "last_summary": "",
                    "last_reason": "",
                    "hook_updated_at": 0,
                    "tail_hash": "",
                    "updated_at": now,
                }
            else:
                matched = dict(matched)
                sid = int(matched["short_id"])
                self._dispatched_at.pop(sid, None)

            if cid:
                matched["conversation_id"] = cid
                self._cid_to_key[cid] = matched["session_key"]

            summary_parts = [p for p in (intent, actions_summary, outcome) if p]
            combined_summary = _clip(" · ".join(summary_parts), 240)
            is_err = reason.upper() not in ("NO_TOOL_CALL", "MODEL_STOP", "END_TURN", "STOP", "")

            matched["status"] = "error" if is_err else "idle"
            matched["last_reason"] = reason
            if combined_summary:
                matched["last_summary"] = combined_summary
            matched["hook_updated_at"] = now
            matched["updated_at"] = now
            if not matched.get("title") and intent:
                matched["title"] = _clip(intent, 64)

            self._sessions[sid] = matched
            self._save_session_locked(matched)
            self._save_registry_locked()

            return {
                "session": dict(matched),
                "conversation_id": cid,
                "end_step_index": int(event.get("end_step_index") or 0),
                "reason": reason,
                "is_error": is_err,
                "intent": intent,
                "actions_summary": actions_summary,
                "outcome": outcome,
            }
