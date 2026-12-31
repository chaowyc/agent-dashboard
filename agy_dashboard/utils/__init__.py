"""Shared low-level utilities for process execution, caches, time, redaction, and Feishu queue."""

from __future__ import annotations

import os

from .cacheutil import MISSING, lru_get, lru_set
from .feishu_queue import enqueue_feishu_notice
from .procutil import run_cmd_pg
from .redact import redact_all_text, redact_secret_text, redact_secrets
from .timeutil import (
    format_dur_compact,
    parse_etime_seconds,
    parse_iso_epoch,
    parse_iso_utc,
    parse_iso_utc_ms,
    parse_iso_utc_ns,
)


def ensure_private_dir(path: str) -> str:
    """Create ``path`` if missing and enforce owner-only ``0o700`` permissions."""
    if not path:
        return path
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def enforce_private_file_perms(path: str) -> None:
    """Enforce ``0o600`` on ``path`` as well as SQLite ``-wal`` / ``-shm`` companions if present."""
    if not path:
        return
    for candidate in (path, f"{path}-wal", f"{path}-shm"):
        if os.path.isfile(candidate) and not os.path.islink(candidate):
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass


def resolve_default_data_dir() -> str:
    """Resolve mutable runtime `.data` directory for both git checkouts and pip/uv/pipx installs."""
    env_dir = (os.environ.get("AGY_DASHBOARD_DATA_DIR") or "").strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    pkg_parent = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parts = set(pkg_parent.split(os.sep))
    if "site-packages" in parts or "dist-packages" in parts:
        xdg_data = (os.environ.get("XDG_DATA_HOME") or "").strip()
        base = os.path.expanduser(xdg_data) if xdg_data else os.path.expanduser("~/.local/share")
        return os.path.abspath(os.path.join(base, "agy-dashboard"))
    return os.path.join(pkg_parent, ".data")


__all__ = [
    "MISSING",
    "enforce_private_file_perms",
    "enqueue_feishu_notice",
    "ensure_private_dir",
    "format_dur_compact",
    "lru_get",
    "lru_set",
    "parse_etime_seconds",
    "parse_iso_epoch",
    "parse_iso_utc",
    "parse_iso_utc_ms",
    "parse_iso_utc_ns",
    "redact_all_text",
    "redact_secret_text",
    "redact_secrets",
    "resolve_default_data_dir",
    "run_cmd_pg",
]
