#!/usr/bin/env python3
"""Packaged Antigravity `Stop` hook runner & installer (`python -m agy_dashboard.hooks`).

Works identically whether `agy-dashboard` is run from a git checkout or installed
from a wheel (`pip` / `uv tool` / `pipx`) without a repository `scripts/` folder.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from typing import Any

from .utils.redact import redact_all_text


HOOK_NAME = "agy-dashboard-review"
_MAX_TAIL_BYTES = 512 * 1024


def resolve_default_hook_endpoint() -> str:
    env_url = (os.environ.get("AGY_DASHBOARD_URL") or "").strip().rstrip("/")
    if env_url:
        if env_url.endswith("/api/review/hook"):
            return env_url
        return f"{env_url}/api/review/hook"
    raw_port = (os.environ.get("AGY_DASHBOARD_PORT") or "").strip()
    port = int(raw_port) if raw_port.isdigit() and 1 <= int(raw_port) <= 65535 else 8795
    return f"http://127.0.0.1:{port}/api/review/hook"


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _clean_intent(raw: str) -> str:
    if not raw:
        return ""
    m = re.findall(r"<USER_REQUEST>\s*(.*?)\s*(?:</USER_REQUEST>|$)", raw, flags=re.DOTALL)
    txt = m[-1].strip() if m else re.sub(r"<[^>]+>.*?</[^>]+>", " ", raw, flags=re.DOTALL).strip()
    txt = redact_all_text(" ".join(ln.strip() for ln in txt.splitlines() if ln.strip()))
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
                f.readline()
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
                    p = redact_all_text(str(args.get("Path") or args.get("TargetFile") or "").strip())
                    if p and p not in files_edited:
                        files_edited.append(p)
                elif nm in ("write_file", "write_to_file", "create_file"):
                    p = redact_all_text(str(args.get("Path") or args.get("TargetFile") or "").strip())
                    if p and p not in files_written:
                        files_written.append(p)
                elif nm in ("run_command", "run_shell"):
                    cmd = _clip(redact_all_text(" ".join(str(args.get("CommandLine") or "").splitlines())), 140)
                    if cmd:
                        commands.append(
                            {
                                "cmd": cmd,
                                "summary": _clip(redact_all_text(str(args.get("toolSummary") or "")), 60),
                            }
                        )
            content = str(ev.get("content") or "").strip()
            if content and not tcs:
                final_msg = _clip(redact_all_text(content), 400)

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
        "cwd": redact_all_text(str(payload.get("cwd") or "").strip()),
        "workspacePaths": [redact_all_text(str(p)) for p in (payload.get("workspacePaths") or []) if p],
        "transcriptPath": tp,
        "terminationReason": str(
            payload.get("terminationReason")
            or payload.get("termination_reason")
            or payload.get("stop_reason")
            or "completed"
        ).strip(),
        "fullyIdle": True,
        "latestTurn": tail,
    }
    if not out_body["conversationId"] and not tp:
        return False

    target_url = endpoint or resolve_default_hook_endpoint()
    data = json.dumps(out_body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp.read(256)
        return True
    except Exception:
        return False


def run_stop_hook_stdin() -> int:
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            process_hook_payload(payload)
    except Exception:
        pass
    sys.stdout.write("{}\n")
    sys.stdout.flush()
    return 0


def resolve_hook_commands(repo_root: str | None = None) -> tuple[str, str, str]:
    """Return `(hook_command, installer_command, hook_script_or_module_label)`."""
    root = repo_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    repo_hook = os.path.join(root, "scripts", "agy_stop_review_hook.py")
    repo_installer = os.path.join(root, "scripts", "install_stop_hook.py")
    if os.path.isfile(repo_hook) and os.path.isfile(repo_installer):
        py_bin = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
        return (
            f"{py_bin} {repo_hook}",
            f"{py_bin} {repo_installer} --apply",
            repo_hook,
        )
    py_bin = sys.executable or "/usr/bin/python3"
    return (
        f"{py_bin} -m agy_dashboard.hooks --run-stop-hook",
        f"{py_bin} -m agy_dashboard.hooks --apply",
        f"{py_bin} -m agy_dashboard.hooks --run-stop-hook",
    )


def build_hook_entry(command: str) -> dict[str, Any]:
    return {
        "enabled": True,
        "Stop": [
            {
                "type": "command",
                "command": command,
                "timeout": 5,
            }
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install, inspect, or execute the Antigravity Stop hook for AGY Dashboard Conversation Review."
    )
    parser.add_argument(
        "--run-stop-hook",
        action="store_true",
        help="Execute non-blocking Stop hook reading payload JSON from stdin (always prints `{}` and exits 0).",
    )
    parser.add_argument(
        "--hooks-file",
        "--hooks-path",
        dest="hooks_file",
        default=os.path.expanduser("~/.gemini/config/hooks.json"),
        help="Target Antigravity hooks.json path (default: ~/.gemini/config/hooks.json)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write/merge entry into hooks.json (preserves existing hooks).",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove agy-dashboard-review entry from hooks.json.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resulting JSON without writing to disk.",
    )
    args = parser.parse_args(argv)

    if args.run_stop_hook:
        return run_stop_hook_stdin()

    hook_cmd, _, _ = resolve_hook_commands()
    target = os.path.expanduser(args.hooks_file)

    existing: dict[str, Any] = {}
    if os.path.isfile(target):
        with open(target, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise RuntimeError(f"Expected JSON object in {target}")
        existing = loaded

    if args.uninstall:
        existing.pop(HOOK_NAME, None)
    else:
        existing[HOOK_NAME] = build_hook_entry(hook_cmd)

    rendered = json.dumps(existing, ensure_ascii=False, indent=2) + "\n"
    if args.dry_run or (not args.apply and not args.uninstall):
        print(f"# Target: {target}")
        singular = os.path.join(os.path.dirname(target), "hook.json")
        if os.path.exists(singular) and not os.path.exists(target):
            print(f"# Note: {singular} (singular) exists, whereas Antigravity reads hooks.json (plural).")
        print(rendered, end="")
        if not args.apply and not args.uninstall:
            print(f"\n# Run with `--apply` to write {target}")
        return 0

    parent_dir = os.path.dirname(target)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path = f"{target}.tmp.{os.getpid()}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rendered)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    print(f"Updated {target} ({'removed' if args.uninstall else 'registered'} '{HOOK_NAME}').")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
