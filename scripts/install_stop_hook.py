#!/usr/bin/env python3
"""Inspect or safely register the AGY Dashboard Stop hook in `~/.gemini/config/hooks.json`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any


HOOK_NAME = "agy-dashboard-review"


def build_hook_entry(hook_script_path: str, python_bin: str = "/usr/bin/python3") -> dict[str, Any]:
    return {
        "enabled": True,
        "Stop": [
            {
                "type": "command",
                "command": f"{python_bin} {hook_script_path}",
                "timeout": 5,
            }
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install or inspect the Antigravity Stop hook for AGY Dashboard Conversation Review."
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
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    hook_script = os.path.join(script_dir, "agy_stop_review_hook.py")
    py_bin = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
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
        existing[HOOK_NAME] = build_hook_entry(hook_script, python_bin=py_bin)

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

    os.makedirs(os.path.dirname(target), exist_ok=True)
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
