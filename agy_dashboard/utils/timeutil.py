"""Shared timestamp parsing and duration formatting helpers."""

from __future__ import annotations

from datetime import datetime, timezone


_MAX_SAFE_UTC_EPOCH = 4_102_444_800  # 2100-01-01T00:00:00Z


def parse_iso_utc(ts: str) -> int:
    """Convert strict ISO-8601 timestamp string to UTC epoch seconds (0 on failure or out-of-range)."""
    if not ts:
        return 0
    try:
        if ts.endswith("Z"):
            dt = datetime.fromisoformat(ts[:-1] + "+00:00")
        else:
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        ep = int(dt.timestamp())
        return ep if 0 <= ep <= _MAX_SAFE_UTC_EPOCH else 0
    except Exception:
        return 0


def parse_iso_utc_ms(ts: str) -> int:
    """Convert strict ISO-8601 timestamp string to UTC epoch milliseconds (0 on failure or out-of-range)."""
    if not ts:
        return 0
    try:
        if ts.endswith("Z"):
            dt = datetime.fromisoformat(ts[:-1] + "+00:00")
        else:
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        ms = round(dt.timestamp() * 1000)
        return int(ms) if 0 <= ms <= _MAX_SAFE_UTC_EPOCH * 1000 else 0
    except Exception:
        return 0


def parse_iso_epoch(ts: str) -> int:
    """Convert ISO-8601 or space-separated SQLite timestamp string to UTC epoch seconds."""
    if not ts:
        return 0
    ep = parse_iso_utc(ts)
    if ep:
        return ep
    try:
        dt = datetime.fromisoformat(ts.strip().replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def parse_etime_seconds(etime: str) -> int:
    """Parse macOS/POSIX `ps -o etime` (`[[dd-]hh:]mm:ss`) into seconds."""
    s = (etime or "").strip()
    if not s:
        return 0
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = int(d_part)
        except ValueError:
            days = 0
    parts = s.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 3:
        return days * 86400 + nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return days * 86400 + nums[0] * 60 + nums[1]
    return 0


def format_dur_compact(sec: int) -> str:
    """Format duration seconds as compact label (`45s`, `12m`, `3h05m`, `2d4h`)."""
    s = max(0, int(sec or 0))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    h = s // 3600
    m = (s % 3600) // 60
    if h >= 24:
        return f"{h // 24}d{h % 24}h"
    return f"{h}h{m:02d}m" if m > 0 else f"{h}h"
