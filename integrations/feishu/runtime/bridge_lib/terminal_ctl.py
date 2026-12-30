"""Low-level macOS terminal control: process discovery, iTerm2 AppleScript, and tmux."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

_SEND_LOCKS_GUARD = threading.Lock()
_SEND_LOCKS: "OrderedDict[str, threading.Lock]" = OrderedDict()
_SEND_LOCKS_MAX = 128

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
    r"^\s*Tip:\s*Use\s*/feedback"
    r")",
    re.IGNORECASE,
)

_SECRET_QUERY_RE = re.compile(
    r"([?&](?:api[_-]?key|key|token|access[_-]?key|secret|ticket)=)[^&\s\"']+",
    re.IGNORECASE,
)
_URL_TOKEN_RE = re.compile(
    r"(colab-runtime-proxy-token=|token=|[?&](?:api[_-]?key|key|access[_-]?key|secret|ticket)=)[A-Za-z0-9._~+/-]+",
    re.IGNORECASE,
)
_SECRET_ENV_RE = re.compile(
    r"([A-Za-z0-9_]*(?:TOKEN|KEY|SECRET|PASS|PASSWORD|AUTH|CRED)[A-Za-z0-9_]*)=(?!\[?REDACTED\]?(?:[&\s\"']|$))\S+",
    re.IGNORECASE,
)
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAQ\.[A-Za-z0-9_.-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{10,}", re.IGNORECASE),
    re.compile(r"\bt-[A-Za-z0-9._-]{16,}"),
    re.compile(
        r"\b[A-Za-z0-9_]*(?:api[_-]?key|token|secret)\s*[:=]\s*['\"]?[A-Za-z0-9._-]{8,}['\"]?",
        re.IGNORECASE,
    ),
)

_PRESENCE_LOCK_RE = re.compile(
    r"/presence/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.lock$",
    re.IGNORECASE,
)

# Non-interactive subcommands of `agy` that are daemons/one-shots, not interactive CLI terminals
_NON_INTERACTIVE_AGY_SUBCMDS = frozenset(
    {
        "remote-control",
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


_SECRET_LITERALS_LOCK = threading.Lock()
_SECRET_LITERALS: set = set()


def register_secret_literal(secret: str) -> None:
    s = (secret or "").strip()
    if len(s) >= 8:
        with _SECRET_LITERALS_LOCK:
            _SECRET_LITERALS.add(s)


def _get_send_lock(key: str) -> threading.Lock:
    with _SEND_LOCKS_GUARD:
        lk = _SEND_LOCKS.get(key)
        if lk is not None:
            _SEND_LOCKS.move_to_end(key)
            return lk
        if len(_SEND_LOCKS) >= _SEND_LOCKS_MAX:
            for old_k, old_lk in list(_SEND_LOCKS.items()):
                if not old_lk.locked():
                    _SEND_LOCKS.pop(old_k, None)
                    if len(_SEND_LOCKS) < _SEND_LOCKS_MAX:
                        break
        lk = threading.Lock()
        _SEND_LOCKS[key] = lk
        return lk


def redact_secrets(text: str) -> str:
    if not text:
        return ""
    out = _SECRET_QUERY_RE.sub(r"\1[REDACTED]", text)
    out = _URL_TOKEN_RE.sub(r"\1[REDACTED]", out)
    out = _SECRET_ENV_RE.sub(r"\1=[REDACTED]", out)
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    with _SECRET_LITERALS_LOCK:
        literals = list(_SECRET_LITERALS)
    for lit in literals:
        if lit in out:
            out = out.replace(lit, "[REDACTED]")
    return out


def _strip_terminal_chrome_line(ln: str) -> Optional[str]:
    """Strip box-drawing borders and CLI HUD footer chrome so mobile cards read cleanly."""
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


def clean_terminal_tail(raw_text: str, max_lines: int = 40, strip_chrome: bool = True) -> str:
    """Clean ANSI/control chars, optional TUI borders/footers, and excessive blank lines."""
    if not raw_text:
        return ""
    s = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    s = _ANSI_OSC_RE.sub("", s)
    s = _ANSI_CSI_RE.sub("", s)
    s = _ANSI_ESC_RE.sub("", s)
    s = _CTRL_CHAR_RE.sub("", s)
    lines: List[str] = []
    for raw_ln in s.splitlines():
        ln = raw_ln.rstrip()
        if strip_chrome:
            stripped = _strip_terminal_chrome_line(ln)
            if stripped is None:
                continue
            ln = stripped
        lines.append(ln)
    # Drop trailing empty lines
    while lines and not lines[-1]:
        lines.pop()
    # Collapse consecutive blank lines (>1 -> 1)
    compact: List[str] = []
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
    return redact_secrets("\n".join(tail))


def normalize_tty(tty_raw: str) -> str:
    t = (tty_raw or "").strip()
    if not t or t in ("??", "-"):
        return ""
    if t.startswith("/dev/"):
        return t
    if t.startswith("tty"):
        return "/dev/" + t
    return "/dev/tty" + t


def _run_cmd(argv: List[str], timeout: float = 5.0) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout:.1f}s"
    except OSError as exc:
        return 127, "", str(exc)


def resolve_tmux_bin() -> str:
    for cand in (
        shutil.which("tmux") or "",
        "/opt/homebrew/bin/tmux",
        "/usr/local/bin/tmux",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def resolve_agy_bin() -> str:
    for cand in (
        shutil.which("agy") or "",
        os.path.expanduser("~/.local/bin/agy"),
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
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


def discover_agy_processes() -> List[Dict[str, Any]]:
    """Discover running interactive `agy` CLI processes, their tty, cwd, and active lock CID."""
    rc, out, _ = _run_cmd(["/bin/ps", "-eo", "pid=,ppid=,tty=,etime=,stat=,command="], timeout=3.0)
    if rc != 0 or not out:
        return []

    procs: List[Dict[str, Any]] = []
    pids: List[int] = []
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
                "conversation_id": "",
            }
        )

    if not pids:
        return []

    # Enrich cwd and active ~/.gemini/antigravity-cli/presence/<uuid>.lock in one lsof call
    pid_arg = ",".join(str(p) for p in pids)
    lsof_bin = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else (shutil.which("lsof") or "lsof")
    rc_lsof, out_lsof, _ = _run_cmd([lsof_bin, "-nP", "-p", pid_arg, "-F", "pfn"], timeout=4.0)
    if out_lsof:
        by_pid = {p["pid"]: p for p in procs}
        cur_pid: Optional[int] = None
        cur_fd: str = ""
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
                elif not entry["conversation_id"]:
                    m = _PRESENCE_LOCK_RE.search(val)
                    if m:
                        entry["conversation_id"] = m.group(1)

    return procs


def list_tmux_panes() -> List[Dict[str, Any]]:
    """List active tmux panes if tmux server is running."""
    tmux_bin = resolve_tmux_bin()
    if not tmux_bin:
        return []
    fmt = "#{pane_id}\t#{pane_tty}\t#{pane_pid}\t#{session_name}:#{window_index}.#{pane_index}\t#{pane_current_command}\t#{pane_current_path}"
    rc, out, _ = _run_cmd([tmux_bin, "list-panes", "-a", "-F", fmt], timeout=2.5)
    if rc != 0 or not out:
        return []
    panes: List[Dict[str, Any]] = []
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


def capture_tmux_tail(pane_id: str, max_lines: int = 45) -> str:
    tmux_bin = resolve_tmux_bin()
    if not tmux_bin or not pane_id:
        return ""
    rc, out, _ = _run_cmd([tmux_bin, "capture-pane", "-p", "-t", pane_id, "-S", "-150"], timeout=3.0)
    if rc != 0:
        return ""
    return clean_terminal_tail(out, max_lines=max_lines)


def _iterm_running() -> bool:
    rc, out, _ = _run_cmd(["/usr/bin/pgrep", "-f", "Contents/MacOS/iTerm2"], timeout=2.0)
    if rc == 0 and bool(out.strip()):
        return True
    rc2, out2, _ = _run_cmd(["/usr/bin/osascript", "-e", 'application "iTerm2" is running'], timeout=2.0)
    return rc2 == 0 and out2.strip().lower() == "true"


def list_iterm_sessions() -> Tuple[List[Dict[str, Any]], str]:
    """Return (sessions, active_session_uid) from iTerm2 via AppleScript."""
    if not _iterm_running():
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
    for attempt in range(2):
        rc, out, err = _run_cmd(["/usr/bin/osascript", "-e", script], timeout=8.0)
        if rc == 0 and out:
            break
        if attempt == 0:
            time.sleep(0.3)
    if rc != 0 or not out:
        return [], ""

    records = out.split("\x1d")
    cur_uid = records[0].strip() if records else ""
    sessions: List[Dict[str, Any]] = []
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


def get_iterm_tails_batch(target_uids: List[str], max_chars: int = 5500, max_lines: int = 45) -> Dict[str, str]:
    """Fetch cleaned terminal tails for a list of iTerm2 session unique IDs in one AppleScript call."""
    clean_uids = [u.strip() for u in target_uids if u and u.strip()]
    if not clean_uids or not _iterm_running():
        return {}
    eff_chars = max(200, min(50000, int(max_chars)))

    script = """
on run argv
    set fieldSep to ASCII character 30
    set recSep to ASCII character 29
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
    rc, out, _ = _run_cmd(["/usr/bin/osascript", "-e", script, str(eff_chars), *clean_uids], timeout=8.0)
    if rc != 0:
        return {}

    results: Dict[str, str] = {}
    for rec in out.split("\x1d"):
        if not rec or "\x1e" not in rec:
            continue
        uid, raw = rec.split("\x1e", 1)
        uid = uid.strip()
        if uid:
            results[uid] = clean_terminal_tail(raw, max_lines=max_lines)
    return results


def get_iterm_session_tail(uid: str, max_lines: int = 45, max_chars: int = 7500) -> Tuple[bool, str]:
    """Fetch cleaned terminal tail for one specific iTerm2 session unique ID."""
    if not uid:
        return False, "missing iterm session uid"
    if not _iterm_running():
        return False, "iTerm2 is not running"
    eff_chars = max(200, min(50000, int(max_chars)))

    script = """
on run argv
    set targetUid to item 1 of argv
    set maxLen to (item 2 of argv) as integer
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
    rc, out, err = _run_cmd(["/usr/bin/osascript", "-e", script, uid, str(eff_chars)], timeout=6.0)
    if rc != 0:
        return False, (err or out or f"osascript exit {rc}").strip()
    if not out.startswith("FOUND\x1e"):
        return False, "session not found in iTerm2"
    raw = out.split("\x1e", 1)[1]
    return True, clean_terminal_tail(raw, max_lines=max_lines)


def _iterm_write_no_newline(uid: str, text: str) -> Tuple[bool, str]:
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
    rc, out, err = _run_cmd(["/usr/bin/osascript", "-e", script, uid, text], timeout=5.0)
    if rc != 0:
        return False, (err or out or f"osascript exit {rc}").strip()
    if out.strip() != "OK":
        return False, "iTerm2 session not found"
    return True, ""


def _iterm_write_ascii_char(uid: str, code: int) -> Tuple[bool, str]:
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
    rc, out, err = _run_cmd(["/usr/bin/osascript", "-e", script, uid], timeout=5.0)
    if rc != 0:
        return False, (err or out or f"osascript exit {rc}").strip()
    if out.strip() != "OK":
        return False, "iTerm2 session not found"
    return True, ""


def send_text_and_enter(session: Dict[str, Any], text: str) -> Tuple[bool, str]:
    """Two-step Raw-Mode safe injection: write text (newline no), wait 0.12s, send CR/Enter."""
    # Collapse multi-line breaks to spaces so TUI Raw Mode doesn't prematurely submit mid-message
    clean_payload = re.sub(r"[\r\n]+", " ", str(text or "")).strip()
    if not clean_payload:
        return False, "空指令内容"

    lock = _get_send_lock(str(session.get("session_key") or session.get("short_id") or "default"))
    tmux_pane = str(session.get("tmux_pane") or "").strip()
    iterm_uid = str(session.get("iterm_session_id") or "").strip()

    with lock:
        if tmux_pane:
            tmux_bin = resolve_tmux_bin()
            if not tmux_bin:
                return False, "未找到 tmux 可执行文件"
            rc1, _, err1 = _run_cmd([tmux_bin, "send-keys", "-t", tmux_pane, "-l", "--", clean_payload], timeout=3.0)
            if rc1 != 0:
                return False, (err1 or f"tmux send-keys exit {rc1}").strip()
            time.sleep(0.12)
            rc2, _, err2 = _run_cmd([tmux_bin, "send-keys", "-t", tmux_pane, "Enter"], timeout=3.0)
            if rc2 != 0:
                return False, (err2 or f"tmux Enter exit {rc2}").strip()
            return True, "ok (tmux)"

        if iterm_uid:
            ok1, msg1 = _iterm_write_no_newline(iterm_uid, clean_payload)
            if not ok1:
                return False, msg1
            time.sleep(0.12)
            ok2, msg2 = _iterm_write_ascii_char(iterm_uid, 13)
            if not ok2:
                return False, msg2
            return True, "ok (iTerm2)"

        return False, "会话缺少可用的 iTerm2 ID 或 tmux 窗格绑定"


def _screen_bottom_is_yn_prompt(tail_text: str) -> bool:
    lines = [ln.strip() for ln in (tail_text or "").splitlines() if ln.strip()]
    bottom = "\n".join(lines[-8:])
    return bool(
        re.search(
            r"(?:\[[yYnN]/[yYnN]\]|\([yYnN]/[yYnN]\)|\byes/no\b|\(y/N\)|\(Y/n\)|\[Y/n\]|\[y/N\])",
            bottom,
        )
    )


def _screen_bottom_is_selector(tail_text: str) -> bool:
    lines = [ln.strip() for ln in (tail_text or "").splitlines() if ln.strip()]
    bottom = "\n".join(lines[-14:])
    return bool(
        re.search(
            r"(?:Esc to cancel|Allow once|Always allow|Do you want to|❯\s*\d*\.?\s*(?:Yes|Allow|Approve)|1\.\s*(?:Yes|Allow))",
            bottom,
            re.IGNORECASE,
        )
    )


def send_approve(session: Dict[str, Any], force_y: bool = False) -> Tuple[bool, str]:
    """Approve confirmation prompt (Enter on interactive selector, or y+Enter on [y/n] prompt)."""
    tmux_pane = str(session.get("tmux_pane") or "").strip()
    iterm_uid = str(session.get("iterm_session_id") or "").strip()
    lock = _get_send_lock(str(session.get("session_key") or session.get("short_id") or "default"))

    tail = capture_tmux_tail(tmux_pane, max_lines=20) if tmux_pane else (get_iterm_session_tail(iterm_uid, max_lines=20)[1] if iterm_uid else "")
    use_y = force_y or (_screen_bottom_is_yn_prompt(tail) and not _screen_bottom_is_selector(tail))

    with lock:
        if tmux_pane:
            tmux_bin = resolve_tmux_bin()
            if not tmux_bin:
                return False, "未找到 tmux"
            if use_y:
                rc1, _, err1 = _run_cmd([tmux_bin, "send-keys", "-t", tmux_pane, "-l", "--", "y"], timeout=3.0)
                if rc1 != 0:
                    return False, err1.strip()
                time.sleep(0.12)
            rc2, _, err2 = _run_cmd([tmux_bin, "send-keys", "-t", tmux_pane, "Enter"], timeout=3.0)
            if rc2 != 0:
                return False, err2.strip()
            return True, "y + Enter (tmux)" if use_y else "Enter (tmux)"

        if iterm_uid:
            if use_y:
                ok1, msg1 = _iterm_write_no_newline(iterm_uid, "y")
                if not ok1:
                    return False, msg1
                time.sleep(0.12)
            ok2, msg2 = _iterm_write_ascii_char(iterm_uid, 13)
            if not ok2:
                return False, msg2
            return True, "y + Enter (iTerm2)" if use_y else "Enter (iTerm2)"

        return False, "会话缺少 iTerm2/tmux 控制句柄"


def send_reject(session: Dict[str, Any], force_n: bool = False) -> Tuple[bool, str]:
    """Reject confirmation prompt safely: Esc on interactive selectors, n+Enter on [y/n] prompts."""
    tmux_pane = str(session.get("tmux_pane") or "").strip()
    iterm_uid = str(session.get("iterm_session_id") or "").strip()
    lock = _get_send_lock(str(session.get("session_key") or session.get("short_id") or "default"))

    tail = capture_tmux_tail(tmux_pane, max_lines=20) if tmux_pane else (get_iterm_session_tail(iterm_uid, max_lines=20)[1] if iterm_uid else "")
    is_selector = _screen_bottom_is_selector(tail) and not _screen_bottom_is_yn_prompt(tail)
    use_esc = is_selector and not force_n

    with lock:
        if tmux_pane:
            tmux_bin = resolve_tmux_bin()
            if not tmux_bin:
                return False, "未找到 tmux"
            if use_esc:
                rc, _, err = _run_cmd([tmux_bin, "send-keys", "-t", tmux_pane, "Escape"], timeout=3.0)
                return (rc == 0), ("Esc 取消审批 (tmux)" if rc == 0 else err.strip())
            rc1, _, err1 = _run_cmd([tmux_bin, "send-keys", "-t", tmux_pane, "-l", "--", "n"], timeout=3.0)
            if rc1 != 0:
                return False, err1.strip()
            time.sleep(0.12)
            rc2, _, err2 = _run_cmd([tmux_bin, "send-keys", "-t", tmux_pane, "Enter"], timeout=3.0)
            return (rc2 == 0), ("n + Enter (tmux)" if rc2 == 0 else err2.strip())

        if iterm_uid:
            if use_esc:
                ok, msg = _iterm_write_ascii_char(iterm_uid, 27)
                return ok, ("Esc 取消审批 (iTerm2)" if ok else msg)
            ok1, msg1 = _iterm_write_no_newline(iterm_uid, "n")
            if not ok1:
                return False, msg1
            time.sleep(0.12)
            ok2, msg2 = _iterm_write_ascii_char(iterm_uid, 13)
            return ok2, ("n + Enter (iTerm2)" if ok2 else msg2)

        return False, "会话缺少 iTerm2/tmux 控制句柄"


def send_interrupt(session: Dict[str, Any], ctrl_c: bool = False) -> Tuple[bool, str]:
    """Send Escape (ASCII 27) or Ctrl+C (ASCII 3) to target session."""
    tmux_pane = str(session.get("tmux_pane") or "").strip()
    iterm_uid = str(session.get("iterm_session_id") or "").strip()
    lock = _get_send_lock(str(session.get("session_key") or session.get("short_id") or "default"))
    code = 3 if ctrl_c else 27
    label = "Ctrl+C" if ctrl_c else "Esc"

    with lock:
        if tmux_pane:
            tmux_bin = resolve_tmux_bin()
            if not tmux_bin:
                return False, "未找到 tmux"
            key = "C-c" if ctrl_c else "Escape"
            rc, _, err = _run_cmd([tmux_bin, "send-keys", "-t", tmux_pane, key], timeout=3.0)
            return (rc == 0), (f"{label} (tmux)" if rc == 0 else err.strip())

        if iterm_uid:
            ok, msg = _iterm_write_ascii_char(iterm_uid, code)
            return ok, (f"{label} (iTerm2)" if ok else msg)

        return False, "会话缺少 iTerm2/tmux 控制句柄"


def launch_new_iterm_agy(cwd: str, initial_prompt: str = "", ready_timeout_sec: float = 20.0) -> Tuple[bool, Dict[str, Any], str]:
    """Open a new iTerm2 tab in `cwd`, start `agy`, wait for prompt readiness, and inject initial prompt."""
    target_dir = os.path.abspath(os.path.expanduser(cwd))
    if not os.path.isdir(target_dir):
        return False, {}, f"目标目录不存在: {target_dir}"

    agy_bin = resolve_agy_bin() or "agy"
    launch_cmd = f"cd {shlex.quote(target_dir)} && {shlex.quote(agy_bin)}"

    script = """
on run argv
    set launchCmd to item 1 of argv
    tell application "iTerm2"
        activate
        if (count of windows) is 0 then
            set newWin to (create window with default profile)
            set s to current session of newWin
        else
            set newTab to (create tab with default profile in current window)
            set s to current session of newTab
        end if
        set sUid to unique ID of s
        set sTty to tty of s
        delay 0.25
        tell s to write text launchCmd newline yes
        return sUid & (ASCII character 30) & sTty
    end tell
end run
"""
    rc, out, err = _run_cmd(["/usr/bin/osascript", "-e", script, launch_cmd], timeout=8.0)
    if rc != 0 or "\x1e" not in out:
        return False, {}, (err or out or f"无法在 iTerm2 新建标签页 (exit {rc})").strip()

    s_uid, s_tty = out.split("\x1e", 1)
    s_uid = s_uid.strip()
    s_tty = normalize_tty(s_tty)

    info: Dict[str, Any] = {
        "iterm_session_id": s_uid,
        "tty": s_tty,
        "cwd": target_dir,
        "session_key": f"iterm:{s_uid}",
    }

    if not initial_prompt.strip():
        return True, info, "已启动新标签页并运行 agy"

    # Poll until agy TUI prompt appears ready
    deadline = time.monotonic() + max(5.0, ready_timeout_sec)
    ready = False
    while time.monotonic() < deadline:
        time.sleep(0.8)
        ok, tail = get_iterm_session_tail(s_uid, max_lines=25, max_chars=4000)
        if not ok:
            continue
        # Look for Antigravity CLI prompt / status bar cues
        lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
        bottom = "\n".join(lines[-8:])
        if (
            any(ln.startswith(">") for ln in lines[-6:])
            or "Ctx:" in bottom
            or "Antigravity" in tail
            or "Gemini" in bottom
            or "Claude" in bottom
        ):
            ready = True
            break

    time.sleep(0.5 if ready else 0.2)
    ok_send, send_msg = send_text_and_enter(info, initial_prompt.strip())
    if not ok_send:
        return False, info, f"agy 标签页已打开，但初始指令发送失败: {send_msg}"
    if not ready:
        return True, info, "已启动并注入初始指令（等待就绪检测超时后尝试发送，建议 /peek 确认画面）"
    return True, info, "已启动新会话并成功下发初始指令"
