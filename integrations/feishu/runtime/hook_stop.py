#!/usr/bin/env python3
"""Lightweight non-blocking Antigravity `Stop` hook for agy-feishu-bridge.

Strict safety guarantees:
- Reads stdin non-blockingly (`select` <= 0.15s) so it never hangs pipes.
- Uses zero network blocking and zero external LLM calls (0 extra tokens).
- Writes atomic queue event + non-blocking AF_UNIX DGRAM wake ping (< 20ms total).
- Always prints `{}` to stdout and exits 0.
"""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Dict, List

BRIDGE_DIR = os.path.expanduser("~/.gemini/feishu_bridge")
QUEUE_DIR = os.path.join(BRIDGE_DIR, "queue")
WAKE_SOCK_PATH = os.path.join(BRIDGE_DIR, "run", "wake.sock")
MAX_TAIL_BYTES = 262144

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


def _read_stdin_nonblocking(timeout_sec: float = 0.15) -> Dict[str, Any]:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        fd = sys.stdin.fileno()
        os.set_blocking(fd, False)
    except Exception:
        return {}

    chunks: List[bytes] = []
    cur_timeout = min(0.15, max(0.02, float(timeout_sec)))
    while True:
        try:
            ready, _, _ = select.select([fd], [], [], cur_timeout)
        except Exception:
            break
        if not ready:
            break
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            break
        except Exception:
            break
        if not data:
            break
        chunks.append(data)
        try:
            parsed = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            cur_timeout = 0.03

    if not chunks:
        return {}
    try:
        parsed = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _redact(text: str) -> str:
    if not text:
        return ""
    out = _SECRET_QUERY_RE.sub(r"\1[REDACTED]", text)
    out = _URL_TOKEN_RE.sub(r"\1[REDACTED]", out)
    out = _SECRET_ENV_RE.sub(r"\1=[REDACTED]", out)
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _clip(text: str, limit: int) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


def _clean_intent(raw: str) -> str:
    if not raw:
        return ""
    m = re.findall(r"<USER_REQUEST>\s*(.*?)\s*(?:</USER_REQUEST>|$)", raw, flags=re.DOTALL)
    txt = m[-1].strip() if m else re.sub(r"<[^>]+>.*?</[^>]+>", " ", raw, flags=re.DOTALL).strip()
    txt = _redact(" ".join(ln.strip() for ln in txt.splitlines() if ln.strip()))
    return _clip(txt, 150)


def _extract_outcome(raw: str) -> str:
    if not raw:
        return ""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", raw.strip()) if p.strip()]
    if not paragraphs:
        return ""
    first = paragraphs[0]
    if len(first) < 80 and len(paragraphs) > 1:
        first = first + "\n" + paragraphs[1]
    return _clip(_redact(first), 350)


def _decode_arg(val: Any) -> Any:
    if isinstance(val, str) and len(val) >= 2 and val[0] in ('"', "[", "{") and val[-1] in ('"', "]", "}"):
        try:
            return json.loads(val)
        except Exception:
            if val[0] == '"' and val[-1] == '"':
                return val[1:-1]
    return val


def _resolve_tty_fast() -> str:
    tmux_pane = os.environ.get("TMUX_PANE", "")
    if tmux_pane:
        tmux_bin = shutil.which("tmux") or (
            "/opt/homebrew/bin/tmux" if os.path.exists("/opt/homebrew/bin/tmux") else "/usr/local/bin/tmux"
        )
        if tmux_bin and os.path.exists(tmux_bin):
            try:
                out = (
                    subprocess.check_output(
                        [tmux_bin, "display-message", "-t", tmux_pane, "-p", "#{pane_tty}"],
                        stdin=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=0.15,
                    )
                    .decode("utf-8", errors="replace")
                    .strip()
                )
                if out.startswith("/dev/"):
                    return out
            except Exception:
                pass

    pid = os.getpid()
    for _ in range(8):
        if pid <= 1:
            break
        try:
            out = (
                subprocess.check_output(
                    ["/bin/ps", "-o", "ppid=,tty=", "-p", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=0.15,
                )
                .decode("utf-8", errors="replace")
                .strip()
            )
        except Exception:
            break
        parts = out.split()
        if len(parts) < 2:
            break
        ppid_s, tty_s = parts[0], parts[1]
        if tty_s and tty_s not in ("??", "-"):
            if tty_s.startswith("/dev/"):
                return tty_s
            if tty_s.startswith("tty"):
                return "/dev/" + tty_s
            return "/dev/tty" + tty_s
        try:
            pid = int(ppid_s)
        except ValueError:
            break
    return ""


def _tail_transcript(transcript_path: str, last_user_input: str) -> Dict[str, Any]:
    intent = _clean_intent(last_user_input)
    actions_summary = ""
    outcome = ""
    end_step = 0

    if not transcript_path or not os.path.isfile(transcript_path):
        return {
            "intent": intent,
            "actions_summary": actions_summary,
            "outcome": outcome,
            "end_step_index": end_step,
        }

    try:
        sz = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as f:
            if sz > MAX_TAIL_BYTES:
                f.seek(sz - MAX_TAIL_BYTES)
                f.readline()
            chunk = f.read()
    except OSError:
        return {
            "intent": intent,
            "actions_summary": actions_summary,
            "outcome": outcome,
            "end_step_index": end_step,
        }

    events: List[Dict[str, Any]] = []
    for raw_ln in chunk.splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                events.append(obj)
        except Exception:
            continue

    if not events:
        return {
            "intent": intent,
            "actions_summary": actions_summary,
            "outcome": outcome,
            "end_step_index": end_step,
        }

    start_idx = 0
    for idx in range(len(events) - 1, -1, -1):
        if events[idx].get("type") == "USER_INPUT":
            start_idx = idx
            break
    turn_events = events[start_idx:]

    tool_counts: Dict[str, int] = {}
    edited_files: List[str] = []
    cmd_count = 0
    final_msg = ""

    for ev in turn_events:
        end_step = max(end_step, int(ev.get("step_index") or 0))
        tp = ev.get("type")
        if tp == "USER_INPUT":
            t_intent = _clean_intent(str(ev.get("content") or ""))
            if t_intent:
                intent = t_intent
        elif tp == "PLANNER_RESPONSE":
            tcs = ev.get("tool_calls") or []
            for tc in tcs if isinstance(tcs, list) else []:
                if not isinstance(tc, dict):
                    continue
                nm = str(tc.get("name") or "").strip()
                if not nm:
                    continue
                tool_counts[nm] = tool_counts.get(nm, 0) + 1
                raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                args = {k: _decode_arg(v) for k, v in raw_args.items()}
                if nm in ("edit_file", "multi_edit_file", "replace_file_content", "write_file", "write_to_file", "create_file"):
                    p = os.path.basename(_redact(str(args.get("Path") or args.get("TargetFile") or "").strip()))
                    if p and p not in edited_files:
                        edited_files.append(p)
                elif nm in ("run_command", "run_shell"):
                    cmd_count += 1
            content = str(ev.get("content") or "").strip()
            if content and not tcs:
                final_msg = _extract_outcome(content)

    total_calls = sum(tool_counts.values())
    parts: List[str] = []
    if total_calls > 0:
        parts.append(f"{total_calls} 次工具调用")
    if edited_files:
        shown = ", ".join(edited_files[:4]) + ("…" if len(edited_files) > 4 else "")
        parts.append(f"涉及文件: {shown}")
    if cmd_count > 0:
        parts.append(f"{cmd_count} 条终端命令")
    actions_summary = " / ".join(parts)

    return {
        "intent": intent,
        "actions_summary": actions_summary,
        "outcome": final_msg,
        "end_step_index": end_step,
    }


def _emit_async_event(payload: Dict[str, Any]) -> None:
    if payload.get("fullyIdle") is False or payload.get("fully_idle") is False:
        return

    workspaces = payload.get("workspacePaths") or []
    cwd = _redact(str(payload.get("cwd") or (workspaces[0] if workspaces else "") or "").strip())
    project = os.path.basename(cwd.rstrip("/")) or cwd
    cid = str(
        payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("session_id")
        or ""
    ).strip()
    tp = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
    reason = str(payload.get("terminationReason") or payload.get("termination_reason") or "model_stop").strip()
    last_input = str(payload.get("lastUserInput") or payload.get("last_user_input") or "")

    summary = _tail_transcript(tp, last_input)
    event_obj = {
        "ts": int(time.time()),
        "conversation_id": cid,
        "cwd": cwd,
        "project": project,
        "termination_reason": reason,
        "ppid": os.getppid(),
        "tty": _resolve_tty_fast(),
        "iterm_session_id": os.environ.get("ITERM_SESSION_ID", ""),
        "tmux_pane": os.environ.get("TMUX_PANE", ""),
        "intent": summary["intent"],
        "actions_summary": summary["actions_summary"],
        "outcome": summary["outcome"],
        "end_step_index": summary["end_step_index"],
    }

    os.makedirs(QUEUE_DIR, exist_ok=True)
    ts_ms = int(time.time() * 1000)
    tmp_path = os.path.join(QUEUE_DIR, f".tmp_{ts_ms}_{os.getpid()}.json")
    dst_path = os.path.join(QUEUE_DIR, f"stop_{ts_ms}_{os.getpid()}.json")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(event_obj, f, ensure_ascii=False)
    os.replace(tmp_path, dst_path)

    # Send non-blocking 1-byte AF_UNIX DGRAM wake signal to running bridge daemon
    if os.path.exists(WAKE_SOCK_PATH):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.setblocking(False)
            sock.sendto(b"1", WAKE_SOCK_PATH)
        except Exception:
            pass
        finally:
            try:
                sock.close()
            except Exception:
                pass


def main() -> int:
    try:
        payload = _read_stdin_nonblocking(0.15)
        if payload:
            _emit_async_event(payload)
    except Exception:
        pass
    finally:
        try:
            sys.stdout.write("{}\n")
            sys.stdout.flush()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
