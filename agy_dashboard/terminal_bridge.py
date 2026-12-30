"""macOS terminal process discovery, iTerm2/tmux control & Git inspection for AGY Mobile Gateway."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from .external_collectors import redact_secret_text
from .utils.procutil import run_cmd_pg

_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

_BOX_RULE_LINE_RE = re.compile(r"^[\s─═│┌┐└┘├┤┬┴┼╭╮╰╯━┃]+$")
_BOX_BOTH_SIDES_RE = re.compile(r"^\s*[│┃]\s?(.*?)\s*[│┃]\s*$")
_BOX_LEFT_SIDE_RE = re.compile(r"^\s*[│┃]\s?(.*)$")
_CLI_CHROME_LINE_RE = re.compile(
    r"(?:"
    r"\|\s*(?:Ctx|Tokens):|"
    r"\bQuota\[|"
    r"^\s*(?:shift\+tab\s+to\s+cycle|Press\s+Shift\+Tab|esc\s+to\s+dismiss|ctrl\+o\s+to\s+expand|\?\s+for\s+shortcuts)|"
    r"Tab\s+to\s+expand\s*·\s*Enter/Esc|"
    r"^\s*Tip:\s*Use\s+/feedback"
    r")",
    re.IGNORECASE,
)

_PRESENCE_LOCK_RE = re.compile(
    r"/presence/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.lock$",
    re.IGNORECASE,
)
_RESUME_ARG_RE = re.compile(
    r"(?:^|\s)(?:-r|--resume)\s+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\s|$)",
    re.IGNORECASE,
)

_NON_INTERACTIVE_AGY_SUBCMDS = frozenset(
    {
        "remote-control",
        "acp",
        "daemon",
        "serve",
        "help",
        "--help",
        "-h",
        "version",
        "--version",
        "-v",
        "login",
        "logout",
        "auth",
        "mcp",
        "config",
        "update",
        "doctor",
    }
)

_SPINNER_RE = re.compile(r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]")
_RUNNING_CUES_RE = re.compile(
    r"(?:Running command|ctrl\+c to interrupt|Thinking\.\.\.|steps?\s+·\s+Running|Evaluating|Waiting for tool)",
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
_YN_PROMPT_RE = re.compile(
    r"(?:\[[yYnN]/[yYnN]\]|\([yYnN]/[yYnN]\)|\byes/no\b|\(y/N\)|\(Y/n\)|\[Y/n\]|\[y/N\])",
    re.IGNORECASE,
)
_YN_PROMPT_TAIL_RE = re.compile(
    r"(?:\[[yYnN]/[yYnN]\]|\([yYnN]/[yYnN]\)|\byes/no\b)\s*$",
    re.IGNORECASE,
)
_SELECTOR_RE = re.compile(
    r"(?:Esc to cancel|Allow once|Always allow|Do you want to|❯\s*\d*\.?\s*(?:Yes|Allow|Approve)|1\.\s*(?:Yes|Allow))",
    re.IGNORECASE,
)
_FOOTER_LINE_RE = re.compile(
    r"(?:\|\s*Ctx:|\|\s*Tokens:|Quota\[|^\s*[─═]{8,}\s*$|shift\+tab to cycle|Press Shift\+Tab|esc to dismiss|Tab to expand\s*·\s*Enter/Esc|Tip:\s*Use\s*/feedback)"
)

_DEFAULT_FEISHU_REGISTRY = os.path.expanduser("~/.gemini/feishu_bridge/sessions/registry.json")


def _clip(text: str, limit: int) -> str:
    s = (text or "").strip()
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    if limit <= 1:
        return s[:limit]
    return s[: limit - 1].rstrip() + "…"


def _strip_terminal_chrome_line(ln: str) -> str | None:
    if not ln.strip():
        return ""
    if _BOX_RULE_LINE_RE.match(ln):
        return None
    if _CLI_CHROME_LINE_RE.search(ln):
        return None
    out = ln
    m_both = _BOX_BOTH_SIDES_RE.match(out)
    if m_both:
        out = m_both.group(1)
        if not out.strip() or _BOX_RULE_LINE_RE.match(out) or _CLI_CHROME_LINE_RE.search(out):
            return None
    else:
        m_left = _BOX_LEFT_SIDE_RE.match(out)
        if m_left:
            out = m_left.group(1)
    out = re.sub(r"^(\s*)⎿\s*", r"\1↳ ", out)
    return out.rstrip()


def clean_terminal_tail(raw_text: str, *, max_lines: int = 60, strip_chrome: bool = True) -> str:
    """Clean ANSI/control chars, optional TUI borders/footers, excessive blanks, and secrets."""
    if not raw_text:
        return ""
    s = str(raw_text).replace("\r\n", "\n").replace("\r", "\n")
    s = _ANSI_OSC_RE.sub("", s)
    s = _ANSI_CSI_RE.sub("", s)
    s = _ANSI_ESC_RE.sub("", s)
    s = _CTRL_CHAR_RE.sub("", s)
    lines: list[str] = []
    for raw_ln in s.splitlines():
        ln = raw_ln.rstrip()
        if strip_chrome:
            stripped = _strip_terminal_chrome_line(ln)
            if stripped is None:
                continue
            ln = stripped
        lines.append(ln)
    while lines and not lines[-1]:
        lines.pop()
    compact: list[str] = []
    prev_blank = False
    for ln in lines:
        if not ln:
            if not prev_blank:
                compact.append("")
            prev_blank = True
        else:
            compact.append(ln)
            prev_blank = False
    while compact and not compact[0]:
        compact.pop(0)
    tail = compact[-max_lines:] if max_lines > 0 else compact
    return redact_secret_text("\n".join(tail))


def normalize_tty(tty_raw: str) -> str:
    t = (tty_raw or "").strip()
    if not t or t in ("??", "-"):
        return ""
    if t.startswith("/dev/"):
        return t
    if t.startswith("tty"):
        return "/dev/" + t
    return "/dev/tty" + t


def _run_cmd(argv: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    return run_cmd_pg(argv, timeout=timeout, timeout_label="timeout")


def resolve_tmux_bin() -> str:
    for cand in (
        shutil.which("tmux") or "",
        "/opt/homebrew/bin/tmux",
        "/usr/local/bin/tmux",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def _is_interactive_agy_command(cmd_line: str) -> bool:
    s = (cmd_line or "").strip()
    if not s:
        return False
    try:
        parts = shlex.split(s)
    except ValueError:
        parts = s.split()
    if not parts:
        return False
    exe_name = os.path.basename(parts[0])
    if exe_name != "agy":
        return False
    if len(parts) >= 2 and parts[1].lower() in _NON_INTERACTIVE_AGY_SUBCMDS:
        return False
    return True


def discover_agy_processes(
    *,
    run_cmd_fn: Callable[[list[str], float], tuple[int, str, str]] = _run_cmd,
) -> list[dict[str, Any]]:
    """Discover active interactive `agy` CLI processes, tty, cwd, and presence/*.lock CID."""
    rc, out, _ = run_cmd_fn(["/bin/ps", "-eo", "pid=,ppid=,tty=,etime=,stat=,command="], 3.0)
    if rc != 0 or not out:
        return []

    procs: list[dict[str, Any]] = []
    pids: list[int] = []
    for raw_line in out.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        pid_s, ppid_s, tty_s, etime_s, stat_s, cmd_s = parts
        if not _is_interactive_agy_command(cmd_s):
            continue
        tty_path = normalize_tty(tty_s)
        if not tty_path:
            continue
        try:
            pid = int(pid_s)
            ppid = int(ppid_s)
        except ValueError:
            continue
        cid_hint = ""
        m_res = _RESUME_ARG_RE.search(cmd_s)
        if m_res:
            cid_hint = m_res.group(1)
        pids.append(pid)
        procs.append(
            {
                "pid": pid,
                "ppid": ppid,
                "tty": tty_path,
                "etime": etime_s,
                "stat": stat_s,
                "command": cmd_s,
                "cwd": "",
                "conversation_id": cid_hint,
            }
        )

    if not pids:
        return []

    pid_arg = ",".join(str(p) for p in pids)
    lsof_bin = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else (shutil.which("lsof") or "lsof")
    _, out_lsof, _ = run_cmd_fn([lsof_bin, "-nP", "-p", pid_arg, "-F", "pfn"], 4.0)
    if out_lsof:
        by_pid = {p["pid"]: p for p in procs}
        cur_pid: int | None = None
        cur_fd = ""
        has_lock: set[int] = set()
        for ln in out_lsof.splitlines():
            if not ln:
                continue
            tag, val = ln[0], ln[1:]
            if tag == "p":
                try:
                    cur_pid = int(val)
                except ValueError:
                    cur_pid = None
                cur_fd = ""
            elif tag == "f":
                cur_fd = val
            elif tag == "n" and cur_pid is not None and cur_pid in by_pid:
                entry = by_pid[cur_pid]
                if cur_fd == "cwd" and not entry["cwd"]:
                    entry["cwd"] = val
                else:
                    m_lock = _PRESENCE_LOCK_RE.search(val)
                    if m_lock and cur_pid not in has_lock:
                        entry["conversation_id"] = m_lock.group(1)
                        has_lock.add(cur_pid)
    return procs


def list_tmux_panes(
    *,
    run_cmd_fn: Callable[[list[str], float], tuple[int, str, str]] = _run_cmd,
) -> list[dict[str, Any]]:
    tmux_bin = resolve_tmux_bin()
    if not tmux_bin:
        return []
    fmt = "#{pane_id}\t#{pane_tty}\t#{pane_pid}\t#{session_name}:#{window_index}.#{pane_index}\t#{pane_current_command}\t#{pane_current_path}"
    rc, out, _ = run_cmd_fn([tmux_bin, "list-panes", "-a", "-F", fmt], 2.5)
    if rc != 0 or not out:
        return []
    panes: list[dict[str, Any]] = []
    for ln in out.splitlines():
        cols = ln.split("\t")
        if len(cols) < 6:
            continue
        panes.append(
            {
                "pane_id": cols[0].strip(),
                "tty": normalize_tty(cols[1]),
                "pane_pid": cols[2].strip(),
                "target": cols[3].strip(),
                "current_command": cols[4].strip(),
                "current_path": cols[5].strip(),
            }
        )
    return panes


def _iterm_running(
    run_cmd_fn: Callable[[list[str], float], tuple[int, str, str]] = _run_cmd,
) -> bool:
    rc, out, _ = run_cmd_fn(["/usr/bin/pgrep", "-f", "Contents/MacOS/iTerm2"], 2.0)
    return rc == 0 and bool(out.strip())


def list_iterm_sessions(
    *,
    run_cmd_fn: Callable[[list[str], float], tuple[int, str, str]] = _run_cmd,
) -> tuple[list[dict[str, Any]], str]:
    if not _iterm_running(run_cmd_fn):
        return [], ""

    script = """
set fieldSep to ASCII character 30
set recSep to ASCII character 29
tell application "iTerm2"
    set curUid to ""
    try
        set curUid to unique ID of current session of current window
    end try
    set outList to {}
    set wIdx to 0
    repeat with w in windows
        set wIdx to wIdx + 1
        set wId to ""
        try
            set wId to (id of w) as text
        end try
        set tIdx to 0
        repeat with t in tabs of w
            set tIdx to tIdx + 1
            repeat with s in sessions of t
                set sUid to ""
                set sTty to ""
                set sName to ""
                try
                    set sUid to unique ID of s
                end try
                try
                    set sTty to tty of s
                end try
                try
                    set sName to name of s
                end try
                set end of outList to (wIdx as text) & fieldSep & (tIdx as text) & fieldSep & wId & fieldSep & sUid & fieldSep & sTty & fieldSep & sName
            end repeat
        end repeat
    end repeat
    set oldDelims to AppleScript's text item delimiters
    set AppleScript's text item delimiters to recSep
    set joined to outList as text
    set AppleScript's text item delimiters to oldDelims
    return curUid & recSep & joined
end tell
"""
    rc, out, _ = run_cmd_fn(["/usr/bin/osascript", "-e", script], 6.0)
    if rc != 0 or not out:
        return [], ""
    records = out.split("\x1d")
    cur_uid = records[0].strip() if records else ""
    sessions: list[dict[str, Any]] = []
    for rec in records[1:]:
        if not rec:
            continue
        cols = rec.split("\x1e")
        if len(cols) < 6:
            continue
        w_idx, t_idx, w_id, uid, tty_raw, name = cols[:6]
        sessions.append(
            {
                "window_idx": int(w_idx) if w_idx.isdigit() else 0,
                "tab_idx": int(t_idx) if t_idx.isdigit() else 0,
                "window_id": w_id.strip(),
                "unique_id": uid.strip(),
                "tty": normalize_tty(tty_raw),
                "name": name.strip(),
            }
        )
    return sessions, cur_uid


def get_iterm_tails_batch(
    target_uids: list[str],
    *,
    max_lines: int = 60,
    run_cmd_fn: Callable[[list[str], float], tuple[int, str, str]] = _run_cmd,
) -> dict[str, str]:
    clean_uids = [u.strip() for u in target_uids if u and u.strip()]
    if not clean_uids or not _iterm_running(run_cmd_fn):
        return {}

    clamped_lines = max(10, min(int(max_lines), 500))
    eff_chars = max(2500, min(50000, clamped_lines * 180))
    script = """
on run argv
    set fieldSep to ASCII character 30
    set recSep to ASCII character 29
    if (count of argv) < 2 then
        return ""
    end if
    set maxLen to (item 1 of argv) as integer
    set targetUids to items 2 thru -1 of argv
    set outList to {}
    tell application "iTerm2"
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    set sUid to ""
                    try
                        set sUid to unique ID of s
                    end try
                    if sUid is in targetUids then
                        set rawTxt to ""
                        try
                            set rawTxt to contents of s
                        end try
                        if (length of rawTxt) > maxLen then
                            set rawTxt to text (-maxLen) thru -1 of rawTxt
                        end if
                        set end of outList to sUid & fieldSep & rawTxt
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    set oldDelims to AppleScript's text item delimiters
    set AppleScript's text item delimiters to recSep
    set joined to outList as text
    set AppleScript's text item delimiters to oldDelims
    return joined
end run
"""
    rc, out, _ = run_cmd_fn(["/usr/bin/osascript", "-e", script, str(eff_chars), *clean_uids], 6.0)
    if rc != 0:
        return {}
    results: dict[str, str] = {}
    for rec in out.split("\x1d"):
        if not rec or "\x1e" not in rec:
            continue
        uid, raw = rec.split("\x1e", 1)
        uid = uid.strip()
        if uid:
            results[uid] = clean_terminal_tail(raw, max_lines=clamped_lines)
    return results


def get_iterm_session_tail(
    uid: str,
    *,
    max_lines: int = 60,
    run_cmd_fn: Callable[[list[str], float], tuple[int, str, str]] = _run_cmd,
) -> tuple[bool, str]:
    if not uid:
        return False, "missing iterm session uid"
    if not _iterm_running(run_cmd_fn):
        return False, "iTerm2 is not running"

    clamped_lines = max(10, min(int(max_lines), 500))
    eff_chars = max(2500, min(50000, clamped_lines * 180))
    script = """
on run argv
    set targetUid to item 1 of argv
    set maxLen to 8000
    if (count of argv) >= 2 then
        set maxLen to (item 2 of argv) as integer
    end if
    tell application "iTerm2"
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if (unique ID of s) is targetUid then
                        set rawTxt to contents of s
                        if (length of rawTxt) > maxLen then
                            set rawTxt to text (-maxLen) thru -1 of rawTxt
                        end if
                        return "FOUND" & (ASCII character 30) & rawTxt
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return "NOT_FOUND"
end run
"""
    rc, out, err = run_cmd_fn(["/usr/bin/osascript", "-e", script, uid, str(eff_chars)], 6.0)
    if rc != 0:
        return False, (err or out or f"osascript exit {rc}").strip()
    if not out.startswith("FOUND\x1e"):
        return False, "session not found in iTerm2"
    raw = out.split("\x1e", 1)[1]
    return True, clean_terminal_tail(raw, max_lines=clamped_lines)


def capture_tmux_tail(
    pane_id: str,
    *,
    max_lines: int = 60,
    run_cmd_fn: Callable[[list[str], float], tuple[int, str, str]] = _run_cmd,
) -> str:
    tmux_bin = resolve_tmux_bin()
    if not tmux_bin or not pane_id:
        return ""
    clamped_lines = max(10, min(int(max_lines), 500))
    tmux_hist = max(180, clamped_lines * 2)
    rc, out, _ = run_cmd_fn([tmux_bin, "capture-pane", "-p", "-t", pane_id, "-S", f"-{tmux_hist}"], 3.0)
    if rc != 0:
        return ""
    return clean_terminal_tail(out, max_lines=clamped_lines)


def classify_terminal_screen(
    tail_text: str,
    log_pending: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Classify terminal tail into ('waiting_approval'|'running'|'idle', snippet, approval_hint)."""
    lines = [ln.strip() for ln in (tail_text or "").splitlines() if ln.strip()]
    content_lines = [ln for ln in lines if not _FOOTER_LINE_RE.search(ln)]
    bottom_block = "\n".join(content_lines[-14:])
    last_few = "\n".join(content_lines[-6:])

    snippet_candidates = [
        ln
        for ln in content_lines[-12:]
        if ln not in (">", "> ") and not re.match(r"^[─═│┌┐└┘├┤┬┴┼\s]+$", ln)
    ]
    summary_snippet = _clip(" | ".join(snippet_candidates[-2:]), 120) if snippet_candidates else "等待指令输入 (> )"

    has_spinner = bool(_SPINNER_RE.search(last_few) or _RUNNING_CUES_RE.search(last_few))
    is_idle_prompt = bool(
        content_lines
        and content_lines[-1].lstrip().startswith(">")
        and len(content_lines[-1].strip()) <= 3
    )

    if log_pending:
        tool_hint = str(log_pending.get("tool_name") or "Tool Confirmation")
        return "waiting_approval", f"⏳ 等待确认: {tool_hint}", tool_hint

    if not is_idle_prompt:
        if _YN_PROMPT_TAIL_RE.search("\n".join(content_lines[-3:])):
            return "waiting_approval", _clip(content_lines[-1], 100), "终端确认 [y/n]"
        if _APPROVAL_CUES_RE.search(bottom_block) and not has_spinner:
            hint_line = next(
                (ln for ln in reversed(content_lines[-12:]) if _APPROVAL_CUES_RE.search(ln)),
                "等待权限审批",
            )
            return "waiting_approval", _clip(hint_line, 100), _clip(hint_line, 60)

    if has_spinner:
        return "running", summary_snippet, ""
    return "idle", summary_snippet, ""


def detect_approval_prompt_kind(tail_text: str) -> tuple[str, bool]:
    """Return (kind='selector'|'yn'|'unknown', has_option_two_always)."""
    lines = [ln.strip() for ln in (tail_text or "").splitlines() if ln.strip()]
    bottom = "\n".join(lines[-14:])
    last_few = "\n".join(lines[-8:])
    is_sel = bool(_SELECTOR_RE.search(bottom))
    is_yn = bool(_YN_PROMPT_RE.search(last_few)) and not is_sel
    has_opt2 = bool(re.search(r"(?:^|\n)\s*2\.\s*[^\n]*(?:always|session|remember)", bottom, re.IGNORECASE))
    if is_sel:
        return "selector", has_opt2
    if is_yn:
        return "yn", False
    return "unknown", has_opt2


def tail_digest(tail_text: str) -> str:
    lines = [ln.rstrip() for ln in (tail_text or "").splitlines() if ln.strip()]
    body = "\n".join(lines[-24:])
    return hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()[:16]


class TerminalBridge:
    """Thread-safe macOS terminal discovery, batched capture, Raw-Mode injection, and Git inspection."""

    def __init__(
        self,
        *,
        enable_probe: bool = True,
        registry_path: str | None = None,
        run_cmd_fn: Callable[[list[str], float], tuple[int, str, str]] | None = None,
        procs_fn: Callable[[], list[dict[str, Any]]] | None = None,
        tmux_panes_fn: Callable[[], list[dict[str, Any]]] | None = None,
        iterm_sessions_fn: Callable[[], tuple[list[dict[str, Any]], str]] | None = None,
        iterm_tails_fn: Callable[[list[str], int], dict[str, str]] | None = None,
        iterm_tail_fn: Callable[[str, int], tuple[bool, str]] | None = None,
        tmux_tail_fn: Callable[[str, int], str] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.enable_probe = bool(enable_probe)
        self.registry_path = registry_path if registry_path is not None else (
            _DEFAULT_FEISHU_REGISTRY if self.enable_probe else ""
        )
        self._run_cmd_fn = run_cmd_fn or _run_cmd
        self._procs_fn = procs_fn
        self._tmux_panes_fn = tmux_panes_fn
        self._iterm_sessions_fn = iterm_sessions_fn
        self._iterm_tails_fn = iterm_tails_fn
        self._iterm_tail_fn = iterm_tail_fn
        self._tmux_tail_fn = tmux_tail_fn
        self._sleep_fn = sleep_fn or time.sleep

        self._lock = threading.Lock()
        self._send_locks_guard = threading.Lock()
        self._send_locks: OrderedDict[str, threading.Lock] = OrderedDict()
        self._known_iterm_by_tty: dict[str, dict[str, Any]] = {}
        self._git_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._registry_cache: tuple[str, int, int, dict[str, int], dict[str, str]] | None = None
        self._probe_lock = threading.Lock()
        self._structural_cache: tuple[float, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str] | None = None
        self._structural_inflight: list[Any] | None = None

    def _get_live_structures(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str]:
        use_cache = (
            self._procs_fn is None
            and self._tmux_panes_fn is None
            and self._iterm_sessions_fn is None
        )
        if not use_cache:
            procs = self._procs_fn() if self._procs_fn is not None else discover_agy_processes(run_cmd_fn=self._run_cmd_fn)
            if not procs:
                return [], [], [], ""
            tmux_panes = (
                self._tmux_panes_fn() if self._tmux_panes_fn is not None else list_tmux_panes(run_cmd_fn=self._run_cmd_fn)
            )
            iterm_sessions, active_uid = (
                self._iterm_sessions_fn()
                if self._iterm_sessions_fn is not None
                else list_iterm_sessions(run_cmd_fn=self._run_cmd_fn)
            )
            return procs, tmux_panes, iterm_sessions, active_uid

        now_mono = time.monotonic()
        inflight: list[Any] | None = None
        is_leader = False
        with self._probe_lock:
            cached = self._structural_cache
            if cached is not None and (now_mono - cached[0]) < 0.8:
                return cached[1], cached[2], cached[3], cached[4]
            if self._structural_inflight is not None:
                inflight = self._structural_inflight
            else:
                inflight = [threading.Event(), None, None]
                self._structural_inflight = inflight
                is_leader = True

        if not is_leader and inflight is not None:
            inflight[0].wait(timeout=10.0)
            if inflight[2] is not None:
                raise inflight[2]
            if inflight[1] is not None:
                return inflight[1]

        assert inflight is not None
        try:
            procs = discover_agy_processes(run_cmd_fn=self._run_cmd_fn)
            if not procs:
                res = ([], [], [], "")
            else:
                tmux_panes = list_tmux_panes(run_cmd_fn=self._run_cmd_fn)
                iterm_sessions, active_uid = list_iterm_sessions(run_cmd_fn=self._run_cmd_fn)
                res = (procs, tmux_panes, iterm_sessions, active_uid)
            with self._probe_lock:
                self._structural_cache = (time.monotonic(), *res)
            inflight[1] = res
            return res
        except BaseException as exc:
            inflight[2] = exc
            raise
        finally:
            inflight[0].set()
            with self._probe_lock:
                if self._structural_inflight is inflight:
                    self._structural_inflight = None

    def _get_send_lock(self, key: str) -> threading.Lock:
        with self._send_locks_guard:
            lk = self._send_locks.get(key)
            if lk is not None:
                self._send_locks.move_to_end(key)
                return lk
            while len(self._send_locks) >= 128:
                evict_key = None
                for cand_k, cand_lk in self._send_locks.items():
                    if not cand_lk.locked():
                        evict_key = cand_k
                        break
                if evict_key is None:
                    break
                self._send_locks.pop(evict_key, None)
            lk = threading.Lock()
            self._send_locks[key] = lk
            return lk

    def _read_feishu_registry(self) -> tuple[dict[str, int], dict[str, str]]:
        reg_path = self.registry_path
        if not reg_path:
            return {}, {}
        try:
            st = os.stat(reg_path)
        except OSError:
            with self._lock:
                self._registry_cache = None
            return {}, {}
        with self._lock:
            cached = self._registry_cache
            if (
                cached is not None
                and cached[0] == reg_path
                and cached[1] == st.st_mtime_ns
                and cached[2] == st.st_size
            ):
                return dict(cached[3]), dict(cached[4])
        try:
            with open(reg_path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if not isinstance(obj, dict):
                return {}, {}
            k2id: dict[str, int] = {}
            for k, v in (obj.get("key_to_id") or {}).items():
                try:
                    k2id[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue
            c2k = {str(k): str(v) for k, v in (obj.get("cid_to_key") or {}).items()}
            with self._lock:
                self._registry_cache = (reg_path, st.st_mtime_ns, st.st_size, dict(k2id), dict(c2k))
            return k2id, c2k
        except Exception:
            return {}, {}

    def discover_live_sessions(
        self,
        *,
        fetch_tails: bool = True,
        max_lines: int = 50,
    ) -> list[dict[str, Any]]:
        """Discover live interactive agy CLI sessions + tmux/iTerm2 handles & optional screen tails."""
        if not self.enable_probe and self._procs_fn is None:
            return []

        procs, tmux_panes, iterm_sessions, active_uid = self._get_live_structures()
        if not procs:
            return []

        tmux_by_tty = {p["tty"]: p for p in tmux_panes if p.get("tty")}
        iterm_by_tty = {s["tty"]: s for s in iterm_sessions if s.get("tty")}
        iterm_by_uid = {s["unique_id"]: s for s in iterm_sessions if s.get("unique_id")}
        key_to_sid, _ = self._read_feishu_registry()

        results: list[dict[str, Any]] = []
        iterm_uids_needed: list[str] = []

        with self._lock:
            known_map = dict(self._known_iterm_by_tty)

        for proc in procs:
            tty = str(proc.get("tty") or "")
            tm = tmux_by_tty.get(tty)
            it = iterm_by_tty.get(tty)
            if not it and tty in known_map:
                k = known_map[tty]
                if not iterm_sessions or k["unique_id"] in iterm_by_uid or k.get("pid") == proc.get("pid"):
                    it = k
            if it and tty:
                with self._lock:
                    self._known_iterm_by_tty[tty] = {
                        "unique_id": str(it.get("unique_id") or ""),
                        "name": str(it.get("name") or ""),
                        "pid": int(proc.get("pid") or 0),
                    }
                    if len(self._known_iterm_by_tty) > 64:
                        for old_tty in list(self._known_iterm_by_tty.keys())[:-48]:
                            self._known_iterm_by_tty.pop(old_tty, None)

            tmux_pane = str(tm["pane_id"]) if tm else ""
            iterm_uid = str(it["unique_id"]) if it else ""
            if tmux_pane:
                session_key = f"tmux:{tmux_pane}"
            elif iterm_uid:
                session_key = f"iterm:{iterm_uid}"
            else:
                session_key = f"tty:{tty}"

            if fetch_tails and not tmux_pane and iterm_uid:
                iterm_uids_needed.append(iterm_uid)

            cwd = str(proc.get("cwd") or (tm.get("current_path") if tm else "") or "")
            project = os.path.basename(cwd.rstrip("/")) or cwd or "(unknown)"
            cid = str(proc.get("conversation_id") or "")
            results.append(
                {
                    "session_key": session_key,
                    "terminal_short_id": key_to_sid.get(session_key),
                    "pid": int(proc.get("pid") or 0),
                    "tty": tty,
                    "etime": str(proc.get("etime") or ""),
                    "command": redact_secret_text(str(proc.get("command") or "")),
                    "cwd": cwd,
                    "project": project,
                    "conversation_id": cid,
                    "iterm_session_id": iterm_uid,
                    "iterm_name": str(it.get("name") or "") if it else "",
                    "tmux_pane": tmux_pane,
                    "tmux_target": str(tm.get("target") or "") if tm else "",
                    "is_focused_iterm": bool(iterm_uid and iterm_uid == active_uid),
                    "can_interact": bool(tmux_pane or iterm_uid),
                    "tail": "",
                    "tail_hash": "",
                    "screen_status": "idle",
                    "screen_snippet": "",
                    "approval_hint": "",
                }
            )

        iterm_tails: dict[str, str] = {}
        if fetch_tails and iterm_uids_needed:
            if self._iterm_tails_fn is not None:
                iterm_tails = self._iterm_tails_fn(iterm_uids_needed, max_lines)
            else:
                iterm_tails = get_iterm_tails_batch(
                    iterm_uids_needed, max_lines=max_lines, run_cmd_fn=self._run_cmd_fn
                )

        for item in results:
            if not fetch_tails:
                continue
            tail = ""
            if item["tmux_pane"]:
                if self._tmux_tail_fn is not None:
                    tail = self._tmux_tail_fn(item["tmux_pane"], max_lines)
                else:
                    tail = capture_tmux_tail(item["tmux_pane"], max_lines=max_lines, run_cmd_fn=self._run_cmd_fn)
            elif item["iterm_session_id"]:
                uid = item["iterm_session_id"]
                if uid in iterm_tails:
                    tail = iterm_tails[uid]
                else:
                    if self._iterm_tail_fn is not None:
                        ok_t, t_res = self._iterm_tail_fn(uid, max_lines)
                    else:
                        ok_t, t_res = get_iterm_session_tail(uid, max_lines=max_lines, run_cmd_fn=self._run_cmd_fn)
                    if ok_t:
                        tail = t_res
            if tail:
                st, snip, ahint = classify_terminal_screen(tail, None)
                item["tail"] = tail
                item["tail_hash"] = tail_digest(tail)
                item["screen_status"] = st
                item["screen_snippet"] = snip
                item["approval_hint"] = ahint
        return results

    def fetch_tail(self, handle: dict[str, Any], *, max_lines: int = 80) -> tuple[bool, str]:
        tmux_pane = str(handle.get("tmux_pane") or "").strip()
        iterm_uid = str(handle.get("iterm_session_id") or "").strip()
        if tmux_pane:
            if self._tmux_tail_fn is not None:
                txt = self._tmux_tail_fn(tmux_pane, max_lines)
            else:
                txt = capture_tmux_tail(tmux_pane, max_lines=max_lines, run_cmd_fn=self._run_cmd_fn)
            return bool(txt), txt
        if iterm_uid:
            if self._iterm_tail_fn is not None:
                return self._iterm_tail_fn(iterm_uid, max_lines)
            return get_iterm_session_tail(iterm_uid, max_lines=max_lines, run_cmd_fn=self._run_cmd_fn)
        return False, "会话未绑定可操作的 iTerm2 或 tmux 终端句柄"

    def _iterm_write_no_newline(self, uid: str, text: str) -> tuple[bool, str]:
        script = """
on run argv
    set targetUid to item 1 of argv
    set payload to item 2 of argv
    tell application "iTerm2"
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if (unique ID of s) is targetUid then
                        tell s to write text payload newline no
                        return "OK"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return "NOT_FOUND"
end run
"""
        rc, out, err = self._run_cmd_fn(["/usr/bin/osascript", "-e", script, uid, text], 5.0)
        if rc != 0:
            return False, (err or out or f"osascript exit {rc}").strip()
        if out.strip() != "OK":
            return False, "iTerm2 session not found"
        return True, ""

    def _iterm_write_ascii_char(self, uid: str, code: int) -> tuple[bool, str]:
        script = f"""
on run argv
    set targetUid to item 1 of argv
    tell application "iTerm2"
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if (unique ID of s) is targetUid then
                        tell s to write text (ASCII character {int(code)}) newline no
                        return "OK"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return "NOT_FOUND"
end run
"""
        rc, out, err = self._run_cmd_fn(["/usr/bin/osascript", "-e", script, uid], 5.0)
        if rc != 0:
            return False, (err or out or f"osascript exit {rc}").strip()
        if out.strip() != "OK":
            return False, "iTerm2 session not found"
        return True, ""

    def _iterm_write_down_arrow(self, uid: str) -> tuple[bool, str]:
        script = """
on run argv
    set targetUid to item 1 of argv
    tell application "iTerm2"
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if (unique ID of s) is targetUid then
                        tell s to write text ((ASCII character 27) & "[B") newline no
                        return "OK"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return "NOT_FOUND"
end run
"""
        rc, out, err = self._run_cmd_fn(["/usr/bin/osascript", "-e", script, uid], 5.0)
        if rc != 0:
            return False, (err or out or f"osascript exit {rc}").strip()
        if out.strip() != "OK":
            return False, "iTerm2 session not found"
        return True, ""

    def send_text(
        self,
        handle: dict[str, Any],
        text: str,
        *,
        plan_first: bool = False,
    ) -> tuple[bool, str, str]:
        """Inject text into AGY terminal using two-step Raw-Mode safe sequence.

        Returns `(ok, transport_detail, sent_payload)`.
        """
        raw = str(text or "").strip()
        if not raw:
            return False, "消息内容不能为空", ""
        if plan_first and not raw.startswith("/"):
            raw = (
                "[Plan First] Please inspect and present your step-by-step plan "
                "before editing files or running destructive commands: " + raw
            )
        clean_payload = re.sub(r"[\r\n]+", " ", raw).strip()
        if not clean_payload:
            return False, "消息内容不能为空", ""

        key = str(handle.get("session_key") or handle.get("id") or "default")
        tmux_pane = str(handle.get("tmux_pane") or "").strip()
        iterm_uid = str(handle.get("iterm_session_id") or "").strip()

        with self._get_send_lock(key):
            if tmux_pane:
                tmux_bin = resolve_tmux_bin()
                if not tmux_bin:
                    return False, "未找到 tmux 可执行文件", ""
                rc1, _, err1 = self._run_cmd_fn(
                    [tmux_bin, "send-keys", "-t", tmux_pane, "-l", "--", clean_payload],
                    3.0,
                )
                if rc1 != 0:
                    return False, (err1 or f"tmux send-keys exit {rc1}").strip(), ""
                self._sleep_fn(0.12)
                rc2, _, err2 = self._run_cmd_fn([tmux_bin, "send-keys", "-t", tmux_pane, "Enter"], 3.0)
                if rc2 != 0:
                    return False, (err2 or f"tmux Enter exit {rc2}").strip(), ""
                return True, "ok (tmux)", clean_payload

            if iterm_uid:
                ok1, msg1 = self._iterm_write_no_newline(iterm_uid, clean_payload)
                if not ok1:
                    return False, msg1, ""
                self._sleep_fn(0.12)
                ok2, msg2 = self._iterm_write_ascii_char(iterm_uid, 13)
                if not ok2:
                    return False, msg2, ""
                return True, "ok (iTerm2)", clean_payload

        return False, "会话缺少可用的 iTerm2 ID 或 tmux 窗格绑定", ""

    def send_approval(
        self,
        handle: dict[str, Any],
        *,
        decision: str = "allow",
        force_y: bool = False,
        force_n: bool = False,
    ) -> tuple[bool, str]:
        """Execute permission decision ('allow' | 'allow_always' | 'deny') safely on terminal."""
        dec = (decision or "allow").strip().lower()
        if dec not in ("allow", "allow_always", "deny"):
            return False, f"无效的审批动作: {dec}"

        key = str(handle.get("session_key") or handle.get("id") or "default")
        tmux_pane = str(handle.get("tmux_pane") or "").strip()
        iterm_uid = str(handle.get("iterm_session_id") or "").strip()
        if not tmux_pane and not iterm_uid:
            return False, "会话缺少可用的 iTerm2/tmux 控制句柄"

        _, tail = self.fetch_tail(handle, max_lines=24)
        kind, has_opt2 = detect_approval_prompt_kind(tail)

        with self._get_send_lock(key):
            if tmux_pane:
                tmux_bin = resolve_tmux_bin()
                if not tmux_bin:
                    return False, "未找到 tmux"
                if dec == "deny":
                    use_n = force_n or (kind == "yn")
                    if use_n:
                        rc1, _, err1 = self._run_cmd_fn([tmux_bin, "send-keys", "-t", tmux_pane, "-l", "--", "n"], 3.0)
                        if rc1 != 0:
                            return False, err1.strip()
                        self._sleep_fn(0.12)
                        rc2, _, err2 = self._run_cmd_fn([tmux_bin, "send-keys", "-t", tmux_pane, "Enter"], 3.0)
                        return (rc2 == 0), ("n + Enter (tmux)" if rc2 == 0 else err2.strip())
                    rc, _, err = self._run_cmd_fn([tmux_bin, "send-keys", "-t", tmux_pane, "Escape"], 3.0)
                    return (rc == 0), ("Esc (tmux)" if rc == 0 else err.strip())

                if dec == "allow_always" and kind != "yn" and not force_y:
                    if has_opt2:
                        rc1, _, err1 = self._run_cmd_fn([tmux_bin, "send-keys", "-t", tmux_pane, "-l", "--", "2"], 3.0)
                        detail_prefix = "2 + Enter (tmux)"
                    else:
                        rc1, _, err1 = self._run_cmd_fn([tmux_bin, "send-keys", "-t", tmux_pane, "Down"], 3.0)
                        detail_prefix = "Down + Enter (tmux)"
                    if rc1 != 0:
                        return False, err1.strip()
                    self._sleep_fn(0.12)
                    rc2, _, err2 = self._run_cmd_fn([tmux_bin, "send-keys", "-t", tmux_pane, "Enter"], 3.0)
                    return (rc2 == 0), (detail_prefix if rc2 == 0 else err2.strip())

                use_y = force_y or (kind == "yn")
                if use_y:
                    rc1, _, err1 = self._run_cmd_fn([tmux_bin, "send-keys", "-t", tmux_pane, "-l", "--", "y"], 3.0)
                    if rc1 != 0:
                        return False, err1.strip()
                    self._sleep_fn(0.12)
                rc2, _, err2 = self._run_cmd_fn([tmux_bin, "send-keys", "-t", tmux_pane, "Enter"], 3.0)
                return (rc2 == 0), (("y + Enter (tmux)" if use_y else "Enter (tmux)") if rc2 == 0 else err2.strip())

            # iTerm2 branch
            if dec == "deny":
                use_n = force_n or (kind == "yn")
                if use_n:
                    ok1, msg1 = self._iterm_write_no_newline(iterm_uid, "n")
                    if not ok1:
                        return False, msg1
                    self._sleep_fn(0.12)
                    ok2, msg2 = self._iterm_write_ascii_char(iterm_uid, 13)
                    return ok2, ("n + Enter (iTerm2)" if ok2 else msg2)
                ok, msg = self._iterm_write_ascii_char(iterm_uid, 27)
                return ok, ("Esc (iTerm2)" if ok else msg)

            if dec == "allow_always" and kind != "yn" and not force_y:
                if has_opt2:
                    ok1, msg1 = self._iterm_write_no_newline(iterm_uid, "2")
                    detail_lbl = "2 + Enter (iTerm2)"
                else:
                    ok1, msg1 = self._iterm_write_down_arrow(iterm_uid)
                    detail_lbl = "Down + Enter (iTerm2)"
                if not ok1:
                    return False, msg1
                self._sleep_fn(0.12)
                ok2, msg2 = self._iterm_write_ascii_char(iterm_uid, 13)
                return ok2, (detail_lbl if ok2 else msg2)

            use_y = force_y or (kind == "yn")
            if use_y:
                ok1, msg1 = self._iterm_write_no_newline(iterm_uid, "y")
                if not ok1:
                    return False, msg1
                self._sleep_fn(0.12)
            ok2, msg2 = self._iterm_write_ascii_char(iterm_uid, 13)
            return ok2, (("y + Enter (iTerm2)" if use_y else "Enter (iTerm2)") if ok2 else msg2)

    def send_interrupt(self, handle: dict[str, Any], *, signal_name: str = "esc") -> tuple[bool, str]:
        sig = (signal_name or "esc").strip().lower()
        if sig not in ("esc", "ctrl_c", "ctrlc", "c"):
            return False, f"无效中断信号: {signal_name}"
        is_ctrlc = sig in ("ctrl_c", "ctrlc", "c")
        code = 3 if is_ctrlc else 27
        label = "Ctrl+C" if is_ctrlc else "Esc"
        key = str(handle.get("session_key") or handle.get("id") or "default")
        tmux_pane = str(handle.get("tmux_pane") or "").strip()
        iterm_uid = str(handle.get("iterm_session_id") or "").strip()

        with self._get_send_lock(key):
            if tmux_pane:
                tmux_bin = resolve_tmux_bin()
                if not tmux_bin:
                    return False, "未找到 tmux"
                rc, _, err = self._run_cmd_fn(
                    [tmux_bin, "send-keys", "-t", tmux_pane, "C-c" if is_ctrlc else "Escape"],
                    3.0,
                )
                return (rc == 0), (f"{label} (tmux)" if rc == 0 else err.strip())
            if iterm_uid:
                ok, msg = self._iterm_write_ascii_char(iterm_uid, code)
                return ok, (f"{label} (iTerm2)" if ok else msg)
        return False, "会话缺少 iTerm2/tmux 控制句柄"

    def _store_git_cache(self, clean_cwd: str, now: float, res: dict[str, Any]) -> None:
        with self._lock:
            self._git_cache[clean_cwd] = (now, dict(res))
            if len(self._git_cache) > 64:
                stale = [k for k, (ts, _) in self._git_cache.items() if (now - ts) > 30.0]
                for k in stale:
                    self._git_cache.pop(k, None)
                if len(self._git_cache) > 64:
                    oldest = sorted(self._git_cache.items(), key=lambda kv: kv[1][0])
                    for k, _ in oldest[: len(self._git_cache) - 48]:
                        self._git_cache.pop(k, None)

    def get_git_summary(self, cwd: str) -> dict[str, Any]:
        clean_cwd = os.path.abspath(os.path.expanduser(cwd or "")) if cwd else ""
        if not clean_cwd or not os.path.isdir(clean_cwd) or not self.enable_probe:
            return {"is_git": False, "branch": "", "dirty_files": 0, "staged_files": 0, "untracked_files": 0}

        now = time.monotonic()
        with self._lock:
            cached = self._git_cache.get(clean_cwd)
            if cached is not None and (now - cached[0]) < 8.0:
                return dict(cached[1])

        rc_st, out_st, _ = self._run_cmd_fn(
            ["git", "-C", clean_cwd, "status", "--porcelain=v2", "--branch"],
            1.8,
        )
        if rc_st != 0:
            res = {"is_git": False, "branch": "", "dirty_files": 0, "staged_files": 0, "untracked_files": 0}
            self._store_git_cache(clean_cwd, now, res)
            return res

        branch = ""
        staged = 0
        dirty = 0
        untracked = 0
        if out_st:
            for ln in out_st.splitlines():
                if not ln:
                    continue
                if ln.startswith("# branch.head "):
                    br = ln[14:].strip()
                    branch = "HEAD" if br == "(detached)" else br
                elif ln.startswith("? "):
                    untracked += 1
                elif len(ln) >= 4 and ln[0] in ("1", "2", "u") and ln[1] == " ":
                    x, y = ln[2], ln[3]
                    if x != ".":
                        staged += 1
                    if y != ".":
                        dirty += 1
        res = {
            "is_git": True,
            "branch": branch or "HEAD",
            "dirty_files": dirty,
            "staged_files": staged,
            "untracked_files": untracked,
            "total_changes": dirty + staged + untracked,
        }
        self._store_git_cache(clean_cwd, now, res)
        return res

    def get_git_diff(
        self,
        cwd: str,
        *,
        file_path: str = "",
        staged: bool = False,
        max_chars: int = 40000,
    ) -> dict[str, Any]:
        clean_cwd = os.path.abspath(os.path.expanduser(cwd or "")) if cwd else ""
        if not clean_cwd or not os.path.isdir(clean_cwd):
            return {"ok": False, "error": "invalid_cwd", "diff": "", "files": []}

        rc_top, out_top, _ = self._run_cmd_fn(["git", "-C", clean_cwd, "rev-parse", "--is-inside-work-tree"], 1.2)
        if rc_top != 0 or out_top.strip().lower() != "true":
            return {"ok": False, "error": "not_git_repo", "diff": "", "files": []}

        _, out_st, _ = self._run_cmd_fn(["git", "-C", clean_cwd, "status", "--porcelain=v1"], 1.5)
        changed_files: list[dict[str, str]] = []
        for ln in out_st.splitlines():
            if len(ln) < 4:
                continue
            code = ln[:2]
            fp = ln[3:].strip()
            if " -> " in fp:
                fp = fp.split(" -> ", 1)[1]
            changed_files.append({"status": code.strip() or "M", "path": fp})

        cmd = ["git", "-C", clean_cwd, "diff"]
        if staged:
            cmd.append("--cached")
        if file_path:
            # Prevent path traversal or flag injection
            safe_fp = file_path.lstrip("/") if not file_path.startswith("-") else ""
            if safe_fp and ".." not in safe_fp.split("/"):
                cmd.extend(["--", safe_fp])
        rc_d, out_d, err_d = self._run_cmd_fn(cmd, 2.5)
        if rc_d != 0:
            return {"ok": False, "error": (err_d or "git diff failed").strip(), "diff": "", "files": changed_files}

        truncated = len(out_d) > max_chars
        diff_txt = redact_secret_text(out_d[:max_chars] if truncated else out_d)
        return {
            "ok": True,
            "cwd": clean_cwd,
            "staged": bool(staged),
            "truncated": truncated,
            "files": changed_files[:80],
            "diff": diff_txt,
        }
