"""Safe subprocess execution with isolated process groups and timeout cleanup."""

from __future__ import annotations

import os
import signal
import subprocess
from typing import Any, Mapping


def run_cmd_pg(
    argv: list[str],
    timeout: float = 5.0,
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    text: bool = True,
    timeout_label: str = "command timed out",
) -> tuple[int, Any, Any]:
    """Run ``argv`` in its own session/process group, killing the entire group on timeout."""
    proc: subprocess.Popen[Any] | None = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=os.fspath(cwd) if cwd is not None else None,
            text=text,
            env=dict(env) if env is not None else None,
            start_new_session=True,
        )
        out, err = proc.communicate(timeout=timeout)
        empty = "" if text else b""
        return int(proc.returncode or 0), out or empty, err or empty
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.communicate(timeout=1.0)
            except Exception:
                pass
        msg = f"{timeout_label} after {timeout:.1f}s"
        return (
            124,
            "" if text else b"",
            msg if text else msg.encode("utf-8", errors="replace"),
        )
    except OSError as exc:
        msg = str(exc)
        return (
            127,
            "" if text else b"",
            msg if text else msg.encode("utf-8", errors="replace"),
        )
