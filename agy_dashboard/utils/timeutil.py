"""Shared timestamp parsing and duration formatting helpers."""

from __future__ import annotations

from datetime import datetime, timezone
import re


_MAX_SAFE_UTC_EPOCH = 4_102_444_800  # 2100-01-01T00:00:00Z
_ISO_FRAC_RE = re.compile(r"\.(\d+)(?=(?:Z|[+-]\d{2}:?\d{2})?$)")


def parse_iso_utc(ts: str) -> int:
    """Convert strict ISO-8601 timestamp string to UTC epoch seconds (0 on failure or out-of-range)."""
    ns = parse_iso_utc_ns(ts)
    if ns <= 0:
        return 0
    return ns // 1_000_000_000


def parse_iso_utc_ms(ts: str) -> int:
    """Convert strict ISO-8601 timestamp string to UTC epoch milliseconds (0 on failure or out-of-range)."""
    ns = parse_iso_utc_ns(ts)
    if ns <= 0:
        return 0
    return (ns + 500_000) // 1_000_000


def parse_iso_utc_ns(ts: str) -> int:
    """Convert strict ISO-8601 timestamp string to exact UTC epoch nanoseconds across Python 3.9+."""
    if not ts or not isinstance(ts, str):
        return 0
    try:
        s = ts.strip()
        m_frac = _ISO_FRAC_RE.search(s)
        if m_frac:
            frac_ns = int((m_frac.group(1)[:9]).ljust(9, "0"))
            s_base = s[: m_frac.start()] + s[m_frac.end() :]
        else:
            frac_ns = 0
            s_base = s
        if s_base.endswith("Z") or s_base.endswith("z"):
            dt = datetime.fromisoformat(s_base[:-1] + "+00:00")
        else:
            dt = datetime.fromisoformat(s_base)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        epoch_start = datetime(1970, 1, 1, tzinfo=timezone.utc)
        delta = dt_utc.replace(microsecond=0) - epoch_start
        whole_sec = delta.days * 86400 + delta.seconds
        if whole_sec < 0 or whole_sec > _MAX_SAFE_UTC_EPOCH:
            return 0
        ns = whole_sec * 1_000_000_000 + frac_ns
        return ns if 0 <= ns <= _MAX_SAFE_UTC_EPOCH * 1_000_000_000 else 0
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
