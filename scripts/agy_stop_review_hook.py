#!/usr/bin/env python3
"""Lightweight non-blocking Antigravity `Stop` hook for AGY Dashboard Conversation Review.

Contract guarantees:
- Always writes `{}` to stdout and exits 0 (never blocks or fails `agy`).
- Skips intermediate emissions when `fullyIdle` / `fully_idle` is explicitly `false`.
- Tail-parses the latest turn from `transcriptPath` (<=512KB from EOF) without
  scanning huge files and POSTs metadata + redacted turn summary to localhost.
- Ignores connection errors if the dashboard daemon is offline (timeout <= 1.2s).
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from typing import Any


def _resolve_default_endpoint() -> str:
    env_url = (os.environ.get("AGY_DASHBOARD_URL") or "").strip().rstrip("/")
    if env_url:
        return env_url if env_url.endswith("/api/review/hook") else f"{env_url}/api/review/hook"
    raw_port = (os.environ.get("AGY_DASHBOARD_PORT") or "").strip()
    port = int(raw_port) if raw_port.isdigit() and 1 <= int(raw_port) <= 65535 else 8795
    return f"http://127.0.0.1:{port}/api/review/hook"


DEFAULT_ENDPOINT = _resolve_default_endpoint()
_MAX_TAIL_BYTES = 512 * 1024

_SECRET_QUERY_RE = re.compile(
    r"([?&](?:api[_-]?key|key|token|access[_-]?key|secret|ticket)=)[^&\s\"']+",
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
    re.compile(
        r"\b[A-Za-z0-9_]*(?:api[_-]?key|token|secret|pass|password|auth|cred)[A-Za-z0-9_]*\s*[:=]\s*['\"]?[A-Za-z0-9._~+/-]{8,}['\"]?",
        re.IGNORECASE,
    ),
)


def _redact(text: str) -> str:
    if not text:
        return ""
    out = _SECRET_QUERY_RE.sub(r"\1[REDACTED]", text)
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _clean_intent(raw: str) -> str:
    if not raw:
        return ""
    m = re.findall(r"<USER_REQUEST>\s*(.*?)\s*(?:</USER_REQUEST>|$)", raw, flags=re.DOTALL)
    txt = m[-1].strip() if m else re.sub(r"<[^>]+>.*?</[^>]+>", " ", raw, flags=re.DOTALL).strip()
    txt = _redact(" ".join(ln.strip() for ln in txt.splitlines() if ln.strip()))
    return _clip(txt, 150)


def _decode_arg(val: Any) -> Any:
    if isinstance(val, str) and len(val) >= 2 and val[0] in ('"', "[", "{") and val[-1] in ('"', "]", "}"):
        try:
            return json.loads(val)
        except Exception:
            if val[0] == '"' and val[-1] == '"':
                return val[1:-1]
    return val


def _tail_latest_turn(transcript_path: str, last_user_input: str) -> dict[str, Any] | None:
    if not transcript_path or not os.path.isfile(transcript_path):
        return None
    try:
        sz = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as f:
            if sz > _MAX_TAIL_BYTES:
                f.seek(sz - _MAX_TAIL_BYTES)
                f.readline()  # discard partial first line
            chunk = f.read()
    except OSError:
        return None

    events: list[dict[str, Any]] = []
    for raw_line in chunk.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                events.append(obj)
        except Exception:
            continue

    if not events:
        return None

    start_idx = 0
    for idx in range(len(events) - 1, -1, -1):
        if events[idx].get("type") == "USER_INPUT":
            start_idx = idx
            break
    turn_events = events[start_idx:]

    intent = ""
    in_tok = cache_tok = out_tok = 0
    tool_counts: dict[str, int] = {}
    files_edited: list[str] = []
    files_written: list[str] = []
    commands: list[dict[str, str]] = []
    final_msg = ""
    start_step = int(turn_events[0].get("step_index") or 0)
    end_step = start_step

    for ev in turn_events:
        end_step = max(end_step, int(ev.get("step_index") or 0))
        tp = ev.get("type")
        if tp == "USER_INPUT":
            intent = _clean_intent(str(ev.get("content") or ""))
        in_tok += int(ev.get("input_tokens") or 0)
        cache_tok += int(ev.get("cache_read_tokens") or 0)
        out_tok += int(ev.get("output_tokens") or 0)
        if tp == "PLANNER_RESPONSE":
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
                if nm in ("edit_file", "multi_edit_file", "replace_file_content"):
                    p = _redact(str(args.get("Path") or args.get("TargetFile") or "").strip())
                    if p and p not in files_edited:
                        files_edited.append(p)
                elif nm in ("write_file", "write_to_file", "create_file"):
                    p = _redact(str(args.get("Path") or args.get("TargetFile") or "").strip())
                    if p and p not in files_written:
                        files_written.append(p)
                elif nm in ("run_command", "run_shell"):
                    cmd = _clip(_redact(" ".join(str(args.get("CommandLine") or "").splitlines())), 140)
                    if cmd:
                        commands.append(
                            {
                                "cmd": cmd,
                                "summary": _clip(_redact(str(args.get("toolSummary") or "")), 60),
                            }
                        )
            content = str(ev.get("content") or "").strip()
            if content and not tcs:
                final_msg = _clip(_redact(content), 400)

    if not intent and last_user_input:
        intent = _clean_intent(last_user_input)

    return {
        "start_step_index": start_step,
        "end_step_index": end_step,
        "intent": intent,
        "in_tokens": in_tok,
        "cache_tokens": cache_tok,
        "out_tokens": out_tok,
        "assistant_message": final_msg,
        "actions": {
            "total_tool_calls": sum(tool_counts.values()),
            "tool_counts": tool_counts,
            "files_edited": files_edited[:20],
            "files_written": files_written[:20],
            "commands": commands[:15],
        },
    }


def process_hook_payload(payload: dict[str, Any], endpoint: str | None = None, timeout: float = 1.2) -> bool:
    """Process stdin payload dict and POST non-blockingly to local dashboard."""
    if payload.get("fullyIdle") is False or payload.get("fully_idle") is False:
        return False

    tp = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
    last_input = str(payload.get("lastUserInput") or payload.get("last_user_input") or "")
    tail = _tail_latest_turn(tp, last_input)

    out_body: dict[str, Any] = {
        "conversationId": str(
            payload.get("conversationId")
            or payload.get("conversation_id")
            or payload.get("session_id")
            or ""
        ).strip(),
        "rootConversationId": str(payload.get("rootConversationId") or "").strip(),
        "cwd": _redact(str(payload.get("cwd") or "").strip()),
        "workspacePaths": [
            _redact(str(p))
            for p in (payload.get("workspacePaths") or [])
            if p
        ],
        "transcriptPath": tp,
        "modelName": str(payload.get("modelName") or payload.get("model") or "").strip(),
        "lastUserInput": _clip(_redact(last_input), 500),
        "terminationReason": str(
            payload.get("terminationReason")
            or payload.get("termination_reason")
            or "NO_TOOL_CALL"
        ).strip(),
        "error": _clip(_redact(str(payload.get("error") or "")), 300),
        "fullyIdle": True,
        "hookEventName": str(payload.get("hookEventName") or "Stop"),
    }
    if tail is not None:
        out_body["turn_summary"] = tail

    if not out_body["conversationId"]:
        return False

    base_env = (os.environ.get("AGY_DASHBOARD_URL") or "").strip().rstrip("/")
    url = (
        endpoint
        or os.environ.get("AGY_DASHBOARD_REVIEW_URL")
        or (f"{base_env}/api/review/hook" if base_env else "")
        or DEFAULT_ENDPOINT
    ).strip()
    data = json.dumps(out_body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except Exception:
        return False


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            process_hook_payload(payload)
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
