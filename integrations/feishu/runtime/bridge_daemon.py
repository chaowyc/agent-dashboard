#!/usr/bin/env python3
"""Entrypoint for the agy-feishu-bridge LaunchAgent daemon."""

from __future__ import annotations

import fcntl
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

# Set NO_PROXY / no_proxy BEFORE importing any HTTP/WebSocket modules
from bridge_lib.env_config import RUN_DIR, apply_proxy_bypass, ensure_directories  # noqa: E402

apply_proxy_bypass()
ensure_directories()

from bridge_lib.daemon import run_daemon  # noqa: E402


def _acquire_single_instance_lock() -> object:
    lock_path = os.path.join(RUN_DIR, "bridge.lock")
    f = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.stderr.write("[agy-feishu] Another bridge_daemon instance is already running.\n")
        sys.stderr.flush()
        raise SystemExit(1)
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


def main() -> int:
    _lock_handle = _acquire_single_instance_lock()
    try:
        return run_daemon()
    finally:
        try:
            _lock_handle.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
