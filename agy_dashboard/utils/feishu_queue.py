"""Shared atomic Feishu notification queue writer and wake-socket trigger."""

from __future__ import annotations

import json
import os
import socket
from typing import Any, Callable

from .redact import redact_all_text


def enqueue_feishu_notice(
    *,
    queue_dir: str,
    wake_sock: str,
    kind: str,
    severity: str,
    title: str,
    summary: str,
    details: dict[str, Any],
    dedupe_key: str,
    now_sec: int,
    ts_ms: int,
    seq: int,
    max_summary_len: int = 400,
    max_dedupe_len: int = 120,
    max_detail_len: int = 180,
    special_detail_limits: dict[str, int] | None = None,
    redact_fn: Callable[[str], str] = redact_all_text,
    socket_cls: Any = socket.socket,
) -> bool:
    """Atomically write `notify_*.json` and send a non-blocking UDP/DGRAM wake ping."""
    if not queue_dir:
        return False
    parent = os.path.dirname(queue_dir.rstrip(os.sep))
    if parent and not os.path.isdir(parent) and not os.path.isdir(queue_dir):
        return False
    try:
        os.makedirs(queue_dir, exist_ok=True)
    except OSError:
        return False

    safe_details: dict[str, Any] = {}
    limits = special_detail_limits or {}
    for k, v in (details or {}).items():
        key_s = str(k)
        limit = int(limits.get(key_s, max_detail_len))
        if isinstance(v, str):
            safe_details[key_s] = redact_fn(v)[:limit]
        elif isinstance(v, (int, float, bool)) or v is None:
            safe_details[key_s] = v
        else:
            safe_details[key_s] = redact_fn(str(v))[:limit]

    payload = {
        "schema": "agy_system_notice_v1",
        "ts": int(now_sec),
        "source": "agy-dashboard",
        "kind": redact_fn(kind)[:80],
        "severity": severity if severity in ("info", "warning", "error") else "info",
        "title": redact_fn(title)[:140],
        "summary": redact_fn(summary)[:max_summary_len],
        "details": safe_details,
        "dedupe_key": redact_fn(dedupe_key)[:max_dedupe_len],
    }
    pid = os.getpid()
    tmp_path = os.path.join(queue_dir, f".tmp_notify_{ts_ms}_{pid}_{seq}.json")
    dst_path = os.path.join(queue_dir, f"notify_{ts_ms}_{pid}_{seq}.json")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp_path, dst_path)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False

    if wake_sock and os.path.exists(wake_sock):
        sock = socket_cls(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.setblocking(False)
            sock.sendto(b"1", wake_sock)
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass
    return True
