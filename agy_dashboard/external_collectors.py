"""Incremental telemetry collectors for local Codex (~/.codex) and DeepSeek Harness (~/.dsh)."""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows compatibility guard
    fcntl = None  # type: ignore[assignment]
import glob
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any

from .activity import external_activity
from .codex_activity import probe_codex, read_codex_rate_limits_rpc
from .utils import (
    lru_get,
    lru_set,
    parse_iso_utc as _parse_iso_epoch,
    parse_iso_utc_ms as _parse_iso_epoch_ms,
    parse_iso_utc_ns as _parse_iso_epoch_ns,
    redact_all_text,
    redact_secret_text,
    run_cmd_pg,
)


USD_TO_HKD_RATE = 7.78
_BEIJING_TZ = timezone(timedelta(hours=8))

_UUID_SUFFIX_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$"
)
_XML_BLOCK_RE = re.compile(r"<[^>]+>.*?</[^>]+>", re.DOTALL)


def sanitize_preview(text: str, limit: int = 120) -> str:
    """Strip wrapper tags and redact API keys / bearer tokens before UI display."""
    if not text:
        return ""
    s = _XML_BLOCK_RE.sub("", text).strip()
    if not s:
        s = text.strip()
    s = redact_secret_text(s)
    first_line = next((ln.strip() for ln in s.splitlines() if ln.strip()), "")
    if len(first_line) > limit:
        return first_line[: limit - 1] + "…"
    return first_line


_CODEX_CACHE_VERSION = 10
_DSH_CACHE_VERSION = 6
_EXT_CACHE_MAX_ENTRIES = 4096
_SHELL_OP_CHARS = frozenset(";&|()<>")
_SHELL_MULTI_OPS = (
    "<<-",
    "&>>",
    "&&",
    "||",
    ";;",
    "|&",
    ">>",
    "<<",
    ">&",
    "<&",
    "<>",
    ">|",
    "&>",
)
_SHELL_CTRL_OPS = frozenset({";", ";;", "&", "&&", "|", "||", "|&", "(", ")"})


def _posix_shell_tokens(line: str) -> list[tuple[str, bool]]:
    """Tokenize a single shell line into `(unquoted_value, is_unquoted_operator)` pairs."""
    out: list[tuple[str, bool]] = []
    n = len(line)
    i = 0
    while i < n:
        while i < n and line[i] in (" ", "\t", "\r"):
            i += 1
        if i >= n or line[i] == "#":
            break
        if line[i] in _SHELL_OP_CHARS:
            matched_op = ""
            for cand_op in _SHELL_MULTI_OPS:
                if line.startswith(cand_op, i):
                    matched_op = cand_op
                    break
            if not matched_op:
                matched_op = line[i]
            out.append((matched_op, True))
            i += len(matched_op)
            continue
        buf: list[str] = []
        while i < n and line[i] not in (" ", "\t", "\r") and line[i] not in _SHELL_OP_CHARS:
            ch = line[i]
            if ch == "$" and i + 1 < n and line[i + 1] == "'":
                i += 2
                closed_ansi = False
                while i < n:
                    ach = line[i]
                    if ach == "'":
                        i += 1
                        closed_ansi = True
                        break
                    if ach == "\\" and i + 1 < n:
                        buf.append(line[i + 1])
                        i += 2
                        continue
                    buf.append(ach)
                    i += 1
                if not closed_ansi:
                    return []
            elif ch == "'":
                end_q = line.find("'", i + 1)
                if end_q == -1:
                    return []
                buf.append(line[i + 1 : end_q])
                i = end_q + 1
            elif ch == '"':
                i += 1
                closed = False
                while i < n:
                    dch = line[i]
                    if dch == '"':
                        i += 1
                        closed = True
                        break
                    if dch == "\\" and i + 1 < n and line[i + 1] in ('"', "\\", "$", "`"):
                        buf.append(line[i + 1])
                        i += 2
                        continue
                    buf.append(dch)
                    i += 1
                if not closed:
                    return []
            elif ch == "\\":
                if i + 1 < n:
                    buf.append(line[i + 1])
                    i += 2
                else:
                    i += 1
            else:
                buf.append(ch)
                i += 1
        out.append(("".join(buf), False))
    return out


def _colab_launches(tool: str, arguments: Any) -> list[str]:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return []
    if not isinstance(arguments, dict):
        return []
    if tool in ("multi_tool_use.parallel", "parallel"):
        calls = arguments.get("tool_uses")
        if not isinstance(calls, list):
            return []
        return [session for call in calls if isinstance(call, dict)
                and call.get("recipient_name") in ("functions.exec_command", "functions.shell_command")
                for session in _colab_launches(call["recipient_name"], call.get("parameters"))]
    tool = tool.removeprefix("functions.")
    if tool not in ("exec_command", "shell_command", "shell", "bash"):
        return []
    command = arguments.get("cmd" if tool == "exec_command" else "command")
    if tool == "shell" and isinstance(command, list) and all(isinstance(word, str) for word in command):
        if len(command) == 3 and os.path.basename(command[0]) in ("sh", "bash", "zsh") and command[1] in ("-c", "-lc"):
            command = command[2]
        else:
            command = shlex.join(command)
    if not isinstance(command, str) or "colab-run" not in command:
        return []
    lines = command.replace("\\\n", "").splitlines()
    line = next((line for line in lines if line.strip() and not line.lstrip().startswith("#")
                 and not re.fullmatch(r"\s*set\s+-[eEuxo]+(?:\s+pipefail)?\s*", line)), "")
    toks = _posix_shell_tokens(line)
    if not toks:
        return []
    if len(toks) >= 3 and toks[0] == ("cd", False) and not toks[1][1] and toks[2] == ("&&", True):
        toks = toks[3:]
    while toks and not toks[0][1] and (
        toks[0][0] in ("exec", "env", "nohup") or re.fullmatch(r"[A-Za-z_]\w*=.*", toks[0][0])
    ):
        toks = toks[1:]
    if toks and not toks[0][1] and re.fullmatch(r"python(?:3(?:\.\d+)?)?", os.path.basename(toks[0][0])):
        toks = toks[1:]
    if (
        len(toks) < 3
        or toks[0][1]
        or toks[1][1]
        or os.path.basename(toks[0][0]) != "colab-run"
        or toks[1][0] != "run"
    ):
        return []
    session = ""
    pos = 2
    while pos < len(toks):
        word, is_op = toks[pos]
        if is_op:
            if word in _SHELL_CTRL_OPS:
                break
            # Unquoted redirection operator (`>`, `>>`, `<`, `>&`, `<&`, `<>`, `>|`, `&>`, `&>>`): skip operator + target operand
            pos += 2
            continue
        if word == "--":
            break
        # Unquoted IO-number (`2` in `2>/dev/null` or `2>&1`) immediately preceding an unquoted redirection operator
        if word.isdigit() and pos + 1 < len(toks) and toks[pos + 1][1] and toks[pos + 1][0] not in _SHELL_CTRL_OPS:
            pos += 3
            continue
        if word == "--alongside-run" or word.startswith("--alongside-run="):
            return []
        if not session:
            if word in ("-s", "--session") and pos + 1 < len(toks) and not toks[pos + 1][1]:
                session = toks[pos + 1][0]
                pos += 2
                continue
            if word.startswith("--session="):
                session = word.partition("=")[2]
        pos += 1
    return [session] if session and re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", session) else []


def _atomic_write_json_0600(path: str, payload: dict[str, Any]) -> None:
    """Atomically write compact JSON cache with strict 0o600 permissions."""
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _test_flock_active(lock_path: str) -> bool:
    """Return True if an exclusive flock is currently held by a live writer."""
    if fcntl is None:
        return False
    fd = -1
    try:
        fd = os.open(lock_path, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Pricing & Weighted Equivalence Helpers (2026-12 verified public schedules)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=256)
def _codex_model_rates_usd(model_name: str, gpt6_long_ctx: bool) -> tuple[float, float, float]:
    m = (model_name or "").lower()
    if ("6.2" in m or "6.3" in m) and "astra" in m:
        r_in, r_cache, r_out = 8.00, 0.40, 40.00
    elif "astra" in m:
        r_in, r_cache, r_out = 10.00, 1.00, 50.00
    elif ("6.2" in m or "6.3" in m) and "sol" in m:
        r_in, r_cache, r_out = 2.00, 0.10, 10.00
    elif ("6.1" in m or "6-sol" in m or "6.0-sol" in m) and "sol" in m:
        r_in, r_cache, r_out = 2.00, 0.20, 10.00
    elif "sol" in m:
        r_in, r_cache, r_out = 4.00, 0.40, 20.00
    elif "terra" in m:
        r_in, r_cache, r_out = 1.00, 0.05, 5.00
    elif "luna" in m:
        r_in, r_cache, r_out = 0.10, 0.01, 0.50
    elif "kimi" in m:
        if "3.1" in m:
            r_in, r_cache, r_out = 2.00, 0.20, 10.00
        else:
            r_in, r_cache, r_out = 3.00, 0.30, 15.00
    elif "5.4" in m:
        r_in, r_cache, r_out = 2.50, 0.25, 15.00
    elif "mini" in m:
        r_in, r_cache, r_out = 0.40, 0.04, 1.60
    elif "5.3" in m:
        r_in, r_cache, r_out = 1.50, 0.15, 6.00
    else:
        r_in, r_cache, r_out = 2.00, 0.20, 10.00

    # Long-context (>272K prompt) multiplier on GPT-6 series
    if gpt6_long_ctx:
        r_in *= 2.0
        r_cache *= 2.0
        r_out *= 1.5
    return r_in, r_cache, r_out


def codex_model_rates_usd(model_name: str, prompt_total: int = 0) -> tuple[float, float, float]:
    """Return (in_per_1m, cached_in_per_1m, out_per_1m) in USD for Codex / GPT-6 / Kimi models."""
    m = (model_name or "").lower()
    return _codex_model_rates_usd(model_name, "gpt-6" in m and prompt_total > 272_000)


def estimate_codex_cost_usd(
    model_name: str,
    uncached_in: int,
    cached_in: int,
    out_tok: int,
    prompt_total: int | None = None,
) -> float:
    pt = prompt_total if prompt_total is not None else (uncached_in + cached_in)
    r_in, r_cache, r_out = codex_model_rates_usd(model_name, pt)
    return (uncached_in * r_in + cached_in * r_cache + out_tok * r_out) / 1_000_000.0


def codex_weighted_equiv(
    model_name: str,
    uncached_in: int,
    cached_in: int,
    out_tok: int,
    prompt_total: int | None = None,
) -> float:
    """Compute Carbon-anchored weighted token equivalent ($4/$20 baseline = 1.0x)."""
    pt = prompt_total if prompt_total is not None else (uncached_in + cached_in)
    r_in, _, _ = codex_model_rates_usd(model_name, pt)
    mult = r_in / 4.0
    return mult * (uncached_in * 1.0 + cached_in * 0.10 + out_tok * 5.0)


def is_deepseek_peak_bj(epoch_sec: int) -> bool:
    """Return True during DeepSeek peak billing hours: Mon-Fri 09:00-12:00 & 14:00-18:00 UTC+8."""
    if epoch_sec <= 0:
        return False
    dt = datetime.fromtimestamp(epoch_sec, tz=_BEIJING_TZ)
    if dt.weekday() >= 5:
        return False
    return (9 <= dt.hour < 12) or (14 <= dt.hour < 18)


@lru_cache(maxsize=256)
def deepseek_tier(model_name: str) -> str:
    m = (model_name or "").lower()
    if any(k in m for k in ("pro", "reasoner", "r1")):
        return "pro"
    return "flash"


def estimate_deepseek_cost(
    model_name: str,
    epoch_sec: int,
    uncached_in: int,
    cache_read_tok: int,
    cache_write_tok: int,
    out_tok: int,
) -> tuple[float, float, bool]:
    """Return (cost_usd, cost_cny, is_peak) using official DeepSeek Peak / Off-Peak pricing."""
    peak = is_deepseek_peak_bj(epoch_sec)
    tier = deepseek_tier(model_name)
    if tier == "pro":
        if peak:
            u_in, u_hit, u_out = 1.32, 0.044, 3.96
            c_in, c_hit, c_out = 9.00, 0.30, 27.00
        else:
            u_in, u_hit, u_out = 0.66, 0.022, 1.98
            c_in, c_hit, c_out = 4.50, 0.15, 13.50
    else:
        if peak:
            u_in, u_hit, u_out = 0.30, 0.006, 1.20
            c_in, c_hit, c_out = 2.00, 0.04, 8.00
        else:
            u_in, u_hit, u_out = 0.15, 0.003, 0.60
            c_in, c_hit, c_out = 1.00, 0.02, 4.00

    miss_tok = uncached_in + cache_write_tok
    usd = (miss_tok * u_in + cache_read_tok * u_hit + out_tok * u_out) / 1_000_000.0
    cny = (miss_tok * c_in + cache_read_tok * c_hit + out_tok * c_out) / 1_000_000.0
    return usd, cny, peak


def deepseek_weighted_equiv(
    model_name: str,
    uncached_in: int,
    cache_read_tok: int,
    out_tok: int,
) -> float:
    tier = deepseek_tier(model_name)
    mult = 0.33 if tier == "pro" else 0.075
    return mult * (uncached_in * 1.0 + cache_read_tok * 0.10 + out_tok * 5.0)


# ---------------------------------------------------------------------------
# Timeline Helpers
# ---------------------------------------------------------------------------


def _timeline_grid(
    all_step_epochs: list[int],
    win_key: str,
    now_sec: int,
) -> tuple[int, int, int]:
    """Compute (timeline_start, bucket_sec, num_buckets) matching AGY collector conventions."""
    if win_key == "1h":
        bucket_sec = 300
        timeline_start = now_sec - 3600
    elif win_key == "5h":
        bucket_sec = 600
        timeline_start = now_sec - 5 * 3600
    elif win_key == "24h":
        bucket_sec = 3600
        timeline_start = now_sec - 24 * 3600
    elif win_key == "7d":
        bucket_sec = 6 * 3600
        timeline_start = now_sec - 7 * 86400
    else:
        earliest = now_sec - 7 * 86400
        for ep in all_step_epochs:
            if 0 < ep < earliest:
                earliest = ep
        span = max(3600, now_sec - earliest)
        bucket_sec = max(3600, ((span // 28) // 3600 + 1) * 3600)
        timeline_start = now_sec - bucket_sec * 28

    timeline_start = (timeline_start // bucket_sec) * bucket_sec
    num_buckets = max(1, ((now_sec - timeline_start) // bucket_sec) + 1)
    return timeline_start, bucket_sec, num_buckets


# ---------------------------------------------------------------------------
# Codex Collector (~/.codex)
# ---------------------------------------------------------------------------

_CODEX_PLAN_LABELS: dict[str, str] = {
    "pro": "ChatGPT Pro",
    "plus": "ChatGPT Plus",
    "team": "ChatGPT Team",
    "business": "ChatGPT Business",
    "enterprise": "Enterprise",
    "edu": "ChatGPT Edu",
    "free": "Free",
    "go": "ChatGPT Go",
    "custom": "OpenAI",
}
_ALLOWED_CODEX_PLANS = frozenset(
    {"pro", "plus", "team", "business", "enterprise", "edu", "free", "go"}
)
_ALLOWED_REACHED_TYPES = frozenset(
    {
        "primary",
        "secondary",
        "credits",
        "spend_control",
        "workspace",
        "user",
        "model",
        "tokens",
        "requests",
        "rate_limited",
    }
)
_NUMERIC_BAL_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_SAFE_LIMIT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,40}$")
_SAFE_LIMIT_NAME_RE = re.compile(r"^[A-Za-z0-9 _./:-]{1,48}$")
_PII_TOKEN_RE = re.compile(
    r"(?:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|\b(?:cli|ou|oc|on|om)_[0-9a-fA-F]{12,}\b)"
)
_MIN_SAFE_EPOCH = 946_684_800       # 2000-01-01T00:00:00Z
_MAX_SAFE_EPOCH = 4_102_444_800     # 2100-01-01T00:00:00Z
_MAX_SAFE_EPOCH_MS = _MAX_SAFE_EPOCH * 1000
_MAX_SAFE_EPOCH_NS = _MAX_SAFE_EPOCH * 1_000_000_000
_MAX_SAFE_WINDOW_MINS = 525_600     # 365 days
_EXACT_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _safe_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _safe_bounded_int(val: Any, lo: int, hi: int) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, float) and not math.isfinite(val):
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return iv if lo <= iv <= hi else None


def _strict_exact_int(val: Any, lo: int, hi: int) -> int | None:
    """Require an exact integer (rejecting booleans and fractional floats/strings) within [lo, hi]."""
    if val is None or isinstance(val, bool):
        return None
    if type(val) is int:
        return val if lo <= val <= hi else None
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            return None
        iv = int(val)
        return iv if lo <= iv <= hi else None
    if isinstance(val, str):
        s = val.strip()
        if not _EXACT_INT_STR_RE.fullmatch(s):
            return None
        try:
            iv = int(s)
        except (ValueError, OverflowError):
            return None
        return iv if lo <= iv <= hi else None
    return None


def _safe_epoch_to_iso_utc(ep: Any) -> str:
    iv = _safe_bounded_int(ep, _MIN_SAFE_EPOCH, _MAX_SAFE_EPOCH)
    if iv is None:
        return ""
    try:
        return datetime.fromtimestamp(iv, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return ""


def _strict_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return False


def _sanitize_single_limit_id_token(token: Any) -> str | None:
    cand = str(token if token is not None else "").strip()
    if not cand or _PII_TOKEN_RE.search(cand):
        return None
    red = redact_all_text(cand)
    if red != cand or "REDACTED" in red.upper() or not _SAFE_LIMIT_ID_RE.fullmatch(cand):
        return None
    return cand


def _sanitize_quota_limit_id(raw_id: Any, fallback: str = "codex") -> str:
    has_raw = raw_id is not None and str(raw_id).strip() != ""
    if has_raw:
        return _sanitize_single_limit_id_token(raw_id) or "sublimit"
    return _sanitize_single_limit_id_token(fallback) or "sublimit"


def _sanitize_quota_limit_name(raw_name: Any) -> str:
    cand = str(raw_name if raw_name is not None else "").strip()
    if not cand or _PII_TOKEN_RE.search(cand):
        return ""
    red = redact_all_text(cand)
    if red != cand or "REDACTED" in red.upper() or not _SAFE_LIMIT_NAME_RE.fullmatch(cand):
        return ""
    return cand


def _extract_provider_aliases(
    raw: dict[str, Any],
    keys: tuple[str, ...] = ("model_provider", "modelProvider", "provider"),
    *,
    reject_null: bool = True,
) -> tuple[bool, list[str]]:
    """Inspect every supplied provider alias independently; fail if any supplied alias has a non-string value."""
    vals: list[str] = []
    for k in keys:
        if k in raw:
            val = raw[k]
            if val is None:
                if reject_null:
                    return False, []
                continue
            if not isinstance(val, str):
                return False, []
            v = val.strip()
            if v:
                vals.append(v)
    return True, vals


def _file_prefix_digest(path: str, nbytes: int) -> str:
    if nbytes <= 0:
        return ""
    try:
        h = hashlib.blake2s(digest_size=8)
        rem = nbytes
        with open(path, "rb") as f:
            while rem > 0:
                buf = f.read(min(65536, rem))
                if not buf:
                    break
                h.update(buf)
                rem -= len(buf)
        return h.hexdigest()
    except OSError:
        return ""


def _normalize_codex_rate_window(raw_win: Any) -> dict[str, Any] | None:
    if not isinstance(raw_win, dict):
        return None
    used_raw = (
        raw_win.get("used_percent")
        if raw_win.get("used_percent") is not None
        else raw_win.get("usedPercent")
    )
    used_f = _safe_finite_float(used_raw)
    if used_f is None or used_f < 0.0 or used_f > 100.0:
        return None
    used_pct = used_f

    mins_raw = (
        raw_win.get("window_minutes")
        if raw_win.get("window_minutes") is not None
        else (
            raw_win.get("windowDurationMins")
            if raw_win.get("windowDurationMins") is not None
            else raw_win.get("windowMinutes")
        )
    )
    if mins_raw is None:
        win_mins: int | None = None
    else:
        wm = _strict_exact_int(mins_raw, 1, _MAX_SAFE_WINDOW_MINS)
        if wm is None:
            return None
        win_mins = wm

    resets_raw = (
        raw_win.get("resets_at")
        if raw_win.get("resets_at") is not None
        else raw_win.get("resetsAt")
    )
    if isinstance(resets_raw, bool):
        return None
    if (
        resets_raw is None
        or resets_raw in ("", "0")
        or (type(resets_raw) is int and resets_raw == 0)
        or (isinstance(resets_raw, float) and resets_raw == 0.0)
    ):
        resets_at = 0
    else:
        ra = _strict_exact_int(resets_raw, _MIN_SAFE_EPOCH, _MAX_SAFE_EPOCH)
        if ra is None:
            return None
        resets_at = ra

    return {
        "used_percent": round(used_pct, 6),
        "window_minutes": win_mins,
        "resets_at": resets_at,
    }


def _parse_codex_rate_window_state(
    raw: dict[str, Any],
    slot: str,
) -> tuple[str, dict[str, Any] | None]:
    """Classify window field into ('missing' | 'explicit_null' | 'valid' | 'invalid', window)."""
    if slot not in raw:
        return "missing", None
    val = raw.get(slot)
    if val is None:
        return "explicit_null", None
    norm = _normalize_codex_rate_window(val)
    if norm is None:
        return "invalid", None
    return "valid", norm


def _normalize_codex_rate_limit_record(
    raw: Any,
    observed_at: Any,
    fallback_limit_id: str = "codex",
    *,
    observed_at_ms: Any = None,
    observed_at_ns: Any = None,
    line_seq: int = 0,
    archived_file: bool = False,
    source_rank: int = 2,
    origin_path: str = "",
    model_provider: str = "",
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    obs_sec = _safe_bounded_int(observed_at, 0, _MAX_SAFE_EPOCH)
    if obs_sec is None:
        obs_sec = 0
    obs_ms = _safe_bounded_int(
        observed_at_ms if observed_at_ms is not None else raw.get("observed_at_ms"),
        0,
        _MAX_SAFE_EPOCH_MS,
    )
    if obs_ms is None or obs_ms < obs_sec * 1000:
        obs_ms = obs_sec * 1000
    obs_ns = _safe_bounded_int(
        observed_at_ns if observed_at_ns is not None else raw.get("observed_at_ns"),
        0,
        _MAX_SAFE_EPOCH_NS,
    )
    if obs_ns is None or obs_ns < obs_sec * 1_000_000_000:
        obs_ns = obs_ms * 1_000_000

    seq_val = _safe_bounded_int(
        line_seq if line_seq else raw.get("line_seq", 0),
        0,
        1_000_000_000,
    ) or 0
    arch_val = _strict_bool(archived_file) or _strict_bool(raw.get("archived_file", False))
    rank_val = _safe_bounded_int(
        source_rank if source_rank else raw.get("source_rank", 2),
        1,
        3,
    ) or 2
    orig_p = str(origin_path or raw.get("origin_path") or "")
    ok_aliases, raw_obs_aliases = _extract_provider_aliases(raw)
    if not ok_aliases:
        return None
    caller_prov = str(model_provider or "").strip()
    # Reject explicitly third-party quota observations across ALL supplied aliases and caller context.
    if any(p.lower() != "openai" for p in raw_obs_aliases) or (
        caller_prov and caller_prov.lower() != "openai"
    ):
        return None
    prov_val = (
        "openai"
        if (any(p.lower() == "openai" for p in raw_obs_aliases) or caller_prov.lower() == "openai")
        else ""
    )

    raw_lid = raw.get("limit_id") if raw.get("limit_id") is not None else raw.get("limitId")
    limit_id = _sanitize_quota_limit_id(raw_lid, fallback=fallback_limit_id)
    raw_lname = raw.get("limit_name") if raw.get("limit_name") is not None else raw.get("limitName")
    limit_name = _sanitize_quota_limit_name(raw_lname)

    plan_raw = str(raw.get("plan_type") or raw.get("planType") or "").strip().lower()
    if plan_raw in _ALLOWED_CODEX_PLANS:
        plan_type = plan_raw
    elif plan_raw:
        plan_type = "custom"
    else:
        plan_type = ""

    p_state, primary = _parse_codex_rate_window_state(raw, "primary")
    s_state, secondary = _parse_codex_rate_window_state(raw, "secondary")
    # Reject malformed/corrupt window payloads (e.g., NaN, Inf, negative mins, overflow epoch)
    # so they never masquerade as explicit null clears and wipe valid quota state.
    if p_state == "invalid" or s_state == "invalid":
        return None

    if "explicit_null_clear" in raw:
        explicit_null_clear = _strict_bool(raw.get("explicit_null_clear")) and primary is None and secondary is None
    else:
        explicit_null_clear = (
            primary is None
            and secondary is None
            and (p_state == "explicit_null" or s_state == "explicit_null")
        )

    cr_raw = raw.get("credits")
    has_credits = False
    unlimited = False
    balance = ""
    if isinstance(cr_raw, dict):
        has_credits = _strict_bool(
            cr_raw.get("has_credits")
            if "has_credits" in cr_raw
            else cr_raw.get("hasCredits", False)
        )
        unlimited = _strict_bool(cr_raw.get("unlimited", False))
        bal_cand = str(cr_raw.get("balance") if cr_raw.get("balance") is not None else "").strip()
        if len(bal_cand) <= 24 and _NUMERIC_BAL_RE.fullmatch(bal_cand):
            bf = _safe_finite_float(bal_cand)
            if bf is not None:
                balance = bal_cand

    spend_reached = _strict_bool(
        raw.get("spend_control_reached")
        if "spend_control_reached" in raw
        else raw.get("spendControlReached", False)
    )
    reached_raw = str(
        raw.get("rate_limit_reached_type") or raw.get("rateLimitReachedType") or ""
    ).strip().lower()
    if reached_raw in _ALLOWED_REACHED_TYPES:
        reached_type = reached_raw
    elif reached_raw:
        reached_type = "rate_limited"
    else:
        reached_type = ""

    if (
        primary is None
        and secondary is None
        and not has_credits
        and not unlimited
        and not plan_type
        and not explicit_null_clear
    ):
        return None

    return {
        "limit_id": limit_id,
        "limit_name": limit_name,
        "plan_type": plan_type,
        "primary": primary,
        "secondary": secondary,
        "explicit_null_clear": explicit_null_clear,
        "credits": {
            "has_credits": has_credits,
            "unlimited": unlimited,
            "balance": balance,
        },
        "spend_control_reached": spend_reached,
        "rate_limit_reached_type": reached_type,
        "observed_at": obs_sec,
        "observed_at_ms": obs_ms,
        "observed_at_ns": obs_ns,
        "line_seq": seq_val,
        "archived_file": arch_val,
        "source_rank": rank_val,
        "origin_path": orig_p,
        "model_provider": prov_val,
    }


def _rate_limit_tie_fingerprint(rec: dict[str, Any]) -> tuple[Any, ...]:
    """Scan-order-independent canonical tie-breaker covering all output-affecting fields."""
    return (
        1 if rec.get("explicit_null_clear") else 0,
        1 if rec.get("spend_control_reached") else 0,
        str(rec.get("rate_limit_reached_type") or ""),
        str(rec.get("plan_type") or ""),
        str(rec.get("limit_name") or ""),
        str(rec.get("limit_id") or ""),
        json.dumps(rec.get("primary"), sort_keys=True, separators=(",", ":")),
        json.dumps(rec.get("secondary"), sort_keys=True, separators=(",", ":")),
        json.dumps(rec.get("credits"), sort_keys=True, separators=(",", ":")),
        str(rec.get("origin_path") or ""),
    )


def _should_replace_codex_rate_limit(
    prev: dict[str, Any] | None,
    cand: dict[str, Any],
) -> bool:
    if prev is None:
        return True
    prev_src = int(prev.get("source_rank") or 1)
    cand_src = int(cand.get("source_rank") or 1)
    prev_official = prev_src >= 2
    cand_official = cand_src >= 2
    if cand_official and not prev_official:
        return True
    if prev_official and not cand_official:
        return False

    cand_ms = int(cand.get("observed_at_ms") or (int(cand.get("observed_at") or 0) * 1000))
    prev_ms = int(prev.get("observed_at_ms") or (int(prev.get("observed_at") or 0) * 1000))
    cand_ns = int(cand.get("observed_at_ns") or (cand_ms * 1_000_000))
    prev_ns = int(prev.get("observed_at_ns") or (prev_ms * 1_000_000))
    cand_key = (
        cand_ns,
        0 if cand.get("archived_file") else 1,
        cand_src,
        int(cand.get("line_seq") or 0),
    )
    prev_key = (
        prev_ns,
        0 if prev.get("archived_file") else 1,
        prev_src,
        int(prev.get("line_seq") or 0),
    )

    prev_has_win = bool(prev.get("primary") or prev.get("secondary"))
    cand_has_win = bool(cand.get("primary") or cand.get("secondary"))
    prev_cr = prev.get("credits") if isinstance(prev.get("credits"), dict) else {}
    cand_cr = cand.get("credits") if isinstance(cand.get("credits"), dict) else {}
    # Explicit null clear (`primary: null`) is a first-class snapshot and competes strictly by timestamp;
    # only bare window-omitted pings (`cand_meaningful == False`) yield to stateful snapshots.
    prev_meaningful = (
        prev_has_win
        or bool(prev_cr.get("unlimited") or prev_cr.get("has_credits") or prev.get("explicit_null_clear"))
    )
    cand_meaningful = (
        cand_has_win
        or bool(cand_cr.get("unlimited") or cand_cr.get("has_credits") or cand.get("explicit_null_clear"))
    )
    if cand_meaningful and not prev_meaningful:
        return True
    if prev_meaningful and not cand_meaningful:
        return False

    if cand_key != prev_key:
        return cand_key > prev_key
    return _rate_limit_tie_fingerprint(cand) > _rate_limit_tie_fingerprint(prev)


def _validate_codex_rpc_rate_limits(
    raw_rpc: Any,
    observed_at: int,
) -> tuple[bool, dict[str, dict[str, Any]]]:
    """Validate and extract RPC rate limits; reject entire payload if any present entry is malformed."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_rpc, dict):
        return False, out
    obs_sec = _safe_bounded_int(observed_at, 0, _MAX_SAFE_EPOCH) or 0
    obs_ms = obs_sec * 1000
    obs_ns = obs_sec * 1_000_000_000
    by_id_keys: set[str] = set()
    saw_candidate = False
    by_id = (
        raw_rpc.get("rateLimitsByLimitId")
        if "rateLimitsByLimitId" in raw_rpc
        else raw_rpc.get("rate_limits_by_limit_id")
    )
    if by_id is not None:
        if not isinstance(by_id, dict):
            return False, {}
        for seq_idx, (k, v) in enumerate(by_id.items(), 1):
            saw_candidate = True
            rec = _normalize_codex_rate_limit_record(
                v,
                obs_sec,
                fallback_limit_id=str(k or "codex"),
                observed_at_ms=obs_ms,
                observed_at_ns=obs_ns,
                line_seq=seq_idx,
                archived_file=False,
                source_rank=3,
                model_provider="openai",
            )
            if rec is None:
                return False, {}
            lid = rec["limit_id"]
            by_id_keys.add(lid)
            if _should_replace_codex_rate_limit(out.get(lid), rec):
                out[lid] = rec
    has_single_key = "rateLimits" in raw_rpc or "rate_limits" in raw_rpc
    single = raw_rpc.get("rateLimits") if "rateLimits" in raw_rpc else raw_rpc.get("rate_limits")
    if has_single_key and single is not None:
        if not isinstance(single, dict):
            return False, {}
        saw_candidate = True
        rec = _normalize_codex_rate_limit_record(
            single,
            obs_sec,
            observed_at_ms=obs_ms,
            observed_at_ns=obs_ns,
            line_seq=0,
            archived_file=False,
            source_rank=3,
            model_provider="openai",
        )
        if rec is None:
            return False, {}
        lid = rec["limit_id"]
        if lid not in by_id_keys and _should_replace_codex_rate_limit(out.get(lid), rec):
            out[lid] = rec
    elif "primary" in raw_rpc or "secondary" in raw_rpc or "credits" in raw_rpc:
        saw_candidate = True
        rec = _normalize_codex_rate_limit_record(
            raw_rpc,
            obs_sec,
            observed_at_ms=obs_ms,
            observed_at_ns=obs_ns,
            line_seq=0,
            archived_file=False,
            source_rank=3,
            model_provider="openai",
        )
        if rec is None:
            return False, {}
        lid = rec["limit_id"]
        if lid not in by_id_keys and _should_replace_codex_rate_limit(out.get(lid), rec):
            out[lid] = rec
    return (saw_candidate and bool(out)), out


def _extract_codex_rpc_rate_limits(
    raw_rpc: Any,
    observed_at: int,
) -> dict[str, dict[str, Any]]:
    ok_rpc, parsed = _validate_codex_rpc_rate_limits(raw_rpc, observed_at)
    return parsed if ok_rpc else {}


def _codex_window_meta(
    win_mins: int,
    slot: str,
    limit_id: str,
    limit_name: str,
) -> tuple[str, str]:
    if 240 <= win_mins <= 360:
        w_key = "5h"
        label = "5 小时滚动限额 (5h)" if win_mins == 300 else f"{win_mins // 60} 小时滚动限额"
    elif win_mins >= 7200:
        w_key = "weekly"
        label = "周限额 (Weekly 7d)" if win_mins == 10080 else f"{round(win_mins / 1440, 1):g} 天周期限额"
    elif win_mins == 60:
        w_key = "1h"
        label = "1 小时滚动限额 (1h)"
    elif win_mins == 1440:
        w_key = "24h"
        label = "日限额 (24h)"
    elif win_mins > 0:
        w_key = f"{win_mins}m"
        label = f"{win_mins // 60}h 限额" if win_mins % 60 == 0 else f"{win_mins}m 限额"
    else:
        w_key = slot
        label = "主限额窗口" if slot == "primary" else "次级限额窗口"

    if limit_id and limit_id.lower() != "codex":
        tag = limit_name or limit_id
        label = f"[{tag}] {label}"
    return w_key, label


def _empty_codex_quota(is_official_provider: bool = True) -> dict[str, Any]:
    return {
        "available": False,
        "source": "none",
        "observed_at": 0,
        "plan_type": "",
        "plan_label": "",
        "is_official_provider": is_official_provider,
        "rate_limit_reached": False,
        "rate_limit_reached_type": "",
        "credits": {"has_credits": False, "unlimited": False, "balance": ""},
        "buckets": [],
        "primary_estimate": None,
        "secondary_estimate": None,
    }


def _build_codex_quota_summary(
    merged_limits: dict[str, dict[str, Any]],
    openai_steps: list[tuple[int, str, int, int, int, int, int]],
    now_sec: int,
    default_provider: str,
    source: str,
    unknown_provider_epochs: list[int] | None = None,
) -> dict[str, Any]:
    is_official = (default_provider or "").strip().lower() in ("", "openai")
    if not merged_limits:
        return _empty_codex_quota(is_official_provider=is_official)

    ordered_ids = sorted(
        merged_limits.keys(),
        key=lambda k: (0 if k.lower() == "codex" else 1, -int(merged_limits[k].get("observed_at_ms") or 0), k),
    )
    has_main_pool_rec = any(k.lower() == "codex" for k in ordered_ids)

    plan_type = ""
    credits_out = {"has_credits": False, "unlimited": False, "balance": ""}
    latest_obs = 0
    rate_limit_reached = False
    rate_limit_reached_type = ""

    for lid in ordered_ids:
        rec = merged_limits[lid]
        obs = _safe_bounded_int(rec.get("observed_at"), 0, _MAX_SAFE_EPOCH) or 0
        if obs > latest_obs:
            latest_obs = obs
        if not plan_type and rec.get("plan_type"):
            plan_type = str(rec["plan_type"])
        cr = rec.get("credits")
        if isinstance(cr, dict) and (
            cr.get("has_credits") or cr.get("unlimited") or (not credits_out["balance"] and cr.get("balance"))
        ):
            credits_out = {
                "has_credits": bool(cr.get("has_credits", False)),
                "unlimited": bool(cr.get("unlimited", False)),
                "balance": str(cr.get("balance") or ""),
            }

    earliest_openai_ep = min((s[0] for s in openai_steps if s[0] > 0), default=0)
    unk_epochs = unknown_provider_epochs or []

    buckets: list[dict[str, Any]] = []
    for lid in ordered_ids:
        rec = merged_limits[lid]
        is_main_pool = lid.lower() == "codex"
        obs = _safe_bounded_int(rec.get("observed_at"), 0, _MAX_SAFE_EPOCH) or 0
        obs_ms = _safe_bounded_int(rec.get("observed_at_ms"), 0, _MAX_SAFE_EPOCH_MS)
        if obs_ms is None or obs_ms < obs * 1000:
            obs_ms = obs * 1000
        obs_seq = int(rec.get("line_seq") or 0)
        obs_origin = str(rec.get("origin_path") or "")
        lname = _sanitize_quota_limit_name(rec.get("limit_name"))
        for slot in ("primary", "secondary"):
            w = _normalize_codex_rate_window(rec.get(slot))
            if not isinstance(w, dict):
                continue
            win_mins = int(w["window_minutes"] or 0)
            resets_at = int(w["resets_at"])
            raw_used_pct = float(w["used_percent"])
            raw_used_frac = raw_used_pct / 100.0
            raw_rem_frac = max(0.0, 1.0 - raw_used_frac)
            is_stale = bool(resets_at > 0 and now_sec >= resets_at)

            bucket_limit_reached = False
            if is_stale:
                disp_used_pct: float | None = None
                disp_rem_pct: float | None = None
                used_frac_out: float | None = None
                rem_frac_out: float | None = None
            else:
                disp_used_pct = round(raw_used_pct, 1)
                disp_rem_pct = round(max(0.0, 100.0 - raw_used_pct), 1)
                used_frac_out = round(raw_used_frac, 4)
                rem_frac_out = round(raw_rem_frac, 4)
                if rec.get("spend_control_reached") or rec.get("rate_limit_reached_type") or raw_rem_frac <= 0.0:
                    bucket_limit_reached = True
                    if is_main_pool or not has_main_pool_rec:
                        rate_limit_reached = True
                        if not rate_limit_reached_type and rec.get("rate_limit_reached_type"):
                            rate_limit_reached_type = str(rec["rate_limit_reached_type"])

            w_key, w_label = _codex_window_meta(win_mins, slot, lid, lname)
            reset_iso = _safe_epoch_to_iso_utc(resets_at)
            reset_in_sec = max(0, resets_at - now_sec) if (resets_at > 0 and reset_iso) else 0

            win_sec = (win_mins * 60) if win_mins > 0 else (7 * 86400 if w_key == "weekly" else 5 * 3600)
            if resets_at > now_sec and reset_iso:
                win_start_ep = resets_at - win_sec
            else:
                win_start_ep = now_sec - win_sec
            win_start_ms = win_start_ep * 1000
            cal_end_ep = obs if obs > 0 else now_sec
            cal_end_ms = obs_ms if obs_ms > 0 else (now_sec * 1000 + 999)
            now_cap_ms = (now_sec + 60) * 1000

            u_calls = u_in = u_cache = u_out = u_reason = 0
            u_weighted = 0.0
            u_cost = 0.0
            post_calls = post_gross = 0
            post_cost = 0.0
            unk_in_win = 0
            if is_main_pool and not is_stale:
                for st_item in openai_steps:
                    ep, mod, u_i, c_i, o_t, r_t, s_ctx = st_item[:7]
                    st_ms = int(st_item[7]) if len(st_item) > 7 and st_item[7] else (ep * 1000)
                    st_seq = int(st_item[8]) if len(st_item) > 8 else 0
                    st_origin = str(st_item[10]) if len(st_item) > 10 else ""
                    if st_ms < win_start_ms:
                        continue
                    is_before_or_at_snap = (st_ms < cal_end_ms) or (
                        st_ms == cal_end_ms
                        and (not obs_origin or not st_origin or st_origin != obs_origin or obs_seq <= 0 or st_seq <= obs_seq)
                    )
                    if is_before_or_at_snap:
                        u_calls += 1
                        u_in += u_i
                        u_cache += c_i
                        u_out += o_t
                        u_reason += r_t
                        u_weighted += codex_weighted_equiv(mod, u_i, c_i, o_t, s_ctx)
                        u_cost += estimate_codex_cost_usd(mod, u_i, c_i, o_t, s_ctx)
                    elif st_ms <= now_cap_ms:
                        post_calls += 1
                        post_gross += u_i + c_i + o_t
                        post_cost += estimate_codex_cost_usd(mod, u_i, c_i, o_t, s_ctx)
                for u_ms in unk_epochs:
                    if win_start_ms <= u_ms <= cal_end_ms:
                        unk_in_win += 1

            u_gross = u_in + u_cache + u_out
            u_billable = u_in + u_out
            u_hit = round(u_cache / (u_in + u_cache), 4) if (u_in + u_cache) > 0 else 0.0
            used_stats = {
                "calls": u_calls,
                "in_tokens": u_in,
                "cache_tokens": u_cache,
                "out_tokens": u_out,
                "reasoning_tokens": u_reason,
                "gross_tokens": u_gross,
                "billable_tokens": u_billable,
                "weighted": round(u_weighted, 1),
                "est_cost_usd": round(u_cost, 4),
                "cache_hit_rate": u_hit,
                "post_snapshot_calls": post_calls,
                "post_snapshot_gross_tokens": post_gross,
                "post_snapshot_cost_usd": round(post_cost, 4),
                "excluded_unknown_provider_calls": unk_in_win,
            }

            tot_est: dict[str, Any] | None = None
            rem_est: dict[str, Any] | None = None
            per_1pct: dict[str, Any] | None = None
            if not is_main_pool:
                est_status = "sublimit_unattributed"
            elif is_stale:
                est_status = "quota_stale"
            elif raw_used_frac < 0.01:
                est_status = "idle"
            elif u_calls < 3:
                est_status = "insufficient_samples"
            else:
                est_status = (
                    "partial_window"
                    if (earliest_openai_ep > 0 and earliest_openai_ep > win_start_ep + 3600)
                    else "calibrated"
                )
                scale = 1.0 / raw_used_frac
                tot_est = {
                    "gross_tokens": round(u_gross * scale),
                    "billable_tokens": round(u_billable * scale),
                    "in_tokens": round(u_in * scale),
                    "cache_tokens": round(u_cache * scale),
                    "out_tokens": round(u_out * scale),
                    "weighted": round(u_weighted * scale, 1),
                    "est_cost_usd": round(u_cost * scale, 2),
                }
                rem_est = {
                    "gross_tokens": round(tot_est["gross_tokens"] * raw_rem_frac),
                    "billable_tokens": round(tot_est["billable_tokens"] * raw_rem_frac),
                    "in_tokens": round(tot_est["in_tokens"] * raw_rem_frac),
                    "cache_tokens": round(tot_est["cache_tokens"] * raw_rem_frac),
                    "out_tokens": round(tot_est["out_tokens"] * raw_rem_frac),
                    "weighted": round(tot_est["weighted"] * raw_rem_frac, 1),
                    "est_cost_usd": round(tot_est["est_cost_usd"] * raw_rem_frac, 2),
                }
                per_1pct = {
                    "gross_tokens": round(tot_est["gross_tokens"] / 100.0),
                    "billable_tokens": round(tot_est["billable_tokens"] / 100.0),
                    "weighted": round(tot_est["weighted"] / 100.0, 1),
                    "est_cost_usd": round(tot_est["est_cost_usd"] / 100.0, 2),
                }

            est_obj = {
                "limit_id": lid,
                "is_main_pool": is_main_pool,
                "window": w_key,
                "label": w_label,
                "window_minutes": win_mins,
                "window_start_epoch": win_start_ep,
                "calibration_end_epoch": cal_end_ep,
                "earliest_openai_epoch": earliest_openai_ep,
                "status": est_status,
                "used_fraction": used_frac_out,
                "remaining_fraction": rem_frac_out,
                "resets_at": resets_at,
                "used": used_stats,
                "total": tot_est,
                "remaining": rem_est,
                "per_1pct": per_1pct,
            }
            buckets.append(
                {
                    "limit_id": lid,
                    "limit_name": lname,
                    "is_main_pool": is_main_pool,
                    "slot": slot,
                    "window": w_key,
                    "window_minutes": win_mins,
                    "label": w_label,
                    "used_percent": disp_used_pct,
                    "remaining_percent": disp_rem_pct,
                    "used_fraction": used_frac_out,
                    "remaining_fraction": rem_frac_out,
                    "recorded_used_percent": round(raw_used_pct, 1),
                    "recorded_remaining_percent": round(max(0.0, 100.0 - raw_used_pct), 1),
                    "bucket_limit_reached": bucket_limit_reached,
                    "resets_at": resets_at if reset_iso else 0,
                    "reset_time": reset_iso,
                    "reset_in_sec": reset_in_sec,
                    "is_stale_reset": is_stale,
                    "observed_at": obs,
                    "estimate": est_obj,
                }
            )

    available = bool(buckets or credits_out["has_credits"] or credits_out["unlimited"])
    if not available:
        empty_q = _empty_codex_quota(is_official_provider=is_official)
        if plan_type:
            empty_q["plan_type"] = plan_type
            empty_q["plan_label"] = _CODEX_PLAN_LABELS.get(plan_type, "OpenAI")
            empty_q["observed_at"] = latest_obs
        return empty_q

    main_buckets = [b for b in buckets if b["is_main_pool"]]
    primary_b: dict[str, Any] | None = None
    secondary_b: dict[str, Any] | None = None
    if main_buckets:
        weekly_b = next((b for b in main_buckets if b["window"] == "weekly"), None)
        win5h_b = next((b for b in main_buckets if b["window"] == "5h"), None)
        primary_b = weekly_b or main_buckets[0]
        if weekly_b is not None and win5h_b is not None:
            secondary_b = win5h_b
        else:
            secondary_b = next((b for b in main_buckets if b is not primary_b), None)
        if (
            primary_b["estimate"]["total"] is None
            and secondary_b is not None
            and secondary_b["estimate"]["total"] is not None
        ):
            primary_b, secondary_b = secondary_b, primary_b

    plan_label = _CODEX_PLAN_LABELS.get(plan_type, "OpenAI")
    return {
        "available": True,
        "source": source,
        "observed_at": latest_obs,
        "plan_type": plan_type,
        "plan_label": plan_label,
        "is_official_provider": is_official,
        "rate_limit_reached": rate_limit_reached,
        "rate_limit_reached_type": rate_limit_reached_type,
        "credits": credits_out,
        "buckets": buckets,
        "primary_estimate": primary_b["estimate"] if primary_b else None,
        "secondary_estimate": secondary_b["estimate"] if secondary_b else None,
    }


@dataclass
class _CodexRolloutCache:
    path: str
    colab_launches: list[tuple[str, int]] = field(default_factory=list)
    archived_file: bool = False
    ino: int = 0
    mtime_ns: int = 0
    size: int = 0
    offset: int = 0
    prefix_hash: str = ""
    session_id: str = ""
    parent_id: str = ""
    forked_from_id: str = ""
    depth: int = 0
    agent_nickname: str = ""
    agent_path: str = ""
    cwd: str = ""
    model_provider: str = ""
    active_provider: str = ""
    providers_seen: list[str] = field(default_factory=list)
    current_model: str = ""
    first_prompt: str = ""
    meta_seen: bool = False
    own_meta_seen: bool = False
    tot_seen: bool = False
    line_seq: int = 0
    last_tot_sig: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0)
    last_context_tokens: int = 0
    peak_context_tokens: int = 0
    context_history: list[int] = field(default_factory=list)
    # Step tuple: (epoch, model, uncached_in, cached_in, out_tok, reason_tok, step_ctx, ep_ms, line_seq, tot_sig)
    steps: list[tuple[Any, ...]] = field(default_factory=list)
    rate_limits: dict[str, dict[str, Any]] = field(default_factory=dict)


def _merge_same_session_entries(
    prev: _CodexRolloutCache,
    cand: _CodexRolloutCache,
) -> _CodexRolloutCache:
    """Merge duplicate/archived/diverged rollout files sharing the same session_id without dropping distinct steps."""
    # Prefer non-archived active file as metadata primary; tie-break by more steps / newer mtime
    if prev.archived_file and not cand.archived_file:
        pri, sec = cand, prev
    elif cand.archived_file and not prev.archived_file:
        pri, sec = prev, cand
    elif len(cand.steps) > len(prev.steps) or (len(cand.steps) == len(prev.steps) and cand.mtime_ns >= prev.mtime_ns):
        pri, sec = cand, prev
    else:
        pri, sec = prev, cand

    def _step_id(s: tuple[Any, ...]) -> tuple[Any, ...]:
        ep = int(s[0])
        ep_ms = int(s[7]) if len(s) > 7 and s[7] else ep * 1000
        tsig = tuple(s[9]) if len(s) > 9 and isinstance(s[9], (list, tuple)) else ()
        sprov = str(s[11]).strip().lower() if len(s) > 11 else ""
        return (ep_ms, str(s[1]), int(s[2]), int(s[3]), int(s[4]), int(s[5]), int(s[6]), tsig, sprov)

    c_pri = Counter(_step_id(s) for s in pri.steps)
    c_sec = Counter(_step_id(s) for s in sec.steps)
    if c_sec - c_pri:
        # Secondary file has diverged/extra steps not in primary: merge preserving max multiplicity per event identity
        merged_steps = list(pri.steps)
        extra_budget = c_sec - c_pri
        for s in sec.steps:
            k = _step_id(s)
            if extra_budget[k] > 0:
                extra_budget[k] -= 1
                merged_steps.append(s)
        merged_steps.sort(
            key=lambda s: (
                int(s[7]) if len(s) > 7 and s[7] else int(s[0]) * 1000,
                int(s[8]) if len(s) > 8 else 0,
            )
        )
    else:
        merged_steps = list(pri.steps)

    merged_rl: dict[str, dict[str, Any]] = {}
    for src_ent in (sec, pri):
        for lid, rl_rec in src_ent.rate_limits.items():
            rl_p = str(rl_rec.get("model_provider") or "").strip().lower()
            if rl_p and rl_p != "openai":
                continue
            if not rl_p:
                ent_provs = {p.strip().lower() for p in src_ent.providers_seen if p.strip()}
                if src_ent.model_provider.strip():
                    ent_provs.add(src_ent.model_provider.strip().lower())
                if any(p != "openai" for p in ent_provs):
                    continue
            if _should_replace_codex_rate_limit(merged_rl.get(lid), rl_rec):
                merged_rl[lid] = dict(rl_rec)

    merged_provs: list[str] = []
    for p_item in [*pri.providers_seen, *sec.providers_seen, pri.model_provider, sec.model_provider]:
        p_norm = str(p_item or "").strip().lower()
        if p_norm and p_norm not in merged_provs:
            merged_provs.append(p_norm)

    return _CodexRolloutCache(
        path=pri.path,
        archived_file=pri.archived_file and sec.archived_file,
        ino=pri.ino,
        mtime_ns=max(pri.mtime_ns, sec.mtime_ns),
        size=pri.size,
        offset=pri.offset,
        prefix_hash=pri.prefix_hash,
        session_id=pri.session_id,
        parent_id=pri.parent_id or sec.parent_id,
        forked_from_id=pri.forked_from_id or sec.forked_from_id,
        depth=pri.depth or sec.depth,
        agent_nickname=pri.agent_nickname or sec.agent_nickname,
        agent_path=pri.agent_path or sec.agent_path,
        cwd=pri.cwd or sec.cwd,
        model_provider=pri.model_provider or sec.model_provider,
        active_provider=pri.active_provider or sec.active_provider,
        providers_seen=merged_provs,
        current_model=pri.current_model or sec.current_model,
        first_prompt=pri.first_prompt or sec.first_prompt,
        meta_seen=pri.meta_seen or sec.meta_seen,
        own_meta_seen=pri.own_meta_seen or sec.own_meta_seen,
        tot_seen=pri.tot_seen or sec.tot_seen,
        line_seq=pri.line_seq,
        last_tot_sig=pri.last_tot_sig,
        last_context_tokens=pri.last_context_tokens or sec.last_context_tokens,
        peak_context_tokens=max(pri.peak_context_tokens, sec.peak_context_tokens),
        context_history=list(pri.context_history or sec.context_history),
        steps=merged_steps,
        colab_launches=sorted(set(pri.colab_launches) | set(sec.colab_launches)),
        rate_limits=merged_rl,
    )


class CodexCollector:
    """Incrementally collects OpenAI Codex CLI/App token usage from ~/.codex."""

    WINDOWS = {
        "1h": 3600,
        "5h": 5 * 3600,
        "24h": 24 * 3600,
        "7d": 7 * 86400,
        "all": 0,
    }
    _RPC_QUOTA_TTL_SEC = 30.0

    def __init__(
        self,
        codex_dir: str | None = None,
        cache_path: str | None = None,
        *,
        enable_rpc_quota: bool = True,
    ) -> None:
        self.codex_dir = codex_dir or os.path.join(os.path.expanduser("~"), ".codex")
        self.cache_path = cache_path
        self.enable_rpc_quota = bool(enable_rpc_quota)
        self._lock = threading.Lock()
        self._rollouts: OrderedDict[str, _CodexRolloutCache] = OrderedDict()
        self._disk_cache_loaded: bool = False
        self._cache_dirty: bool = False
        self._sqlite_cache: tuple[tuple[int, int, int, int], dict[str, dict[str, Any]], dict[str, str]] | None = None
        self._index_cache: tuple[int, int, dict[str, str]] | None = None
        self._cfg_cache: tuple[int, int, dict[str, str]] | None = None
        self._ps_cache_at: float = 0.0
        self._ps_active_cwds: set[str] = set()
        self._ps_running_count: int = 0
        self._rpc_quota_lock = threading.Lock()
        self._rpc_quota_raw: dict[str, Any] | None = None
        self._rpc_quota_map: dict[str, dict[str, Any]] = {}
        self._rpc_quota_observed_at: int = 0
        self._rpc_quota_checked_mono: float = 0.0
        self._rpc_quota_inflight: bool = False
        self._rpc_quota_gen: int = 0
        self._rpc_quota_applied_gen: int = 0
        self._rpc_quota_inflight_gen: int = 0
        self._rpc_cache_dirty: bool = False

    def _poll_rpc_rate_limits_once(self, obs_epoch: int, req_gen: int) -> None:
        try:
            rl = read_codex_rate_limits_rpc(self.codex_dir, timeout=0.35)
        except Exception:
            rl = None
        ok_rpc, parsed_map = (
            _validate_codex_rpc_rate_limits(rl, obs_epoch) if isinstance(rl, dict) else (False, {})
        )
        save_needed = False
        with self._rpc_quota_lock:
            if self._rpc_quota_inflight_gen == req_gen:
                self._rpc_quota_inflight = False
            if req_gen < self._rpc_quota_applied_gen:
                return
            self._rpc_quota_checked_mono = time.monotonic()
            # Preserve the last valid RPC quota map if the latest RPC response failed or contained malformed windows.
            if ok_rpc and parsed_map:
                self._rpc_quota_raw = rl
                merged_map = dict(self._rpc_quota_map)
                for lid, rec in parsed_map.items():
                    if _should_replace_codex_rate_limit(merged_map.get(lid), rec):
                        merged_map[lid] = rec
                self._rpc_quota_map = merged_map
                self._rpc_quota_observed_at = obs_epoch
                self._rpc_quota_applied_gen = req_gen
                self._rpc_cache_dirty = True
                save_needed = True
        if save_needed and self.cache_path:
            with self._lock:
                if self._rpc_cache_dirty:
                    self._save_disk_cache()

    def _get_rpc_rate_limits(
        self,
        *,
        force_refresh: bool,
        is_official_provider: bool,
        now_sec: int,
    ) -> dict[str, dict[str, Any]]:
        if not self.enable_rpc_quota or not is_official_provider:
            return {}
        sock_p = os.path.join(self.codex_dir, "app-server-control", "app-server-control.sock")
        try:
            os.stat(sock_p)
            sock_exists = True
        except OSError:
            sock_exists = False

        if sock_exists:
            if force_refresh:
                with self._rpc_quota_lock:
                    self._rpc_quota_gen += 1
                    fg_gen = self._rpc_quota_gen
                    self._rpc_quota_applied_gen = fg_gen
                self._poll_rpc_rate_limits_once(now_sec, fg_gen)
            else:
                now_mono = time.monotonic()
                bg_gen = 0
                with self._rpc_quota_lock:
                    if (
                        not self._rpc_quota_inflight
                        and (
                            self._rpc_quota_checked_mono <= 0.0
                            or (now_mono - self._rpc_quota_checked_mono) >= self._RPC_QUOTA_TTL_SEC
                        )
                    ):
                        self._rpc_quota_gen += 1
                        bg_gen = self._rpc_quota_gen
                        self._rpc_quota_inflight = True
                        self._rpc_quota_inflight_gen = bg_gen
                if bg_gen > 0:
                    threading.Thread(
                        target=self._poll_rpc_rate_limits_once,
                        args=(now_sec, bg_gen),
                        name="codex-rpc-quota",
                        daemon=True,
                    ).start()

        with self._rpc_quota_lock:
            if self._rpc_quota_map:
                return {k: dict(v) for k, v in self._rpc_quota_map.items()}
            raw_cached = self._rpc_quota_raw
            obs_cached = self._rpc_quota_observed_at or now_sec
        if not isinstance(raw_cached, dict):
            return {}
        return _extract_codex_rpc_rate_limits(raw_cached, obs_cached)

    def _load_disk_cache(self) -> None:
        if self._disk_cache_loaded:
            return
        self._disk_cache_loaded = True
        if not self.cache_path or not os.path.isfile(self.cache_path):
            return
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        if not isinstance(raw, dict) or raw.get("version") != _CODEX_CACHE_VERSION:
            return
        rpc_q = raw.get("rpc_quota")
        if isinstance(rpc_q, dict) and isinstance(rpc_q.get("records"), dict):
            try:
                rpc_obs = _safe_bounded_int(rpc_q.get("observed_at"), 0, _MAX_SAFE_EPOCH) or 0
                loaded_rpc_map: dict[str, dict[str, Any]] = {}
                for rk, rv in rpc_q["records"].items():
                    if not isinstance(rv, dict):
                        continue
                    try:
                        if "line_seq" not in rv:
                            lseq_val = 0
                        else:
                            lseq_checked = _strict_exact_int(rv["line_seq"], 0, 1_000_000_000)
                            if lseq_checked is None:
                                continue
                            lseq_val = lseq_checked
                        ts_bounds_ok = True
                        for ts_k, ts_min, ts_max in (
                            ("observed_at", 0, _MAX_SAFE_EPOCH),
                            ("observed_at_ms", 0, _MAX_SAFE_EPOCH_MS),
                            ("observed_at_ns", 0, _MAX_SAFE_EPOCH_NS),
                            ("source_rank", 1, 3),
                        ):
                            if ts_k in rv and _strict_exact_int(rv[ts_k], ts_min, ts_max) is None:
                                ts_bounds_ok = False
                                break
                        if not ts_bounds_ok:
                            continue
                        norm_rpc = _normalize_codex_rate_limit_record(
                            rv,
                            rv.get("observed_at", rpc_obs),
                            fallback_limit_id=str(rk or "codex"),
                            observed_at_ms=rv.get("observed_at_ms"),
                            observed_at_ns=rv.get("observed_at_ns"),
                            line_seq=lseq_val,
                            archived_file=False,
                            source_rank=3,
                            model_provider="openai",
                        )
                        if norm_rpc is not None:
                            lid_r = norm_rpc["limit_id"]
                            if _should_replace_codex_rate_limit(loaded_rpc_map.get(lid_r), norm_rpc):
                                loaded_rpc_map[lid_r] = norm_rpc
                    except Exception:
                        continue
                if loaded_rpc_map:
                    with self._rpc_quota_lock:
                        self._rpc_quota_map = loaded_rpc_map
                        self._rpc_quota_observed_at = rpc_obs
            except Exception:
                pass
        files = raw.get("files")
        if not isinstance(files, dict):
            return
        for p, rec in files.items():
            if not isinstance(rec, dict):
                continue
            try:
                raw_sig = rec.get("last_tot_sig") or [0, 0, 0, 0, 0]
                sig = (
                    int(raw_sig[0]) if len(raw_sig) > 0 else 0,
                    int(raw_sig[1]) if len(raw_sig) > 1 else 0,
                    int(raw_sig[2]) if len(raw_sig) > 2 else 0,
                    int(raw_sig[3]) if len(raw_sig) > 3 else 0,
                    int(raw_sig[4]) if len(raw_sig) > 4 else 0,
                )
                steps = []
                for s in (rec.get("steps") or []):
                    if not isinstance(s, (list, tuple)) or len(s) < 7:
                        continue
                    s_ep = _safe_bounded_int(s[0], 0, _MAX_SAFE_EPOCH)
                    if s_ep is None:
                        continue
                    s_ms = (
                        _safe_bounded_int(s[7], 0, _MAX_SAFE_EPOCH_MS)
                        if len(s) > 7
                        else None
                    )
                    if s_ms is None or s_ms < s_ep * 1000:
                        s_ms = s_ep * 1000
                    s_seq = max(0, int(s[8] or 0)) if len(s) > 8 else 0
                    raw_tsig = s[9] if len(s) > 9 and isinstance(s[9], (list, tuple)) and len(s[9]) >= 5 else [0, 0, 0, 0, 0]
                    s_tsig = (
                        max(0, int(raw_tsig[0])),
                        max(0, int(raw_tsig[1])),
                        max(0, int(raw_tsig[2])),
                        max(0, int(raw_tsig[3])),
                        max(0, int(raw_tsig[4])),
                    )
                    s_prov = (
                        str(
                            s[10]
                            if len(s) == 11 and not str(s[10]).startswith("/")
                            else (s[11] if len(s) > 11 else "")
                        )
                    )
                    steps.append(
                        (
                            s_ep,
                            str(s[1]),
                            max(0, int(s[2])),
                            max(0, int(s[3])),
                            max(0, int(s[4])),
                            max(0, int(s[5])),
                            max(0, int(s[6])),
                            s_ms,
                            s_seq,
                            s_tsig,
                            str(rec.get("path") or p),
                            s_prov,
                        )
                    )
                is_arch_rec = bool(rec.get("archived_file", False))
                rl_loaded: dict[str, dict[str, Any]] = {}
                if isinstance(rec.get("rate_limits"), dict):
                    for k, v in rec["rate_limits"].items():
                        if not isinstance(v, dict):
                            continue
                        try:
                            if "line_seq" not in v:
                                vseq_val = 0
                            else:
                                vseq_checked = _strict_exact_int(v["line_seq"], 0, 1_000_000_000)
                                if vseq_checked is None:
                                    continue
                                vseq_val = vseq_checked
                            v_bounds_ok = True
                            for ts_k, ts_min, ts_max in (
                                ("observed_at", 0, _MAX_SAFE_EPOCH),
                                ("observed_at_ms", 0, _MAX_SAFE_EPOCH_MS),
                                ("observed_at_ns", 0, _MAX_SAFE_EPOCH_NS),
                                ("source_rank", 1, 3),
                            ):
                                if ts_k in v and _strict_exact_int(v[ts_k], ts_min, ts_max) is None:
                                    v_bounds_ok = False
                                    break
                            if not v_bounds_ok:
                                continue
                            norm = _normalize_codex_rate_limit_record(
                                v,
                                v.get("observed_at", 0),
                                fallback_limit_id=str(k or "codex"),
                                observed_at_ms=v.get("observed_at_ms"),
                                observed_at_ns=v.get("observed_at_ns"),
                                line_seq=vseq_val,
                                archived_file=is_arch_rec,
                                origin_path=str(v.get("origin_path") or rec.get("path") or p),
                                model_provider=str(v.get("model_provider") or ""),
                            )
                        except Exception:
                            continue
                        if norm is not None:
                            norm_p = str(norm.get("model_provider") or "").strip().lower()
                            if norm_p and norm_p != "openai":
                                continue
                            rl_loaded[norm["limit_id"]] = norm

                loaded_provs: list[str] = []
                for pv in (rec.get("providers_seen") or []):
                    pv_s = str(pv or "").strip().lower()
                    if pv_s and pv_s not in loaded_provs:
                        loaded_provs.append(pv_s)
                mp_loaded = str(rec.get("model_provider") or "")
                if mp_loaded.strip() and mp_loaded.strip().lower() not in loaded_provs:
                    loaded_provs.append(mp_loaded.strip().lower())

                ent = _CodexRolloutCache(
                    path=str(rec.get("path") or p),
                    archived_file=is_arch_rec,
                    ino=max(0, int(rec.get("ino") or 0)),
                    mtime_ns=max(0, int(rec.get("mtime_ns") or 0)),
                    size=max(0, int(rec.get("size") or 0)),
                    offset=max(0, int(rec.get("offset") or 0)),
                    prefix_hash=str(rec.get("prefix_hash") or "")[:32],
                    session_id=str(rec.get("session_id") or ""),
                    parent_id=str(rec.get("parent_id") or ""),
                    forked_from_id=str(rec.get("forked_from_id") or ""),
                    depth=max(0, int(rec.get("depth") or 0)),
                    agent_nickname=str(rec.get("agent_nickname") or ""),
                    agent_path=str(rec.get("agent_path") or ""),
                    cwd=str(rec.get("cwd") or ""),
                    model_provider=mp_loaded,
                    active_provider=str(rec.get("active_provider") if "active_provider" in rec else mp_loaded),
                    providers_seen=loaded_provs,
                    current_model=str(rec.get("current_model") or ""),
                    first_prompt=sanitize_preview(str(rec.get("first_prompt") or "")),
                    meta_seen=bool(rec.get("meta_seen", False)),
                    own_meta_seen=bool(rec.get("own_meta_seen", rec.get("meta_seen", False))),
                    tot_seen=bool(rec.get("tot_seen", False)),
                    line_seq=max(0, int(rec.get("line_seq") or 0)),
                    last_tot_sig=sig,
                    last_context_tokens=max(0, int(rec.get("last_context_tokens") or 0)),
                    peak_context_tokens=max(0, int(rec.get("peak_context_tokens") or 0)),
                    context_history=[max(0, int(x)) for x in (rec.get("context_history") or [])[-30:]],
                    steps=steps,
                    colab_launches=[
                        (str(name), ep_l)
                        for name, raw_ep in (rec.get("colab_launches") or [])
                        for ep_l in [_safe_bounded_int(raw_ep, 0, _MAX_SAFE_EPOCH)]
                        if ep_l is not None
                    ],
                    rate_limits=rl_loaded,
                )
                lru_set(self._rollouts, str(p), ent, _EXT_CACHE_MAX_ENTRIES)
            except Exception:
                continue

    def _save_disk_cache(self) -> None:
        if not self.cache_path:
            return
        files_out: dict[str, dict[str, Any]] = {}
        for p, ent in self._rollouts.items():
            files_out[p] = {
                "path": ent.path,
                "archived_file": ent.archived_file,
                "ino": ent.ino,
                "mtime_ns": ent.mtime_ns,
                "size": ent.size,
                "offset": ent.offset,
                "prefix_hash": ent.prefix_hash,
                "session_id": ent.session_id,
                "parent_id": ent.parent_id,
                "forked_from_id": ent.forked_from_id,
                "depth": ent.depth,
                "agent_nickname": ent.agent_nickname,
                "agent_path": ent.agent_path,
                "cwd": ent.cwd,
                "model_provider": ent.model_provider,
                "active_provider": ent.active_provider,
                "providers_seen": list(ent.providers_seen),
                "current_model": ent.current_model,
                "first_prompt": sanitize_preview(ent.first_prompt),
                "meta_seen": ent.meta_seen,
                "own_meta_seen": ent.own_meta_seen,
                "tot_seen": ent.tot_seen,
                "line_seq": ent.line_seq,
                "last_tot_sig": list(ent.last_tot_sig),
                "last_context_tokens": ent.last_context_tokens,
                "peak_context_tokens": ent.peak_context_tokens,
                "context_history": list(ent.context_history[-30:]),
                "steps": [
                    [
                        s[0],
                        s[1],
                        s[2],
                        s[3],
                        s[4],
                        s[5],
                        s[6],
                        s[7] if len(s) > 7 else s[0] * 1000,
                        s[8] if len(s) > 8 else 0,
                        list(s[9]) if len(s) > 9 and isinstance(s[9], (list, tuple)) else [0, 0, 0, 0, 0],
                        ent.path,
                        str(s[11]) if len(s) > 11 else "",
                    ]
                    for s in ent.steps
                ],
                "colab_launches": ent.colab_launches,
                "rate_limits": ent.rate_limits,
            }
        with self._rpc_quota_lock:
            rpc_obs_out = int(self._rpc_quota_observed_at or 0)
            rpc_map_out = {k: dict(v) for k, v in self._rpc_quota_map.items()}
            self._rpc_cache_dirty = False
        _atomic_write_json_0600(
            self.cache_path,
            {
                "version": _CODEX_CACHE_VERSION,
                "files": files_out,
                "rpc_quota": {"observed_at": rpc_obs_out, "records": rpc_map_out},
            },
        )
        self._cache_dirty = False

    def _read_config_meta(self) -> dict[str, str]:
        cfg_p = os.path.join(self.codex_dir, "config.toml")
        try:
            st = os.stat(cfg_p)
        except OSError:
            return {}
        if self._cfg_cache and self._cfg_cache[0] == st.st_mtime_ns and self._cfg_cache[1] == st.st_size:
            return self._cfg_cache[2]

        meta: dict[str, str] = {}
        try:
            with open(cfg_p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if s.startswith("["):
                        break
                    m_prov = re.match(r'^model_provider\s*=\s*"([^"]+)"', s)
                    if m_prov:
                        meta["model_provider"] = m_prov.group(1)
                    m_mod = re.match(r'^model\s*=\s*"([^"]+)"', s)
                    if m_mod:
                        meta["model"] = m_mod.group(1)
        except OSError:
            pass
        self._cfg_cache = (st.st_mtime_ns, st.st_size, meta)
        return meta

    def _read_session_index(self) -> dict[str, str]:
        idx_p = os.path.join(self.codex_dir, "session_index.jsonl")
        try:
            st = os.stat(idx_p)
        except OSError:
            return {}
        if self._index_cache and self._index_cache[0] == st.st_mtime_ns and self._index_cache[1] == st.st_size:
            return self._index_cache[2]

        names: dict[str, str] = {}
        try:
            with open(idx_p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                        sid = str(obj.get("id") or "").strip()
                        tname = sanitize_preview(str(obj.get("thread_name") or ""))
                        if sid and tname:
                            names[sid] = tname
                    except Exception:
                        continue
        except OSError:
            pass
        self._index_cache = (st.st_mtime_ns, st.st_size, names)
        return names

    def _read_sqlite_meta(self) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        db_p = os.path.join(self.codex_dir, "state_5.sqlite")
        try:
            st = os.stat(db_p)
        except OSError:
            return {}, {}
        wal_p = f"{db_p}-wal"
        try:
            wst = os.stat(wal_p)
            wal_mtime_ns, wal_size = wst.st_mtime_ns, wst.st_size
        except OSError:
            wal_mtime_ns, wal_size = 0, 0

        cache_sig = (st.st_mtime_ns, st.st_size, wal_mtime_ns, wal_size)
        if self._sqlite_cache and self._sqlite_cache[0] == cache_sig:
            return self._sqlite_cache[1], self._sqlite_cache[2]

        uris = [(f"file:{db_p}?mode=ro", 0.8)]
        if wal_size == 0:
            uris.append((f"file:{db_p}?immutable=1", 0.5))

        for uri_arg, tm in uris:
            rows_map: dict[str, dict[str, Any]] = {}
            edges: dict[str, str] = {}
            conn = None
            try:
                conn = sqlite3.connect(uri_arg, uri=True, timeout=tm)
                conn.row_factory = sqlite3.Row
                for r in conn.execute(
                    """
                    SELECT id, rollout_path, created_at, updated_at, source,
                           model_provider, cwd, title, tokens_used, archived,
                           model, first_user_message, agent_nickname, agent_path
                    FROM threads
                    """
                ).fetchall():
                    d = dict(r)
                    rows_map[str(d["id"])] = d
                try:
                    for er in conn.execute(
                        "SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"
                    ).fetchall():
                        p_id = str(er["parent_thread_id"] or "").strip()
                        c_id = str(er["child_thread_id"] or "").strip()
                        if p_id and c_id:
                            edges[c_id] = p_id
                except sqlite3.Error:
                    pass
                self._sqlite_cache = (cache_sig, rows_map, edges)
                return rows_map, edges
            except sqlite3.Error:
                continue
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass

        if wal_size > 0:
            # Active unreadable WAL: never trust stale pre-WAL provider metadata
            return {}, {}
        return (
            (self._sqlite_cache[1], self._sqlite_cache[2])
            if self._sqlite_cache
            else ({}, {})
        )

    def _scan_active_locks_and_procs(self, default_provider: str = "") -> tuple[set[str], int]:
        active_ids: set[str] = set()
        lock_dir = os.path.join(self.codex_dir, "thread-writer-locks")
        if os.path.isdir(lock_dir):
            for lp in glob.glob(os.path.join(lock_dir, "*.lock")):
                bn = os.path.basename(lp)
                if bn.startswith("."):
                    continue
                if _test_flock_active(lp):
                    active_ids.add(bn[:-5])

        now_mono = time.monotonic()
        if now_mono - self._ps_cache_at > 10.0:
            self._ps_cache_at = now_mono
            cnt = 0
            _, out_ps, _ = run_cmd_pg(["ps", "-axo", "comm,args"], timeout=1.5)
            for line in (out_ps or "").splitlines():
                low = line.strip().lower()
                if not low:
                    continue
                if low.startswith("codex") and "app-server" not in low and "chrome" not in low:
                    cnt += 1
            self._ps_running_count = cnt

        return active_ids, self._ps_running_count

    def _update_rollout(self, path: str, archived_file: bool, default_model: str) -> _CodexRolloutCache | None:
        try:
            st = os.stat(path)
        except OSError:
            return None

        m_id = _UUID_SUFFIX_RE.search(os.path.basename(path))
        file_uuid = m_id.group(1) if m_id else ""

        entry = lru_get(self._rollouts, path, None)
        if (
            entry is not None
            and (entry.ino == 0 or entry.ino == st.st_ino)
            and entry.mtime_ns == st.st_mtime_ns
            and entry.size == st.st_size
            and entry.offset == st.st_size
        ):
            if entry.archived_file != archived_file:
                entry.archived_file = archived_file
            return entry

        need_reset = False
        if entry is None or st.st_size < entry.offset:
            need_reset = True
        elif entry.ino and st.st_ino and entry.ino != st.st_ino:
            need_reset = True
        elif entry.offset > 0 and st.st_size == entry.offset and st.st_mtime_ns != entry.mtime_ns:
            # Same-size modification (e.g., middle in-place rewrite on any file size): re-parse cleanly
            need_reset = True
        elif entry.offset > 0 and entry.prefix_hash:
            cur_digest = _file_prefix_digest(path, entry.offset)
            if cur_digest and cur_digest != entry.prefix_hash:
                need_reset = True

        if need_reset:
            entry = _CodexRolloutCache(path=path, archived_file=archived_file, ino=st.st_ino)
            if file_uuid:
                entry.session_id = file_uuid
        else:
            assert entry is not None
            entry.archived_file = archived_file
            entry.ino = st.st_ino

        try:
            with open(path, "rb") as f:
                f.seek(entry.offset)
                chunk = f.read()
        except OSError:
            return entry

        if not chunk:
            if (
                entry.mtime_ns != st.st_mtime_ns
                or entry.size != entry.offset
                or path not in self._rollouts
            ):
                entry.mtime_ns = st.st_mtime_ns
                entry.size = entry.offset
                if entry.offset > 0 and not entry.prefix_hash:
                    entry.prefix_hash = _file_prefix_digest(path, entry.offset)
                lru_set(self._rollouts, path, entry, _EXT_CACHE_MAX_ENTRIES)
                self._cache_dirty = True
            return entry

        last_nl = chunk.rfind(b"\n")
        has_partial_tail = False
        if last_nl == -1:
            stripped = chunk.strip()
            if stripped.startswith(b"{") and stripped.endswith(b"}"):
                try:
                    probe_obj = json.loads(stripped)
                except Exception:
                    probe_obj = None
                if isinstance(probe_obj, dict):
                    complete_bytes = chunk
                else:
                    entry.size = entry.offset
                    lru_set(self._rollouts, path, entry, _EXT_CACHE_MAX_ENTRIES)
                    return entry
            else:
                entry.size = entry.offset
                lru_set(self._rollouts, path, entry, _EXT_CACHE_MAX_ENTRIES)
                return entry
        else:
            complete_bytes = chunk[: last_nl + 1]
            has_partial_tail = (last_nl + 1) < len(chunk)

        entry.offset = entry.offset + len(complete_bytes)
        entry.mtime_ns = st.st_mtime_ns
        entry.size = entry.offset if has_partial_tail else st.st_size
        entry.prefix_hash = _file_prefix_digest(path, entry.offset)

        for raw_line in complete_bytes.splitlines():
            if not raw_line:
                continue
            entry.line_seq += 1
            # Fast-skip huge response_item payloads (diffs, tool outputs) before json.loads
            need_user = not entry.first_prompt and b'"user_message"' in raw_line
            if (
                b'"token_count"' not in raw_line
                and b'"turn_context"' not in raw_line
                and b'"thread_settings_applied"' not in raw_line
                and b'"session_meta"' not in raw_line
                and not need_user
                and not (b'"function_call"' in raw_line and b'colab-run' in raw_line)
            ):
                continue
            try:
                obj = json.loads(raw_line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            rec_type = obj.get("type")
            pl = obj.get("payload")
            if not isinstance(pl, dict):
                continue

            if rec_type == "session_meta":
                meta_id = str(pl.get("id") or "").strip()
                meta_sid = str(pl.get("session_id") or "").strip()
                meta_fork = str(
                    pl.get("forked_from_id")
                    or pl.get("forkedFromId")
                    or pl.get("forked_from")
                    or ""
                ).strip()
                src = pl.get("source")
                ts_info: dict[str, Any] = {}
                is_subagent = bool(pl.get("parent_thread_id"))
                if isinstance(src, dict):
                    if "subagent" in src:
                        is_subagent = True
                        sub = src.get("subagent")
                        if isinstance(sub, dict):
                            if isinstance(sub.get("thread_spawn"), dict):
                                ts_info = sub["thread_spawn"]
                            elif isinstance(sub.get("other"), str) and not entry.agent_nickname:
                                entry.agent_nickname = str(sub["other"])
                    elif isinstance(src.get("fork"), dict) and not meta_fork:
                        fk_d = src["fork"]
                        meta_fork = str(
                            fk_d.get("parent_thread_id") or fk_d.get("thread_id") or ""
                        ).strip()

                was_first_meta = not entry.meta_seen
                ok_mp, meta_aliases = _extract_provider_aliases(pl, reject_null=False)
                if not ok_mp:
                    meta_prov = "invalid_provider"
                    meta_aliases = ["invalid_provider"]
                else:
                    non_oa_meta = [p for p in meta_aliases if p.lower() != "openai"]
                    meta_prov = non_oa_meta[0] if non_oa_meta else (meta_aliases[0] if meta_aliases else "")
                for mp_a in meta_aliases:
                    if mp_a.lower() not in entry.providers_seen:
                        entry.providers_seen.append(mp_a.lower())
                if was_first_meta and meta_prov:
                    # Only backfill untagged lines emitted BEFORE the very first session_meta in this file.
                    if entry.steps:
                        entry.steps = [
                            (*st_r[:11], meta_prov) if (len(st_r) > 11 and not st_r[11]) else st_r
                            for st_r in entry.steps
                        ]
                    if entry.rate_limits:
                        if meta_prov.lower() != "openai":
                            entry.rate_limits = {
                                k_rl: v_rl
                                for k_rl, v_rl in entry.rate_limits.items()
                                if str(v_rl.get("model_provider") or "").strip().lower() == "openai"
                            }
                        else:
                            for v_rl in entry.rate_limits.values():
                                if not v_rl.get("model_provider"):
                                    v_rl["model_provider"] = meta_prov
                entry.active_provider = meta_prov
                entry.meta_seen = True

                # Replayed ancestor session_meta in a forked/subagent file whose filename carries file_uuid
                if file_uuid and meta_id and meta_id != file_uuid:
                    if not is_subagent and not entry.parent_id and not entry.forked_from_id:
                        entry.forked_from_id = meta_id
                    if pl.get("cwd") and not entry.cwd:
                        entry.cwd = str(pl["cwd"])
                    if meta_prov and not entry.model_provider:
                        entry.model_provider = meta_prov
                    continue

                if entry.own_meta_seen:
                    if meta_prov:
                        entry.model_provider = meta_prov
                    continue
                entry.own_meta_seen = True
                sid = meta_id or meta_sid
                if sid:
                    entry.session_id = sid
                if meta_fork and meta_fork != entry.session_id:
                    entry.forked_from_id = meta_fork
                elif not is_subagent and meta_sid and meta_sid != entry.session_id and not entry.forked_from_id:
                    entry.forked_from_id = meta_sid
                if pl.get("cwd"):
                    entry.cwd = str(pl["cwd"])
                if meta_prov:
                    entry.model_provider = meta_prov
                if pl.get("agent_nickname"):
                    entry.agent_nickname = str(pl["agent_nickname"])
                if pl.get("agent_path"):
                    entry.agent_path = str(pl["agent_path"])

                pid = str(ts_info.get("parent_thread_id") or pl.get("parent_thread_id") or "").strip()
                if pid:
                    entry.parent_id = pid
                if ts_info.get("depth") is not None:
                    entry.depth = int(ts_info.get("depth") or 0)
                elif pid and entry.depth == 0:
                    entry.depth = 1
                if ts_info.get("agent_nickname") and not entry.agent_nickname:
                    entry.agent_nickname = str(ts_info["agent_nickname"])
                if ts_info.get("agent_path") and not entry.agent_path:
                    entry.agent_path = str(ts_info["agent_path"])

            elif rec_type == "response_item" and pl.get("type") == "function_call":
                for session in _colab_launches(str(pl.get("name")), pl.get("arguments")):
                    epoch = _parse_iso_epoch(str(obj.get("timestamp") or ""))
                    if epoch:
                        entry.colab_launches.append((session, epoch))

            elif rec_type == "turn_context":
                if pl.get("model"):
                    entry.current_model = str(pl["model"])
                if pl.get("cwd") and not entry.cwd:
                    entry.cwd = str(pl["cwd"])

            elif rec_type == "event_msg":
                ptype = pl.get("type")
                if ptype == "thread_settings_applied":
                    tid_applied = str(pl.get("thread_id") or "").strip()
                    if not tid_applied or not entry.session_id or tid_applied == entry.session_id:
                        ts_cfg = pl.get("thread_settings")
                        if isinstance(ts_cfg, dict) and ts_cfg.get("model"):
                            entry.current_model = str(ts_cfg["model"])
                elif ptype == "user_message" and not entry.first_prompt:
                    entry.first_prompt = sanitize_preview(str(pl.get("message") or ""))
                elif ptype == "token_count":
                    ts_str = str(obj.get("timestamp") or "")
                    ep_ev = _parse_iso_epoch(ts_str)
                    ep_ms = _parse_iso_epoch_ms(ts_str)
                    ep_ns = _parse_iso_epoch_ns(ts_str)
                    if ep_ev <= 0:
                        ep_ev = _safe_bounded_int(int(st.st_mtime), 0, _MAX_SAFE_EPOCH) or 0
                        ep_ms = ep_ev * 1000
                        ep_ns = ep_ev * 1_000_000_000
                    elif ep_ns <= 0:
                        ep_ns = ep_ms * 1_000_000
                    cur_prov = entry.active_provider.strip()
                    line_override_prov = ""
                    rl_raw = pl.get("rate_limits")
                    if isinstance(rl_raw, dict):
                        ok_rl_p, rl_aliases = _extract_provider_aliases(rl_raw)
                        non_oa_rl = [p for p in rl_aliases if p.lower() != "openai"]
                        if not ok_rl_p or non_oa_rl:
                            line_override_prov = non_oa_rl[0] if non_oa_rl else "invalid_provider"
                        elif not (cur_prov and cur_prov.lower() != "openai"):
                            rl_norm = _normalize_codex_rate_limit_record(
                                rl_raw,
                                ep_ev,
                                observed_at_ms=ep_ms,
                                observed_at_ns=ep_ns,
                                line_seq=entry.line_seq,
                                archived_file=archived_file,
                                origin_path=path,
                                model_provider=cur_prov,
                            )
                            if rl_norm is not None:
                                lid = rl_norm["limit_id"]
                                if _should_replace_codex_rate_limit(entry.rate_limits.get(lid), rl_norm):
                                    entry.rate_limits[lid] = rl_norm

                    info = pl.get("info")
                    if not isinstance(info, dict):
                        continue
                    tot = info.get("total_token_usage")
                    if not isinstance(tot, dict):
                        continue
                    try:
                        sig = (
                            max(0, int(tot.get("input_tokens") or 0)),
                            max(0, int(tot.get("cached_input_tokens") or 0)),
                            max(0, int(tot.get("cache_write_input_tokens") or 0)),
                            max(0, int(tot.get("output_tokens") or 0)),
                            max(0, int(tot.get("reasoning_output_tokens") or 0)),
                        )
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if entry.tot_seen and sig == entry.last_tot_sig:
                        continue

                    lt = info.get("last_token_usage")
                    try:
                        has_lt = isinstance(lt, dict) and (
                            int(lt.get("input_tokens") or 0) > 0
                            or int(lt.get("cached_input_tokens") or 0) > 0
                            or int(lt.get("output_tokens") or 0) > 0
                        )
                        if (
                            (not entry.tot_seen and has_lt)
                            or any(sig[i] < entry.last_tot_sig[i] for i in range(5))
                        ):
                            lt_dict = lt if isinstance(lt, dict) else {}
                            d_in_tot = max(0, int(lt_dict.get("input_tokens") or 0))
                            d_cached = max(0, int(lt_dict.get("cached_input_tokens") or 0))
                            d_out = max(0, int(lt_dict.get("output_tokens") or 0))
                            d_reason = max(0, int(lt_dict.get("reasoning_output_tokens") or 0))
                        else:
                            d_in_tot = max(0, sig[0] - entry.last_tot_sig[0])
                            d_cached = max(0, sig[1] - entry.last_tot_sig[1])
                            d_out = max(0, sig[3] - entry.last_tot_sig[3])
                            d_reason = max(0, sig[4] - entry.last_tot_sig[4])
                        lt_in = max(0, int(lt.get("input_tokens") or 0)) if isinstance(lt, dict) else 0
                    except (TypeError, ValueError, OverflowError):
                        continue

                    entry.tot_seen = True
                    entry.last_tot_sig = sig
                    d_uncached = max(0, d_in_tot - d_cached)
                    if d_uncached == 0 and d_cached == 0 and d_out == 0:
                        continue

                    epoch = ep_ev
                    step_ctx = lt_in or d_in_tot
                    if step_ctx > entry.peak_context_tokens:
                        entry.peak_context_tokens = step_ctx
                    entry.last_context_tokens = step_ctx
                    entry.context_history.append(step_ctx)
                    if len(entry.context_history) > 30:
                        entry.context_history = entry.context_history[-30:]

                    model = entry.current_model or default_model or "gpt-6.2-astra"
                    step_prov = line_override_prov or entry.active_provider.strip()
                    if step_prov and step_prov.lower() not in entry.providers_seen:
                        entry.providers_seen.append(step_prov.lower())
                    entry.steps.append(
                        (
                            epoch,
                            model,
                            d_uncached,
                            d_cached,
                            d_out,
                            d_reason,
                            step_ctx,
                            ep_ms,
                            entry.line_seq,
                            sig,
                            path,
                            step_prov,
                        )
                    )

        lru_set(self._rollouts, path, entry, _EXT_CACHE_MAX_ENTRIES)
        self._cache_dirty = True
        return entry

    def collect(
        self,
        window: str = "5h",
        now_epoch: int | None = None,
        *,
        refresh_quota: bool = False,
    ) -> dict[str, Any]:
        now_sec = now_epoch if now_epoch is not None else int(time.time())
        win_key = window if window in self.WINDOWS else "5h"
        win_seconds = self.WINDOWS[win_key]
        cutoff = (now_sec - win_seconds) if win_seconds > 0 else 0

        if not os.path.isdir(self.codex_dir):
            return self._empty_payload(win_key, now_sec)

        live = probe_codex(self.codex_dir)
        with self._lock:
            self._load_disk_cache()
            cfg = self._read_config_meta()
            default_model = cfg.get("model") or "gpt-6.2-astra"
            default_provider = cfg.get("model_provider") or ""
            idx_names = self._read_session_index()
            db_rows, db_edges = self._read_sqlite_meta()
            active_locks, ps_procs = self._scan_active_locks_and_procs(default_provider)

            entries_by_sid: dict[str, _CodexRolloutCache] = {}
            scanned_entries: list[_CodexRolloutCache] = []
            sess_root = os.path.join(self.codex_dir, "sessions")
            arch_root = os.path.join(self.codex_dir, "archived_sessions")

            paths_to_scan: list[tuple[str, bool]] = []
            if os.path.isdir(sess_root):
                for p in sorted(glob.glob(os.path.join(sess_root, "**", "*.jsonl"), recursive=True)):
                    paths_to_scan.append((p, False))
            if os.path.isdir(arch_root):
                for p in sorted(glob.glob(os.path.join(arch_root, "*.jsonl"))):
                    paths_to_scan.append((p, True))

            seen_paths: set[str] = set()
            for p, is_arch in paths_to_scan:
                seen_paths.add(p)
                ent = self._update_rollout(p, is_arch, default_model)
                if ent is None:
                    continue
                scanned_entries.append(ent)
                if not ent.session_id:
                    continue
                prev = entries_by_sid.get(ent.session_id)
                if prev is None:
                    entries_by_sid[ent.session_id] = _CodexRolloutCache(
                        path=ent.path,
                        archived_file=ent.archived_file,
                        ino=ent.ino,
                        mtime_ns=ent.mtime_ns,
                        size=ent.size,
                        offset=ent.offset,
                        prefix_hash=ent.prefix_hash,
                        session_id=ent.session_id,
                        parent_id=ent.parent_id,
                        forked_from_id=ent.forked_from_id,
                        depth=ent.depth,
                        agent_nickname=ent.agent_nickname,
                        agent_path=ent.agent_path,
                        cwd=ent.cwd,
                        model_provider=ent.model_provider,
                        active_provider=ent.active_provider,
                        providers_seen=list(ent.providers_seen),
                        current_model=ent.current_model,
                        first_prompt=ent.first_prompt,
                        meta_seen=ent.meta_seen,
                        own_meta_seen=ent.own_meta_seen,
                        tot_seen=ent.tot_seen,
                        line_seq=ent.line_seq,
                        last_tot_sig=ent.last_tot_sig,
                        last_context_tokens=ent.last_context_tokens,
                        peak_context_tokens=ent.peak_context_tokens,
                        context_history=list(ent.context_history),
                        steps=list(ent.steps),
                        colab_launches=list(ent.colab_launches),
                        rate_limits=dict(ent.rate_limits),
                    )
                else:
                    entries_by_sid[ent.session_id] = _merge_same_session_entries(prev, ent)
            for stale_p in [k for k in list(self._rollouts.keys()) if k not in seen_paths]:
                self._rollouts.pop(stale_p, None)
                self._cache_dirty = True
            if self.cache_path and self._cache_dirty:
                self._save_disk_cache()

        # Tally DB-only rows whose JSONL rollouts were pruned
        pruned_count = 0
        pruned_tokens = 0
        pruned_latest = 0
        pruned_by_model: dict[str, int] = defaultdict(int)
        pruned_top: list[dict[str, Any]] = []
        for sid, row in db_rows.items():
            if sid in entries_by_sid:
                continue
            pruned_count += 1
            tok = int(row.get("tokens_used") or 0)
            pruned_tokens += tok
            upd = int(row.get("updated_at") or 0)
            if upd > pruned_latest:
                pruned_latest = upd
            rm = str(row.get("model") or "unknown")
            pruned_by_model[rm] += tok
            pruned_top.append(
                {
                    "id": sid,
                    "title": sanitize_preview(str(row.get("title") or row.get("first_user_message") or sid[:8])),
                    "tokens_used": tok,
                    "model": rm,
                    "updated_at": upd,
                }
            )
        pruned_top.sort(key=lambda x: x["tokens_used"], reverse=True)

        # Build parent map across JSONLs + SQLite thread_spawn_edges
        parent_of: dict[str, str] = {}
        fork_parent_of: dict[str, str] = {}
        for sid, ent in entries_by_sid.items():
            pid = ent.parent_id or db_edges.get(sid, "")
            if pid and pid in entries_by_sid and pid != sid:
                parent_of[sid] = pid
            fk_id = ent.forked_from_id
            if fk_id and fk_id in entries_by_sid and fk_id != sid:
                fork_parent_of[sid] = fk_id

        def find_root(sid: str) -> str:
            seen: set[str] = set()
            curr = sid
            while curr in parent_of and curr not in seen:
                seen.add(curr)
                curr = parent_of[curr]
            return curr

        # Track raw file- and step-level model_provider diversity per session_id so mixed-provider duplicate or transitioned rollouts never cross-contaminate
        file_provs_by_sid: dict[str, set[str]] = defaultdict(set)
        for r_ent in scanned_entries:
            ent_provs: set[str] = {p.strip().lower() for p in r_ent.providers_seen if p.strip()}
            if r_ent.model_provider.strip():
                ent_provs.add(r_ent.model_provider.strip().lower())
            for st_r in r_ent.steps:
                sp_r = str(st_r[11]).strip().lower() if len(st_r) > 11 else ""
                ent_provs.add(sp_r)
            for rl_r in r_ent.rate_limits.values():
                rp_r = str(rl_r.get("model_provider") or "").strip().lower()
                ent_provs.add(rp_r)
            if not ent_provs:
                ent_provs.add("")
            if r_ent.session_id:
                file_provs_by_sid[r_ent.session_id].update(ent_provs)

        def _unmixed_session_provider(sid_q: str) -> str:
            """Return unambiguous explicit provider for sid_q only when its rollout files do not conflict."""
            provs = file_provs_by_sid.get(sid_q, set())
            non_empty = {p for p in provs if p}
            if len(non_empty) > 1:
                return ""
            if any(p != "openai" for p in non_empty):
                return next(iter(non_empty)) if "" not in provs else ""
            if len(non_empty) == 1 and "" not in provs:
                return next(iter(non_empty))
            # If any file omitted provider while another had an explicit provider, do not promote missing-provider files from sibling files
            if sid_q in db_rows and db_rows[sid_q].get("model_provider"):
                return str(db_rows[sid_q].get("model_provider") or "").strip()
            return ""

        def classify_provider_provenance(sid: str, direct_prov: str = "") -> str:
            """Return 'official', 'third_party', or 'unknown' strictly from file/step-level & unambiguous lineage."""
            cand_prov = (direct_prov or "").strip()
            if not cand_prov:
                cand_prov = _unmixed_session_provider(sid)
            curr = sid
            seen_p: set[str] = {sid}
            while not cand_prov:
                nxt = parent_of.get(curr) or fork_parent_of.get(curr) or db_edges.get(curr) or ""
                if not nxt or nxt in seen_p:
                    break
                seen_p.add(nxt)
                anc_p = _unmixed_session_provider(nxt)
                if anc_p:
                    cand_prov = anc_p
                    break
                curr = nxt
            low_p = cand_prov.lower()
            if low_p == "openai":
                return "official"
            if low_p:
                return "third_party"
            return "unknown"

        # Deduplicate replayed ancestor step prefixes in forked sessions (preserving model/ms/sig identity)
        def _fork_step_identity(s: tuple[Any, ...]) -> tuple[Any, ...]:
            ep = int(s[0])
            ep_ms = int(s[7]) if len(s) > 7 and s[7] else ep * 1000
            tsig = tuple(s[9]) if len(s) > 9 and isinstance(s[9], (list, tuple)) else ()
            return (ep_ms, str(s[1]), int(s[2]), int(s[3]), int(s[4]), int(s[5]), int(s[6]), tsig)

        raw_step_counts_by_sid: dict[str, Counter[tuple[Any, ...]]] = {}
        for sid, ent in entries_by_sid.items():
            raw_step_counts_by_sid[sid] = Counter(_fork_step_identity(s) for s in ent.steps)

        effective_steps_by_sid: dict[str, list[tuple[Any, ...]]] = {}
        for sid, ent in entries_by_sid.items():
            if sid not in fork_parent_of:
                effective_steps_by_sid[sid] = ent.steps
                continue
            anc_budget: Counter[tuple[Any, ...]] = Counter()
            curr_fk = fork_parent_of.get(sid, "")
            seen_fk: set[str] = {sid}
            while curr_fk and curr_fk not in seen_fk:
                seen_fk.add(curr_fk)
                anc_cnt = raw_step_counts_by_sid.get(curr_fk)
                if anc_cnt:
                    for k_st, cnt_v in anc_cnt.items():
                        if cnt_v > anc_budget[k_st]:
                            anc_budget[k_st] = cnt_v
                curr_fk = fork_parent_of.get(curr_fk, "")
            deduped: list[tuple[Any, ...]] = []
            in_replay_prefix = True
            for st_tup in ent.steps:
                if in_replay_prefix:
                    k_st = _fork_step_identity(st_tup)
                    if anc_budget[k_st] > 0:
                        anc_budget[k_st] -= 1
                        continue
                    in_replay_prefix = False
                deduped.append(st_tup)
            effective_steps_by_sid[sid] = deduped

        # Merge rate_limits across ALL scanned rollouts (independent of 4096-entry LRU & strictly per-observation provenance)
        merged_rate_limits: dict[str, dict[str, Any]] = {}
        for r_ent in scanned_entries:
            if not r_ent.rate_limits:
                continue
            for lid, rl_rec in r_ent.rate_limits.items():
                rl_prov = str(rl_rec.get("model_provider") or "").strip()
                prov_cls = classify_provider_provenance(r_ent.session_id, rl_prov)
                if prov_cls == "third_party":
                    continue
                src_rank = 2 if prov_cls == "official" else 1
                cand_rl = dict(rl_rec)
                cand_rl["archived_file"] = bool(r_ent.archived_file)
                cand_rl["source_rank"] = src_rank
                if _should_replace_codex_rate_limit(merged_rate_limits.get(lid), cand_rl):
                    merged_rate_limits[lid] = cand_rl

        quota_source = "rollout_jsonl" if merged_rate_limits else "none"
        is_official_cfg = (default_provider or "").strip().lower() in ("", "openai")
        rpc_rate_limits = self._get_rpc_rate_limits(
            force_refresh=refresh_quota,
            is_official_provider=is_official_cfg,
            now_sec=now_sec,
        )
        if self.cache_path and self._rpc_cache_dirty:
            with self._lock:
                if self._rpc_cache_dirty:
                    self._save_disk_cache()
        if rpc_rate_limits:
            for lid, rl_rec in rpc_rate_limits.items():
                if _should_replace_codex_rate_limit(merged_rate_limits.get(lid), rl_rec):
                    merged_rate_limits[lid] = rl_rec
                    quota_source = "app_server_rpc"

        all_epochs = [s[0] for steps_l in effective_steps_by_sid.values() for s in steps_l]
        timeline_start, bucket_sec, num_buckets = _timeline_grid(all_epochs, win_key, now_sec)
        bucket_by_root: list[dict[str, float]] = [defaultdict(float) for _ in range(num_buckets)]
        bucket_totals: list[dict[str, Any]] = [
            {
                "ts": timeline_start + i * bucket_sec,
                "in_tokens": 0,
                "cache_tokens": 0,
                "out_tokens": 0,
                "weighted": 0.0,
                "calls": 0,
            }
            for i in range(num_buckets)
        ]
        global_models: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "in_tokens": 0,
                "cache_tokens": 0,
                "out_tokens": 0,
                "reasoning_tokens": 0,
                "weighted": 0.0,
                "est_cost_usd": 0.0,
                "calls": 0,
            }
        )

        root_children: dict[str, list[str]] = defaultdict(list)
        nodes: dict[str, dict[str, Any]] = {}

        for sid, ent in entries_by_sid.items():
            rid = find_root(sid)
            if sid != rid:
                root_children[rid].append(sid)

            db_r = db_rows.get(sid, {})
            win_in = win_cache = win_out = win_reason = win_calls = 0
            win_w = 0.0
            win_cost = 0.0
            all_in = all_cache = all_out = all_reason = all_calls = 0
            all_w = 0.0
            all_cost = 0.0
            rate_15m = 0.0
            cut_15m = now_sec - 900

            per_model: dict[str, dict[str, Any]] = defaultdict(
                lambda: {
                    "in_tokens": 0,
                    "cache_tokens": 0,
                    "out_tokens": 0,
                    "reasoning_tokens": 0,
                    "weighted": 0.0,
                    "est_cost_usd": 0.0,
                    "calls": 0,
                }
            )

            eff_steps = effective_steps_by_sid.get(sid, ent.steps)
            for st_row in eff_steps:
                ep, mod, u_in, c_in, out_tok, r_tok, step_ctx = st_row[:7]
                w = codex_weighted_equiv(mod, u_in, c_in, out_tok, step_ctx)
                cost = estimate_codex_cost_usd(mod, u_in, c_in, out_tok, step_ctx)
                all_in += u_in
                all_cache += c_in
                all_out += out_tok
                all_reason += r_tok
                all_w += w
                all_cost += cost
                all_calls += 1
                if ep >= cut_15m:
                    rate_15m += w
                if ep >= cutoff:
                    win_in += u_in
                    win_cache += c_in
                    win_out += out_tok
                    win_reason += r_tok
                    win_w += w
                    win_cost += cost
                    win_calls += 1

                    pm = per_model[mod]
                    pm["in_tokens"] += u_in
                    pm["cache_tokens"] += c_in
                    pm["out_tokens"] += out_tok
                    pm["reasoning_tokens"] += r_tok
                    pm["weighted"] += w
                    pm["est_cost_usd"] += cost
                    pm["calls"] += 1

                    gm = global_models[mod]
                    gm["in_tokens"] += u_in
                    gm["cache_tokens"] += c_in
                    gm["out_tokens"] += out_tok
                    gm["reasoning_tokens"] += r_tok
                    gm["weighted"] += w
                    gm["est_cost_usd"] += cost
                    gm["calls"] += 1

                if ep >= timeline_start:
                    b_idx = min(num_buckets - 1, max(0, (ep - timeline_start) // bucket_sec))
                    bt = bucket_totals[b_idx]
                    bt["in_tokens"] += u_in
                    bt["cache_tokens"] += c_in
                    bt["out_tokens"] += out_tok
                    bt["weighted"] += w
                    bt["calls"] += 1
                    bucket_by_root[b_idx][rid] += w

            cwd = ent.cwd or str(db_r.get("cwd") or "")
            ws_short = os.path.basename(cwd.rstrip("/")) if cwd else ""
            raw_title = (
                idx_names.get(sid)
                or sanitize_preview(str(db_r.get("title") or ""))
                or sanitize_preview(str(db_r.get("first_user_message") or ""))
                or ent.first_prompt
            )
            nick = ent.agent_nickname or str(db_r.get("agent_nickname") or "")
            apath = ent.agent_path or str(db_r.get("agent_path") or "")
            agent_name = nick or (os.path.basename(apath) if apath else "subagent")
            title = raw_title or (f"{agent_name} ({sid[:6]})" if sid != rid else f"Codex {sid[:8]}")

            first_ep = min((s[0] for s in eff_steps), default=int(db_r.get("created_at") or 0))
            last_step_ep = max((s[0] for s in eff_steps), default=0)
            last_ep = max(last_step_ep, int(ent.mtime_ns // 1_000_000_000))
            recent_write = 0 <= (now_sec - int(ent.mtime_ns // 1_000_000_000)) <= 180
            is_active = (sid in active_locks) or recent_write

            nodes[sid] = {
                "id": sid,
                "root_id": rid,
                "parent_id": parent_of.get(sid, ""),
                "nesting_depth": ent.depth,
                "agent_name": agent_name,
                "title": title,
                "preview": ent.first_prompt or sanitize_preview(str(db_r.get("first_user_message") or "")),
                "workspace_short": ws_short,
                "workspace_path": cwd,
                "model_provider": ent.model_provider or str(db_r.get("model_provider") or default_provider),
                "archived": bool(ent.archived_file or db_r.get("archived")),
                "is_active": is_active,
                "first_step_epoch": first_ep,
                "last_active_epoch": last_ep,
                "last_context_tokens": ent.last_context_tokens,
                "peak_context_tokens": ent.peak_context_tokens,
                "context_sparkline": list(ent.context_history),
                "rate_15m_weighted": rate_15m,
                "win": {
                    "in_tokens": win_in,
                    "cache_tokens": win_cache,
                    "out_tokens": win_out,
                    "reasoning_tokens": win_reason,
                    "gross_tokens": win_in + win_cache + win_out,
                    "billable_tokens": win_in + win_out,
                    "weighted": round(win_w, 1),
                    "est_cost_usd": round(win_cost, 4),
                    "calls": win_calls,
                },
                "all": {
                    "in_tokens": all_in,
                    "cache_tokens": all_cache,
                    "out_tokens": all_out,
                    "reasoning_tokens": all_reason,
                    "gross_tokens": all_in + all_cache + all_out,
                    "billable_tokens": all_in + all_out,
                    "weighted": round(all_w, 1),
                    "est_cost_usd": round(all_cost, 4),
                    "calls": all_calls,
                },
                "models": dict(per_model),
            }

        threads: list[dict[str, Any]] = []
        tot_w_in = tot_w_cache = tot_w_out = tot_w_reason = tot_w_calls = 0
        tot_w_weighted = 0.0
        tot_w_cost = 0.0
        tot_all_cost = 0.0
        tot_all_gross = 0
        tot_all_calls = 0

        root_ids = {n["root_id"] for n in nodes.values()}
        for rid in root_ids:
            self_n = nodes.get(rid)
            c_ids = root_children.get(rid, [])
            fam = ([self_n] if self_n else []) + [nodes[c] for c in c_ids if c in nodes]
            if not fam:
                continue
            launches = sorted({launch for node in fam for launch in entries_by_sid[node["id"]].colab_launches})
            if not launches and sum(n["all"]["calls"] for n in fam) == 0 and not any(n["is_active"] for n in fam):
                continue

            fw_in = sum(n["win"]["in_tokens"] for n in fam)
            fw_cache = sum(n["win"]["cache_tokens"] for n in fam)
            fw_out = sum(n["win"]["out_tokens"] for n in fam)
            fw_reason = sum(n["win"]["reasoning_tokens"] for n in fam)
            fw_calls = sum(n["win"]["calls"] for n in fam)
            fw_w = sum(n["win"]["weighted"] for n in fam)
            fw_cost = sum(n["win"]["est_cost_usd"] for n in fam)

            fa_in = sum(n["all"]["in_tokens"] for n in fam)
            fa_cache = sum(n["all"]["cache_tokens"] for n in fam)
            fa_out = sum(n["all"]["out_tokens"] for n in fam)
            fa_reason = sum(n["all"]["reasoning_tokens"] for n in fam)
            fa_calls = sum(n["all"]["calls"] for n in fam)
            fa_w = sum(n["all"]["weighted"] for n in fam)
            fa_cost = sum(n["all"]["est_cost_usd"] for n in fam)

            sub_all_w = sum(nodes[c]["all"]["weighted"] for c in c_ids if c in nodes)

            fam_models: dict[str, dict[str, Any]] = defaultdict(
                lambda: {
                    "in_tokens": 0,
                    "cache_tokens": 0,
                    "out_tokens": 0,
                    "reasoning_tokens": 0,
                    "weighted": 0.0,
                    "est_cost_usd": 0.0,
                    "calls": 0,
                }
            )
            for n in fam:
                for mod, mv in n["models"].items():
                    fm = fam_models[mod]
                    fm["in_tokens"] += mv["in_tokens"]
                    fm["cache_tokens"] += mv["cache_tokens"]
                    fm["out_tokens"] += mv["out_tokens"]
                    fm["reasoning_tokens"] += mv["reasoning_tokens"]
                    fm["weighted"] += mv["weighted"]
                    fm["est_cost_usd"] += mv["est_cost_usd"]
                    fm["calls"] += mv["calls"]

            models_list = sorted(
                [
                    {
                        "model": mod,
                        "in_tokens": mv["in_tokens"],
                        "cache_tokens": mv["cache_tokens"],
                        "out_tokens": mv["out_tokens"],
                        "reasoning_tokens": mv["reasoning_tokens"],
                        "weighted": round(mv["weighted"], 1),
                        "est_cost_usd": round(mv["est_cost_usd"], 4),
                        "calls": mv["calls"],
                    }
                    for mod, mv in fam_models.items()
                ],
                key=lambda x: x["weighted"],
                reverse=True,
            )

            children_detail = sorted(
                [
                    {
                        "id": nodes[c]["id"],
                        "agent_name": nodes[c]["agent_name"],
                        "title": nodes[c]["title"],
                        "nesting_depth": max(1, nodes[c]["nesting_depth"]),
                        "last_active_epoch": nodes[c]["last_active_epoch"],
                        "last_context_tokens": nodes[c]["last_context_tokens"],
                        "is_running": (live["threads"][c]["status"] == "active" and not live["threads"][c]["flags"])
                        if c in live["threads"] else None,
                        "win": nodes[c]["win"],
                        "all": nodes[c]["all"],
                        "top_model": max(
                            nodes[c]["models"].items(),
                            key=lambda kv: kv[1]["weighted"],
                            default=("—", {}),
                        )[0]
                        if nodes[c]["models"]
                        else "—",
                    }
                    for c in c_ids
                    if c in nodes and (nodes[c]["all"]["calls"] > 0 or nodes[c]["is_active"])
                ],
                key=lambda x: (x["win"]["weighted"], x["all"]["weighted"]),
                reverse=True,
            )

            base = self_n or fam[0]
            prompt_sum = fw_in + fw_cache
            cache_hit = (fw_cache / prompt_sum) if prompt_sum > 0 else 0.0
            rate_15m = sum(n["rate_15m_weighted"] for n in fam) / 15.0

            tot_w_in += fw_in
            tot_w_cache += fw_cache
            tot_w_out += fw_out
            tot_w_reason += fw_reason
            tot_w_calls += fw_calls
            tot_w_weighted += fw_w
            tot_w_cost += fw_cost
            tot_all_cost += fa_cost
            tot_all_gross += fa_in + fa_cache + fa_out
            tot_all_calls += fa_calls

            threads.append(
                {
                    "id": rid,
                    "short_id": rid[:8],
                    "title": base["title"],
                    "preview": base["preview"],
                    "workspace_short": base["workspace_short"],
                    "workspace_path": base["workspace_path"],
                    "model_provider": base["model_provider"],
                    "colab_launches": launches,
                    "archived": base["archived"],
                    "resume_cmd": f"codex resume {rid}",
                    "is_active": any(n["is_active"] for n in fam),
                    "first_active_epoch": min((n["first_step_epoch"] for n in fam if n["first_step_epoch"] > 0), default=0),
                    "last_active_epoch": max((n["last_active_epoch"] for n in fam), default=0),
                    "current_context_tokens": base["last_context_tokens"],
                    "peak_context_tokens": max((n["peak_context_tokens"] for n in fam), default=0),
                    "context_sparkline": base["context_history"] if "context_history" in base else base["context_sparkline"],
                    "burn_rate_per_min": round(rate_15m, 1),
                    "subagent_count": len(children_detail),
                    "subagent_all_share": round(sub_all_w / fa_w, 4) if fa_w > 0 else 0.0,
                    "cache_hit_rate": round(cache_hit, 4),
                    "win": {
                        "in_tokens": fw_in,
                        "cache_tokens": fw_cache,
                        "out_tokens": fw_out,
                        "reasoning_tokens": fw_reason,
                        "gross_tokens": fw_in + fw_cache + fw_out,
                        "billable_tokens": fw_in + fw_out,
                        "weighted": round(fw_w, 1),
                        "est_cost_usd": round(fw_cost, 4),
                        "calls": fw_calls,
                    },
                    "all": {
                        "in_tokens": fa_in,
                        "cache_tokens": fa_cache,
                        "out_tokens": fa_out,
                        "reasoning_tokens": fa_reason,
                        "gross_tokens": fa_in + fa_cache + fa_out,
                        "billable_tokens": fa_in + fa_out,
                        "weighted": round(fa_w, 1),
                        "est_cost_usd": round(fa_cost, 4),
                        "calls": fa_calls,
                    },
                    "models": models_list,
                    "children": children_detail[:100],
                }
            )

        for t in threads:
            w = t["win"]["weighted"]
            t["win"]["share"] = round(w / tot_w_weighted, 4) if tot_w_weighted > 0 else 0.0

        threads.sort(
            key=lambda x: (x["win"]["weighted"], 1 if x["is_active"] else 0, x["all"]["weighted"]),
            reverse=True,
        )

        top_ids = [t["id"] for t in threads[:6] if t["win"]["weighted"] > 0 or win_key == "all"]
        id_to_title = {t["id"]: t["title"] for t in threads}
        for i, bt in enumerate(bucket_totals):
            by_r = bucket_by_root[i]
            breakdown: dict[str, float] = {}
            other = 0.0
            for rk, val in by_r.items():
                if rk in top_ids:
                    breakdown[rk] = round(val, 1)
                else:
                    other += val
            if other > 0:
                breakdown["__other__"] = round(other, 1)
            bt["weighted"] = round(bt["weighted"], 1)
            bt["by_thread"] = breakdown

        models_summary = sorted(
            [
                {
                    "model": mod,
                    "in_tokens": mv["in_tokens"],
                    "cache_tokens": mv["cache_tokens"],
                    "out_tokens": mv["out_tokens"],
                    "reasoning_tokens": mv["reasoning_tokens"],
                    "gross_tokens": mv["in_tokens"] + mv["cache_tokens"] + mv["out_tokens"],
                    "weighted": round(mv["weighted"], 1),
                    "est_cost_usd": round(mv["est_cost_usd"], 4),
                    "share": round(mv["weighted"] / tot_w_weighted, 4) if tot_w_weighted > 0 else 0.0,
                    "calls": mv["calls"],
                }
                for mod, mv in global_models.items()
            ],
            key=lambda x: x["weighted"],
            reverse=True,
        )

        openai_steps: list[tuple[Any, ...]] = []
        unknown_provider_epochs: list[int] = []
        for sid in entries_by_sid:
            eff_steps = effective_steps_by_sid.get(sid, [])
            for st_item in eff_steps:
                st_prov = str(st_item[11]).strip() if len(st_item) > 11 else ""
                prov_cls = classify_provider_provenance(sid, st_prov)
                if prov_cls == "official":
                    openai_steps.append(st_item)
                elif prov_cls == "unknown":
                    unknown_provider_epochs.append(
                        int(st_item[7]) if len(st_item) > 7 and st_item[7] else int(st_item[0]) * 1000
                    )

        quota_summary = _build_codex_quota_summary(
            merged_rate_limits,
            openai_steps,
            now_sec,
            default_provider,
            quota_source,
            unknown_provider_epochs=unknown_provider_epochs,
        )

        active_threads = [t for t in threads if t["is_active"]]
        g_prompt = tot_w_in + tot_w_cache
        g_hit = (tot_w_cache / g_prompt) if g_prompt > 0 else 0.0

        return {
            "available": len(threads) > 0 or pruned_count > 0 or quota_summary["available"],
            "activity": external_activity("Codex", nodes, active_locks, now_sec, live),
            "threads_complete": live["threads_complete"],
            "commands_complete": live["commands_complete"],
            "model_provider": default_provider or "openai",
            "default_model": default_model,
            "ps_running_processes": ps_procs,
            "quota": quota_summary,
            "summary": {
                "root_thread_count": len(threads),
                "active_terminal_count": len(active_threads),
                "total_subagent_runs": sum(t["subagent_count"] for t in threads),
                "active_context_sum": sum(t["current_context_tokens"] for t in active_threads),
                "max_active_context": max((t["current_context_tokens"] for t in active_threads), default=0),
                "in_tokens": tot_w_in,
                "cache_tokens": tot_w_cache,
                "out_tokens": tot_w_out,
                "reasoning_tokens": tot_w_reason,
                "gross_tokens": tot_w_in + tot_w_cache + tot_w_out,
                "billable_tokens": tot_w_in + tot_w_out,
                "weighted_tokens": round(tot_w_weighted, 1),
                "est_cost_usd": round(tot_w_cost, 4),
                "all_est_cost_usd": round(tot_all_cost, 4),
                "all_gross_tokens": tot_all_gross,
                "all_calls": tot_all_calls,
                "calls": tot_w_calls,
                "cache_hit_rate": round(g_hit, 4),
                "usd_to_hkd": USD_TO_HKD_RATE,
            },
            "archived_db_only": {
                "count": pruned_count,
                "total_tokens": pruned_tokens,
                "latest_epoch": pruned_latest,
                "by_model": dict(pruned_by_model),
                "top_threads": pruned_top[:12],
            },
            "diagnostics": self._build_diagnostics(threads, quota_summary),
            "timeline": {
                "bucket_seconds": bucket_sec,
                "series": [{"id": tid, "title": id_to_title.get(tid, tid[:8])} for tid in top_ids],
                "buckets": bucket_totals,
            },
            "models": models_summary,
            "threads": threads,
        }

    @staticmethod
    def _build_diagnostics(
        threads: list[dict[str, Any]],
        quota: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        alerts: list[dict[str, Any]] = []
        q = quota if isinstance(quota, dict) else {}
        if q.get("available") and q.get("is_official_provider", True):
            active_buckets = [
                b
                for b in (q.get("buckets") or [])
                if not b.get("is_stale_reset") and b.get("remaining_percent") is not None
            ]
            main_active = [b for b in active_buckets if b.get("is_main_pool")]
            pool_buckets = main_active or active_buckets
            low_b = min(
                pool_buckets,
                key=lambda b: float(b.get("remaining_percent", 100.0)),
                default=None,
            )
            if low_b is not None:
                rem_pct = float(low_b.get("remaining_percent", 100.0))
                if q.get("rate_limit_reached") or rem_pct <= 5.0:
                    alerts.append(
                        {
                            "severity": "high",
                            "kind": "codex_quota_critical",
                            "title": f"Codex {q.get('plan_label') or '订阅'} {low_b.get('label')} 仅剩 {rem_pct:.1f}%",
                            "detail": "当前周期官方订阅配额即将触顶或已触发限流，建议控速、收敛并发子代理或等待窗口重置。",
                        }
                    )
                elif rem_pct <= 20.0:
                    alerts.append(
                        {
                            "severity": "medium",
                            "kind": "codex_quota_low",
                            "title": f"Codex {q.get('plan_label') or '订阅'} {low_b.get('label')} 余量偏低 ({rem_pct:.1f}%)",
                            "detail": "当前周期已消耗超过 80% 配额，大规模任务请注意单步上下文体积与子代理扇出。",
                        }
                    )
        bloated = [t for t in threads if t["is_active"] and t["current_context_tokens"] >= 180_000]
        bloated.sort(key=lambda t: t["current_context_tokens"], reverse=True)
        if bloated:
            names = "、".join(f"{t['title']} ({t['current_context_tokens'] / 1000:.0f}K)" for t in bloated[:3])
            alerts.append(
                {
                    "severity": "high",
                    "kind": "codex_context_bloat",
                    "title": f"{len(bloated)} 个活跃 Codex 会话单步上下文已超 180K",
                    "detail": f"会话 {names} 接近 GPT-6 272K 长上下文加价阈值（超 272K 后输入 2x、输出 1.5x 计费），建议及时 /compact 或新开会话。",
                }
            )
        long_ctx = [
            t for t in threads
            if t["win"]["calls"] > 0 and t["peak_context_tokens"] > 272_000
        ]
        if long_ctx and not bloated:
            names = "、".join(f"{t['title']} (峰值 {t['peak_context_tokens'] / 1000:.0f}K)" for t in long_ctx[:3])
            alerts.append(
                {
                    "severity": "medium",
                    "kind": "codex_long_context",
                    "title": f"{len(long_ctx)} 个 Codex 会话窗口内触发了 >272K 长上下文计费",
                    "detail": f"{names} 的单步 Prompt 曾超过 272K 阈值，已按 GPT-6 长上下文 2x/1.5x 标准费率纳入 API 等值统计。",
                }
            )
        return alerts

    @staticmethod
    def _empty_payload(win_key: str, now_sec: int) -> dict[str, Any]:
        return {
            "available": False,
            "model_provider": "",
            "default_model": "",
            "ps_running_processes": 0,
            "quota": _empty_codex_quota(),
            "summary": {
                "root_thread_count": 0,
                "active_terminal_count": 0,
                "total_subagent_runs": 0,
                "active_context_sum": 0,
                "max_active_context": 0,
                "in_tokens": 0,
                "cache_tokens": 0,
                "out_tokens": 0,
                "reasoning_tokens": 0,
                "gross_tokens": 0,
                "billable_tokens": 0,
                "weighted_tokens": 0.0,
                "est_cost_usd": 0.0,
                "all_est_cost_usd": 0.0,
                "all_gross_tokens": 0,
                "all_calls": 0,
                "calls": 0,
                "cache_hit_rate": 0.0,
                "usd_to_hkd": USD_TO_HKD_RATE,
            },
            "archived_db_only": {"count": 0, "total_tokens": 0, "latest_epoch": 0, "by_model": {}, "top_threads": []},
            "diagnostics": [],
            "timeline": {"bucket_seconds": 600, "series": [], "buckets": []},
            "models": [],
            "threads": [],
        }


# ---------------------------------------------------------------------------
# DeepSeek Harness Collector (~/.dsh)
# ---------------------------------------------------------------------------


@dataclass
class _DeepSeekSessionParsed:
    path: str
    folder_id: str
    turn_running: bool | None = None
    colab_launches: list[tuple[str, int]] = field(default_factory=list)
    mtime_ns: int = 0
    size: int = 0
    ino: int = 0
    offset: int = 0
    session_id: str = ""
    parent_id: str = ""
    depth: int = 0
    cwd: str = ""
    title: str = ""
    created_epoch: int = 0
    default_model: str = "deepseek-flash"
    provider: str = "deepseek-account"
    subagent_catalog: dict[str, dict[str, str]] = field(default_factory=dict)
    # Step: (epoch, model, uncached_in, cache_read, out_tok, cache_write, cost_usd, cost_cny, is_peak, step_ctx)
    steps: list[tuple[int, str, int, int, int, int, float, float, bool, int]] = field(default_factory=list)
    last_context_tokens: int = 0
    peak_context_tokens: int = 0
    context_history: list[int] = field(default_factory=list)


def _canon_dsh_id(raw_id: str) -> str:
    s = (raw_id or "").strip()
    if s.startswith("session-"):
        return s[8:]
    return s


class DeepSeekCollector:
    """Incrementally collects DeepSeek Harness (~/.dsh) session token usage & peak/off-peak cost."""

    WINDOWS = {
        "1h": 3600,
        "5h": 5 * 3600,
        "24h": 24 * 3600,
        "7d": 7 * 86400,
        "all": 0,
    }

    def __init__(
        self,
        dsh_dir: str | None = None,
        zstd_bin: str | None = None,
        cache_path: str | None = None,
    ) -> None:
        self.dsh_dir = dsh_dir or os.path.join(os.path.expanduser("~"), ".dsh")
        self.zstd_bin = zstd_bin or shutil.which("zstd") or (
            "/opt/homebrew/bin/zstd" if os.path.exists("/opt/homebrew/bin/zstd") else ""
        )
        self.cache_path = cache_path
        self._lock = threading.Lock()
        self._session_cache: OrderedDict[str, _DeepSeekSessionParsed] = OrderedDict()
        self._projcache_cache: OrderedDict[str, tuple[int, int, dict[str, Any]]] = OrderedDict()
        self._disk_cache_loaded: bool = False
        self._cache_dirty: bool = False
        self._ws_cache: tuple[int, int, set[str], set[str]] | None = None

    def _load_disk_cache(self) -> None:
        if self._disk_cache_loaded:
            return
        self._disk_cache_loaded = True
        if not self.cache_path or not os.path.isfile(self.cache_path):
            return
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        if not isinstance(raw, dict) or raw.get("version") != _DSH_CACHE_VERSION:
            return
        sess_map = raw.get("sessions")
        if isinstance(sess_map, dict):
            for p, rec in sess_map.items():
                if not isinstance(rec, dict):
                    continue
                try:
                    raw_cat = rec.get("subagent_catalog") or {}
                    clean_cat: dict[str, dict[str, str]] = {}
                    if isinstance(raw_cat, dict):
                        for cid, meta in raw_cat.items():
                            if isinstance(meta, dict):
                                clean_cat[str(cid)] = {
                                    "name": str(meta.get("name") or ""),
                                    "label": sanitize_preview(str(meta.get("label") or "")),
                                }
                    steps = [
                        (
                            int(s[0]),
                            str(s[1]),
                            int(s[2]),
                            int(s[3]),
                            int(s[4]),
                            int(s[5]),
                            float(s[6]),
                            float(s[7]),
                            bool(s[8]),
                            int(s[9]),
                        )
                        for s in (rec.get("steps") or [])
                        if isinstance(s, (list, tuple)) and len(s) >= 10
                    ]
                    ps = _DeepSeekSessionParsed(
                        path=str(rec.get("path") or p),
                        folder_id=str(rec.get("folder_id") or ""),
                        turn_running=rec.get("turn_running"),
                        mtime_ns=int(rec.get("mtime_ns") or 0),
                        size=int(rec.get("size") or 0),
                        ino=int(rec.get("ino") or 0),
                        offset=int(rec.get("offset") or 0),
                        session_id=str(rec.get("session_id") or ""),
                        parent_id=str(rec.get("parent_id") or ""),
                        depth=int(rec.get("depth") or 0),
                        cwd=str(rec.get("cwd") or ""),
                        title=sanitize_preview(str(rec.get("title") or "")),
                        created_epoch=int(rec.get("created_epoch") or 0),
                        default_model=str(rec.get("default_model") or "deepseek-flash"),
                        provider=str(rec.get("provider") or "deepseek-account"),
                        subagent_catalog=clean_cat,
                        colab_launches=[(str(name), int(epoch)) for name, epoch in rec.get("colab_launches", [])],
                        steps=steps,
                        last_context_tokens=int(rec.get("last_context_tokens") or 0),
                        peak_context_tokens=int(rec.get("peak_context_tokens") or 0),
                        context_history=[int(x) for x in (rec.get("context_history") or [])[-30:]],
                    )
                    lru_set(self._session_cache, str(p), ps, _EXT_CACHE_MAX_ENTRIES)
                except Exception:
                    continue
        pc_map = raw.get("projcache")
        if isinstance(pc_map, dict):
            for p, rec in pc_map.items():
                if not isinstance(rec, (list, tuple)) or len(rec) < 3 or not isinstance(rec[2], dict):
                    continue
                try:
                    info = {
                        "cwd": str(rec[2].get("cwd") or ""),
                        "title": sanitize_preview(str(rec[2].get("title") or "")),
                        "model": str(rec[2].get("model") or ""),
                        "provider": str(rec[2].get("provider") or ""),
                    }
                    lru_set(
                        self._projcache_cache,
                        str(p),
                        (int(rec[0]), int(rec[1]), info),
                        _EXT_CACHE_MAX_ENTRIES,
                    )
                except Exception:
                    continue

    def _save_disk_cache(self) -> None:
        if not self.cache_path:
            return
        sess_out: dict[str, dict[str, Any]] = {}
        for p, ps in self._session_cache.items():
            clean_cat = {
                cid: {
                    "name": str(meta.get("name") or ""),
                    "label": sanitize_preview(str(meta.get("label") or "")),
                }
                for cid, meta in (ps.subagent_catalog or {}).items()
            }
            sess_out[p] = {
                "path": ps.path,
                "folder_id": ps.folder_id,
                "mtime_ns": ps.mtime_ns,
                "size": ps.size,
                "ino": ps.ino,
                "offset": ps.offset,
                "session_id": ps.session_id,
                "parent_id": ps.parent_id,
                "depth": ps.depth,
                "turn_running": ps.turn_running,
                "cwd": ps.cwd,
                "title": sanitize_preview(ps.title),
                "created_epoch": ps.created_epoch,
                "default_model": ps.default_model,
                "provider": ps.provider,
                "subagent_catalog": clean_cat,
                "colab_launches": ps.colab_launches,
                "steps": [list(s) for s in ps.steps],
                "last_context_tokens": ps.last_context_tokens,
                "peak_context_tokens": ps.peak_context_tokens,
                "context_history": list(ps.context_history[-30:]),
            }
        pc_out: dict[str, list[Any]] = {}
        for p, (mns, sz, info) in self._projcache_cache.items():
            pc_out[p] = [
                int(mns),
                int(sz),
                {
                    "cwd": str(info.get("cwd") or ""),
                    "title": sanitize_preview(str(info.get("title") or "")),
                    "model": str(info.get("model") or ""),
                    "provider": str(info.get("provider") or ""),
                },
            ]
        _atomic_write_json_0600(
            self.cache_path,
            {"version": _DSH_CACHE_VERSION, "sessions": sess_out, "projcache": pc_out},
        )
        self._cache_dirty = False

    def _load_workspace_flags(self) -> tuple[set[str], set[str]]:
        ws_p = os.path.join(self.dsh_dir, "storages", "workspace.json")
        try:
            st = os.stat(ws_p)
        except OSError:
            return set(), set()
        if self._ws_cache and self._ws_cache[0] == st.st_mtime_ns and self._ws_cache[1] == st.st_size:
            return self._ws_cache[2], self._ws_cache[3]
        archived: set[str] = set()
        pinned: set[str] = set()
        try:
            with open(ws_p, "r", encoding="utf-8", errors="replace") as f:
                obj = json.load(f)
            g = obj.get("global") or {}
            for s in g.get("archivedSessionIds") or []:
                archived.add(_canon_dsh_id(str(s)))
            for s in g.get("pinnedSessionIds") or []:
                pinned.add(_canon_dsh_id(str(s)))
        except Exception:
            pass
        self._ws_cache = (st.st_mtime_ns, st.st_size, archived, pinned)
        return archived, pinned

    def _load_projcache(self) -> dict[str, dict[str, Any]]:
        pc_dir = os.path.join(self.dsh_dir, "storages", "session_projcache", "sessions")
        out: dict[str, dict[str, Any]] = {}
        if not os.path.isdir(pc_dir):
            if self._projcache_cache:
                self._projcache_cache.clear()
                self._cache_dirty = True
            return out
        seen_pc_paths: set[str] = set()
        for p in glob.glob(os.path.join(pc_dir, "*.json")):
            seen_pc_paths.add(p)
            try:
                st = os.stat(p)
            except OSError:
                continue
            cached = lru_get(self._projcache_cache, p, None)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                info = cached[2]
            else:
                info = {}
                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        obj = json.load(f)
                    rec = obj.get("record") or {}
                    ident = rec.get("identity") or {}
                    rows = rec.get("rows") or {}
                    ms = ((rows.get("modelSelection") or {}).get("val") or {}).get("lastUsed") or {}
                    info = {
                        "cwd": str(ident.get("cwd") or ((rows.get("workingDirectory") or {}).get("val") or "")),
                        "title": sanitize_preview(str(((rows.get("title") or {}).get("val") or ""))),
                        "model": str(ms.get("model") or ""),
                        "provider": str(ms.get("provider") or ""),
                    }
                except Exception:
                    pass
                lru_set(self._projcache_cache, p, (st.st_mtime_ns, st.st_size, info), _EXT_CACHE_MAX_ENTRIES)
                self._cache_dirty = True
            raw_id = os.path.basename(p)[:-5]
            out[_canon_dsh_id(raw_id)] = info
        for stale_p in [k for k in list(self._projcache_cache.keys()) if k not in seen_pc_paths]:
            self._projcache_cache.pop(stale_p, None)
            self._cache_dirty = True
        return out

    def _parse_session_file(self, path: str, folder_id: str, is_zstd: bool) -> _DeepSeekSessionParsed | None:
        try:
            st = os.stat(path)
        except OSError:
            return None

        cached = lru_get(self._session_cache, path, None)
        if cached is not None and cached.mtime_ns == st.st_mtime_ns and cached.size == st.st_size:
            return cached

        if is_zstd:
            if not self.zstd_bin:
                return None
            rc, out_z, _ = run_cmd_pg([self.zstd_bin, "-dc", path], timeout=10.0)
            if rc != 0 and not out_z:
                return cached
            raw_text = out_z or ""
            parsed = _DeepSeekSessionParsed(
                path=path,
                folder_id=folder_id,
                mtime_ns=st.st_mtime_ns,
                size=st.st_size,
                ino=st.st_ino,
                offset=st.st_size,
                session_id=_canon_dsh_id(folder_id),
            )
            cur_model = "deepseek-flash"
            cur_provider = "deepseek-account"
            raw_lines = raw_text.splitlines()
        else:
            incremental = (
                cached is not None
                and cached.ino == st.st_ino
                and st.st_size >= cached.offset
            )
            if incremental and cached is not None:
                parsed = cached
                start_offset = cached.offset
                cur_model = cached.default_model
                cur_provider = cached.provider
            else:
                parsed = _DeepSeekSessionParsed(
                    path=path,
                    folder_id=folder_id,
                    mtime_ns=st.st_mtime_ns,
                    size=st.st_size,
                    ino=st.st_ino,
                    offset=0,
                    session_id=_canon_dsh_id(folder_id),
                )
                start_offset = 0
                cur_model = "deepseek-flash"
                cur_provider = "deepseek-account"
            try:
                with open(path, "rb") as f:
                    if start_offset > 0:
                        f.seek(start_offset)
                    chunk = f.read()
            except OSError:
                return cached
            if not chunk:
                if (
                    parsed.mtime_ns != st.st_mtime_ns
                    or parsed.size != st.st_size
                    or parsed.ino != st.st_ino
                    or path not in self._session_cache
                ):
                    parsed.mtime_ns = st.st_mtime_ns
                    parsed.size = st.st_size
                    parsed.ino = st.st_ino
                    lru_set(self._session_cache, path, parsed, _EXT_CACHE_MAX_ENTRIES)
                    self._cache_dirty = True
                return parsed
            last_nl = chunk.rfind(b"\n")
            if last_nl == -1:
                stripped = chunk.strip()
                if stripped.startswith(b"{") and stripped.endswith(b"}"):
                    complete_bytes = chunk
                else:
                    return cached
            else:
                complete_bytes = chunk[: last_nl + 1]
            parsed.offset = start_offset + len(complete_bytes)
            parsed.mtime_ns = st.st_mtime_ns
            parsed.size = st.st_size
            parsed.ino = st.st_ino
            raw_lines = complete_bytes.decode("utf-8", errors="replace").splitlines()

        for line in raw_lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            rtype = obj.get("type")
            if rtype in ("turn/start", "turn/end", "session/end-seed"):
                parsed.turn_running = rtype == "turn/start"
            if rtype == "session":
                sid = str(obj.get("id") or "")
                if sid:
                    parsed.session_id = _canon_dsh_id(sid)
                ps = str(obj.get("parentSession") or "")
                if ps:
                    parsed.parent_id = _canon_dsh_id(ps)
                parsed.depth = int(obj.get("delegationDepth") or 0)
                if obj.get("cwd"):
                    parsed.cwd = str(obj["cwd"])
                if obj.get("createdAt"):
                    parsed.created_epoch = int(obj["createdAt"]) // 1000
                continue

            data = obj.get("data")
            if not isinstance(data, dict):
                continue

            if rtype in ("tool/call", "tool/ptc-dispatch-start") and data.get("name") == "bash":
                for session in _colab_launches("bash", data.get("arguments")):
                    epoch = int(obj.get("time") or 0) // 1000
                    if epoch:
                        parsed.colab_launches.append((session, epoch))
            elif rtype == "session/title":
                t = sanitize_preview(str(data.get("title") or ""))
                if t:
                    parsed.title = t
            elif rtype == "request/header":
                cfg = ((data.get("header") or {}).get("config")) or {}
                if cfg.get("model"):
                    cur_model = str(cfg["model"])
                if cfg.get("provider"):
                    cur_provider = str(cfg["provider"])
            elif rtype in ("request/context", "model/selection"):
                if data.get("model"):
                    cur_model = str(data["model"])
                if data.get("provider"):
                    cur_provider = str(data["provider"])
            elif rtype == "subagent/catalog":
                cid = _canon_dsh_id(str(data.get("childId") or ""))
                if cid:
                    parsed.subagent_catalog[cid] = {
                        "name": str(data.get("name") or ""),
                        "label": sanitize_preview(str(data.get("label") or "")),
                    }
            elif rtype == "assistant/message":
                usage = data.get("usage")
                if not isinstance(usage, dict):
                    continue
                in_tok = int(usage.get("inputTokens") or 0)
                c_read = int(usage.get("cacheReadTokens") or 0)
                c_write = int(usage.get("cacheWriteTokens") or 0)
                out_tok = int(usage.get("outputTokens") or 0)
                if in_tok + c_read + c_write + out_tok <= 0:
                    continue
                ep = int(obj.get("time") or 0) // 1000
                if ep <= 0:
                    ep = int(st.st_mtime)
                step_model = str(data.get("model") or cur_model or "deepseek-flash")
                usd, cny, is_peak = estimate_deepseek_cost(
                    step_model, ep, in_tok, c_read, c_write, out_tok
                )
                step_ctx = in_tok + c_read + c_write
                if step_ctx > parsed.peak_context_tokens:
                    parsed.peak_context_tokens = step_ctx
                parsed.last_context_tokens = step_ctx
                parsed.context_history.append(step_ctx)
                if len(parsed.context_history) > 30:
                    parsed.context_history = parsed.context_history[-30:]
                parsed.steps.append(
                    (ep, step_model, in_tok, c_read, out_tok, c_write, usd, cny, is_peak, step_ctx)
                )

        parsed.default_model = cur_model
        parsed.provider = cur_provider
        lru_set(self._session_cache, path, parsed, _EXT_CACHE_MAX_ENTRIES)
        self._cache_dirty = True
        return parsed

    def collect(self, window: str = "5h", now_epoch: int | None = None) -> dict[str, Any]:
        now_sec = now_epoch if now_epoch is not None else int(time.time())
        win_key = window if window in self.WINDOWS else "5h"
        win_seconds = self.WINDOWS[win_key]
        cutoff = (now_sec - win_seconds) if win_seconds > 0 else 0

        if not os.path.isdir(self.dsh_dir):
            return self._empty_payload(win_key, now_sec)

        with self._lock:
            self._load_disk_cache()
            archived_ids, pinned_ids = self._load_workspace_flags()
            projcache = self._load_projcache()

            sessions: dict[str, _DeepSeekSessionParsed] = {}
            active_ids: set[str] = set()
            held_locks: set[str] = set()
            subagent_hints: dict[str, tuple[str, str, str]] = {}
            seen_sess_paths: set[str] = set()

            sess_root = os.path.join(self.dsh_dir, "sessions")
            if os.path.isdir(sess_root):
                for folder in glob.glob(os.path.join(sess_root, "*", "*")):
                    if not os.path.isdir(folder):
                        continue
                    folder_id = os.path.basename(folder)
                    zstd_p = os.path.join(folder, "session.v4.jsonl.zstd")
                    raw_p = os.path.join(folder, "session.v4.jsonl")
                    if os.path.isfile(zstd_p):
                        seen_sess_paths.add(zstd_p)
                        parsed = self._parse_session_file(zstd_p, folder_id, is_zstd=True)
                    elif os.path.isfile(raw_p):
                        seen_sess_paths.add(raw_p)
                        parsed = self._parse_session_file(raw_p, folder_id, is_zstd=False)
                    else:
                        continue
                    if parsed is None:
                        continue
                    snap = _DeepSeekSessionParsed(
                        path=parsed.path,
                        folder_id=parsed.folder_id,
                        turn_running=parsed.turn_running,
                        mtime_ns=parsed.mtime_ns,
                        size=parsed.size,
                        ino=parsed.ino,
                        offset=parsed.offset,
                        session_id=parsed.session_id,
                        parent_id=parsed.parent_id,
                        depth=parsed.depth,
                        cwd=parsed.cwd,
                        title=parsed.title,
                        created_epoch=parsed.created_epoch,
                        default_model=parsed.default_model,
                        provider=parsed.provider,
                        subagent_catalog=dict(parsed.subagent_catalog),
                        steps=list(parsed.steps),
                        colab_launches=list(parsed.colab_launches),
                        last_context_tokens=parsed.last_context_tokens,
                        peak_context_tokens=parsed.peak_context_tokens,
                        context_history=list(parsed.context_history),
                    )
                    sessions[snap.session_id] = snap
                    for cid, meta in snap.subagent_catalog.items():
                        subagent_hints[cid] = (snap.session_id, meta.get("name", ""), meta.get("label", ""))

                    lock_p = os.path.join(folder, "session.lock")
                    if os.path.isfile(lock_p) and _test_flock_active(lock_p):
                        held_locks.add(snap.session_id)
                        active_ids.add(snap.session_id)
                    elif 0 <= (now_sec - int(snap.mtime_ns // 1_000_000_000)) <= 120:
                        active_ids.add(snap.session_id)

            for stale_sp in [k for k in list(self._session_cache.keys()) if k not in seen_sess_paths]:
                self._session_cache.pop(stale_sp, None)
                self._cache_dirty = True
            if self.cache_path and self._cache_dirty:
                self._save_disk_cache()

        parent_of: dict[str, str] = {}
        for sid, ps in sessions.items():
            pid = ps.parent_id or (subagent_hints.get(sid, ("", "", ""))[0])
            if pid and pid in sessions and pid != sid:
                parent_of[sid] = pid

        def find_root(sid: str) -> str:
            seen: set[str] = set()
            curr = sid
            while curr in parent_of and curr not in seen:
                seen.add(curr)
                curr = parent_of[curr]
            return curr

        all_epochs = [s[0] for ps in sessions.values() for s in ps.steps]
        timeline_start, bucket_sec, num_buckets = _timeline_grid(all_epochs, win_key, now_sec)
        bucket_by_root: list[dict[str, float]] = [defaultdict(float) for _ in range(num_buckets)]
        bucket_totals: list[dict[str, Any]] = [
            {
                "ts": timeline_start + i * bucket_sec,
                "in_tokens": 0,
                "cache_tokens": 0,
                "out_tokens": 0,
                "weighted": 0.0,
                "calls": 0,
            }
            for i in range(num_buckets)
        ]
        global_models: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "in_tokens": 0,
                "cache_tokens": 0,
                "out_tokens": 0,
                "weighted": 0.0,
                "est_cost_usd": 0.0,
                "est_cost_cny": 0.0,
                "peak_calls": 0,
                "offpeak_calls": 0,
                "peak_cost_cny": 0.0,
                "offpeak_cost_cny": 0.0,
                "calls": 0,
            }
        )

        root_children: dict[str, list[str]] = defaultdict(list)
        nodes: dict[str, dict[str, Any]] = {}

        for sid, ps in sessions.items():
            rid = find_root(sid)
            if sid != rid:
                root_children[rid].append(sid)

            pc = projcache.get(sid, {})
            win_in = win_cache = win_out = win_calls = win_peak_calls = win_off_calls = 0
            win_w = 0.0
            win_usd = win_cny = win_peak_cny = win_off_cny = 0.0
            all_in = all_cache = all_out = all_calls = all_peak_calls = all_off_calls = 0
            all_w = 0.0
            all_usd = all_cny = 0.0
            rate_15m = 0.0
            cut_15m = now_sec - 900

            per_model: dict[str, dict[str, Any]] = defaultdict(
                lambda: {
                    "in_tokens": 0,
                    "cache_tokens": 0,
                    "out_tokens": 0,
                    "weighted": 0.0,
                    "est_cost_usd": 0.0,
                    "est_cost_cny": 0.0,
                    "peak_calls": 0,
                    "offpeak_calls": 0,
                    "calls": 0,
                }
            )

            for ep, mod, u_in, c_read, out_tok, _c_write, usd, cny, is_peak, _ctx in ps.steps:
                w = deepseek_weighted_equiv(mod, u_in, c_read, out_tok)
                all_in += u_in
                all_cache += c_read
                all_out += out_tok
                all_w += w
                all_usd += usd
                all_cny += cny
                all_calls += 1
                if is_peak:
                    all_peak_calls += 1
                else:
                    all_off_calls += 1

                if ep >= cut_15m:
                    rate_15m += w

                if ep >= cutoff:
                    win_in += u_in
                    win_cache += c_read
                    win_out += out_tok
                    win_w += w
                    win_usd += usd
                    win_cny += cny
                    win_calls += 1
                    if is_peak:
                        win_peak_calls += 1
                        win_peak_cny += cny
                    else:
                        win_off_calls += 1
                        win_off_cny += cny

                    pm = per_model[mod]
                    pm["in_tokens"] += u_in
                    pm["cache_tokens"] += c_read
                    pm["out_tokens"] += out_tok
                    pm["weighted"] += w
                    pm["est_cost_usd"] += usd
                    pm["est_cost_cny"] += cny
                    pm["calls"] += 1
                    if is_peak:
                        pm["peak_calls"] += 1
                    else:
                        pm["offpeak_calls"] += 1

                    gm = global_models[mod]
                    gm["in_tokens"] += u_in
                    gm["cache_tokens"] += c_read
                    gm["out_tokens"] += out_tok
                    gm["weighted"] += w
                    gm["est_cost_usd"] += usd
                    gm["est_cost_cny"] += cny
                    gm["calls"] += 1
                    if is_peak:
                        gm["peak_calls"] += 1
                        gm["peak_cost_cny"] += cny
                    else:
                        gm["offpeak_calls"] += 1
                        gm["offpeak_cost_cny"] += cny

                if ep >= timeline_start:
                    b_idx = min(num_buckets - 1, max(0, (ep - timeline_start) // bucket_sec))
                    bt = bucket_totals[b_idx]
                    bt["in_tokens"] += u_in
                    bt["cache_tokens"] += c_read
                    bt["out_tokens"] += out_tok
                    bt["weighted"] += w
                    bt["calls"] += 1
                    bucket_by_root[b_idx][rid] += w

            cwd = ps.cwd or str(pc.get("cwd") or "")
            ws_short = os.path.basename(cwd.rstrip("/")) if cwd else ""
            hint_tuple = subagent_hints.get(sid, ("", "", ""))
            agent_name = hint_tuple[1] or "subagent"
            title = (
                str(pc.get("title") or "")
                or ps.title
                or hint_tuple[2]
                or (f"{agent_name} ({sid[:6]})" if sid != rid else f"DeepSeek {sid[:8]}")
            )
            first_ep = min((s[0] for s in ps.steps), default=ps.created_epoch)
            last_step_ep = max((s[0] for s in ps.steps), default=ps.created_epoch)

            nodes[sid] = {
                "id": sid,
                "folder_id": ps.folder_id,
                "root_id": rid,
                "parent_id": parent_of.get(sid, ""),
                "nesting_depth": max(ps.depth, 1 if sid != rid else 0),
                "agent_name": agent_name,
                "title": title,
                "workspace_short": ws_short,
                "workspace_path": cwd,
                "provider": ps.provider or str(pc.get("provider") or "deepseek-account"),
                "archived": sid in archived_ids,
                "pinned": sid in pinned_ids,
                "is_active": sid in active_ids,
                "turn_running": ps.turn_running,
                "first_step_epoch": first_ep,
                "last_active_epoch": max(last_step_ep, int(ps.mtime_ns // 1_000_000_000)),
                "last_context_tokens": ps.last_context_tokens,
                "peak_context_tokens": ps.peak_context_tokens,
                "context_sparkline": list(ps.context_history),
                "rate_15m_weighted": rate_15m,
                "win": {
                    "in_tokens": win_in,
                    "cache_tokens": win_cache,
                    "out_tokens": win_out,
                    "gross_tokens": win_in + win_cache + win_out,
                    "billable_tokens": win_in + win_out,
                    "weighted": round(win_w, 1),
                    "est_cost_usd": round(win_usd, 4),
                    "est_cost_cny": round(win_cny, 4),
                    "peak_calls": win_peak_calls,
                    "offpeak_calls": win_off_calls,
                    "peak_cost_cny": round(win_peak_cny, 4),
                    "offpeak_cost_cny": round(win_off_cny, 4),
                    "calls": win_calls,
                },
                "all": {
                    "in_tokens": all_in,
                    "cache_tokens": all_cache,
                    "out_tokens": all_out,
                    "gross_tokens": all_in + all_cache + all_out,
                    "billable_tokens": all_in + all_out,
                    "weighted": round(all_w, 1),
                    "est_cost_usd": round(all_usd, 4),
                    "est_cost_cny": round(all_cny, 4),
                    "peak_calls": all_peak_calls,
                    "offpeak_calls": all_off_calls,
                    "calls": all_calls,
                },
                "models": dict(per_model),
            }

        threads: list[dict[str, Any]] = []
        tot_w_in = tot_w_cache = tot_w_out = tot_w_calls = 0
        tot_w_weighted = 0.0
        tot_w_usd = tot_w_cny = 0.0
        tot_w_peak_calls = tot_w_off_calls = 0
        tot_w_peak_cny = tot_w_off_cny = 0.0
        tot_all_usd = tot_all_cny = 0.0
        tot_all_gross = tot_all_calls = 0

        root_ids = {n["root_id"] for n in nodes.values()}
        for rid in root_ids:
            self_n = nodes.get(rid)
            c_ids = root_children.get(rid, [])
            fam = ([self_n] if self_n else []) + [nodes[c] for c in c_ids if c in nodes]
            if not fam:
                continue
            launches = sorted({launch for node in fam for launch in sessions[node["id"]].colab_launches})
            if not launches and sum(n["all"]["calls"] for n in fam) == 0 and not any(n["is_active"] for n in fam):
                continue

            fw_in = sum(n["win"]["in_tokens"] for n in fam)
            fw_cache = sum(n["win"]["cache_tokens"] for n in fam)
            fw_out = sum(n["win"]["out_tokens"] for n in fam)
            fw_calls = sum(n["win"]["calls"] for n in fam)
            fw_w = sum(n["win"]["weighted"] for n in fam)
            fw_usd = sum(n["win"]["est_cost_usd"] for n in fam)
            fw_cny = sum(n["win"]["est_cost_cny"] for n in fam)
            fw_pk_calls = sum(n["win"]["peak_calls"] for n in fam)
            fw_off_calls = sum(n["win"]["offpeak_calls"] for n in fam)
            fw_pk_cny = sum(n["win"]["peak_cost_cny"] for n in fam)
            fw_off_cny = sum(n["win"]["offpeak_cost_cny"] for n in fam)

            fa_in = sum(n["all"]["in_tokens"] for n in fam)
            fa_cache = sum(n["all"]["cache_tokens"] for n in fam)
            fa_out = sum(n["all"]["out_tokens"] for n in fam)
            fa_calls = sum(n["all"]["calls"] for n in fam)
            fa_w = sum(n["all"]["weighted"] for n in fam)
            fa_usd = sum(n["all"]["est_cost_usd"] for n in fam)
            fa_cny = sum(n["all"]["est_cost_cny"] for n in fam)

            sub_all_w = sum(nodes[c]["all"]["weighted"] for c in c_ids if c in nodes)

            fam_models: dict[str, dict[str, Any]] = defaultdict(
                lambda: {
                    "in_tokens": 0,
                    "cache_tokens": 0,
                    "out_tokens": 0,
                    "weighted": 0.0,
                    "est_cost_usd": 0.0,
                    "est_cost_cny": 0.0,
                    "peak_calls": 0,
                    "offpeak_calls": 0,
                    "calls": 0,
                }
            )
            for n in fam:
                for mod, mv in n["models"].items():
                    fm = fam_models[mod]
                    fm["in_tokens"] += mv["in_tokens"]
                    fm["cache_tokens"] += mv["cache_tokens"]
                    fm["out_tokens"] += mv["out_tokens"]
                    fm["weighted"] += mv["weighted"]
                    fm["est_cost_usd"] += mv["est_cost_usd"]
                    fm["est_cost_cny"] += mv["est_cost_cny"]
                    fm["peak_calls"] += mv["peak_calls"]
                    fm["offpeak_calls"] += mv["offpeak_calls"]
                    fm["calls"] += mv["calls"]

            models_list = sorted(
                [
                    {
                        "model": mod,
                        "in_tokens": mv["in_tokens"],
                        "cache_tokens": mv["cache_tokens"],
                        "out_tokens": mv["out_tokens"],
                        "weighted": round(mv["weighted"], 1),
                        "est_cost_usd": round(mv["est_cost_usd"], 4),
                        "est_cost_cny": round(mv["est_cost_cny"], 4),
                        "peak_calls": mv["peak_calls"],
                        "offpeak_calls": mv["offpeak_calls"],
                        "calls": mv["calls"],
                    }
                    for mod, mv in fam_models.items()
                ],
                key=lambda x: x["weighted"],
                reverse=True,
            )

            children_detail = sorted(
                [
                    {
                        "id": nodes[c]["id"],
                        "agent_name": nodes[c]["agent_name"],
                        "title": nodes[c]["title"],
                        "nesting_depth": max(1, nodes[c]["nesting_depth"]),
                        "last_active_epoch": nodes[c]["last_active_epoch"],
                        "last_context_tokens": nodes[c]["last_context_tokens"],
                        "is_running": nodes[c]["turn_running"] if c in held_locks else None,
                        "win": nodes[c]["win"],
                        "all": nodes[c]["all"],
                        "top_model": max(
                            nodes[c]["models"].items(),
                            key=lambda kv: kv[1]["weighted"],
                            default=("—", {}),
                        )[0]
                        if nodes[c]["models"]
                        else "—",
                    }
                    for c in c_ids
                    if c in nodes and (nodes[c]["all"]["calls"] > 0 or nodes[c]["is_active"])
                ],
                key=lambda x: (x["win"]["weighted"], x["all"]["weighted"]),
                reverse=True,
            )

            base = self_n or fam[0]
            prompt_sum = fw_in + fw_cache
            cache_hit = (fw_cache / prompt_sum) if prompt_sum > 0 else 0.0
            rate_15m = sum(n["rate_15m_weighted"] for n in fam) / 15.0

            tot_w_in += fw_in
            tot_w_cache += fw_cache
            tot_w_out += fw_out
            tot_w_calls += fw_calls
            tot_w_weighted += fw_w
            tot_w_usd += fw_usd
            tot_w_cny += fw_cny
            tot_w_peak_calls += fw_pk_calls
            tot_w_off_calls += fw_off_calls
            tot_w_peak_cny += fw_pk_cny
            tot_w_off_cny += fw_off_cny
            tot_all_usd += fa_usd
            tot_all_cny += fa_cny
            tot_all_gross += fa_in + fa_cache + fa_out
            tot_all_calls += fa_calls

            resume_target = base["folder_id"] or f"session-{rid}"
            threads.append(
                {
                    "id": rid,
                    "short_id": rid[:8],
                    "title": base["title"],
                    "workspace_short": base["workspace_short"],
                    "workspace_path": base["workspace_path"],
                    "provider": base["provider"],
                    "colab_launches": launches,
                    "archived": base["archived"],
                    "pinned": base["pinned"],
                    "resume_cmd": f"dsh tui --resume {resume_target}",
                    "is_active": any(n["is_active"] for n in fam),
                    "first_active_epoch": min((n["first_step_epoch"] for n in fam if n["first_step_epoch"] > 0), default=0),
                    "last_active_epoch": max((n["last_active_epoch"] for n in fam), default=0),
                    "current_context_tokens": base["last_context_tokens"],
                    "peak_context_tokens": max((n["peak_context_tokens"] for n in fam), default=0),
                    "context_sparkline": base["context_sparkline"],
                    "burn_rate_per_min": round(rate_15m, 1),
                    "subagent_count": len(children_detail),
                    "subagent_all_share": round(sub_all_w / fa_w, 4) if fa_w > 0 else 0.0,
                    "cache_hit_rate": round(cache_hit, 4),
                    "win": {
                        "in_tokens": fw_in,
                        "cache_tokens": fw_cache,
                        "out_tokens": fw_out,
                        "gross_tokens": fw_in + fw_cache + fw_out,
                        "billable_tokens": fw_in + fw_out,
                        "weighted": round(fw_w, 1),
                        "est_cost_usd": round(fw_usd, 4),
                        "est_cost_cny": round(fw_cny, 4),
                        "peak_calls": fw_pk_calls,
                        "offpeak_calls": fw_off_calls,
                        "peak_cost_cny": round(fw_pk_cny, 4),
                        "offpeak_cost_cny": round(fw_off_cny, 4),
                        "calls": fw_calls,
                    },
                    "all": {
                        "in_tokens": fa_in,
                        "cache_tokens": fa_cache,
                        "out_tokens": fa_out,
                        "gross_tokens": fa_in + fa_cache + fa_out,
                        "billable_tokens": fa_in + fa_out,
                        "weighted": round(fa_w, 1),
                        "est_cost_usd": round(fa_usd, 4),
                        "est_cost_cny": round(fa_cny, 4),
                        "calls": fa_calls,
                    },
                    "models": models_list,
                    "children": children_detail[:100],
                }
            )

        for t in threads:
            w = t["win"]["weighted"]
            t["win"]["share"] = round(w / tot_w_weighted, 4) if tot_w_weighted > 0 else 0.0

        threads.sort(
            key=lambda x: (x["win"]["weighted"], 1 if x["is_active"] else 0, x["all"]["weighted"]),
            reverse=True,
        )

        top_ids = [t["id"] for t in threads[:6] if t["win"]["weighted"] > 0 or win_key == "all"]
        id_to_title = {t["id"]: t["title"] for t in threads}
        for i, bt in enumerate(bucket_totals):
            by_r = bucket_by_root[i]
            breakdown: dict[str, float] = {}
            other = 0.0
            for rk, val in by_r.items():
                if rk in top_ids:
                    breakdown[rk] = round(val, 1)
                else:
                    other += val
            if other > 0:
                breakdown["__other__"] = round(other, 1)
            bt["weighted"] = round(bt["weighted"], 1)
            bt["by_thread"] = breakdown

        models_summary = sorted(
            [
                {
                    "model": mod,
                    "tier": deepseek_tier(mod),
                    "in_tokens": mv["in_tokens"],
                    "cache_tokens": mv["cache_tokens"],
                    "out_tokens": mv["out_tokens"],
                    "gross_tokens": mv["in_tokens"] + mv["cache_tokens"] + mv["out_tokens"],
                    "weighted": round(mv["weighted"], 1),
                    "est_cost_usd": round(mv["est_cost_usd"], 4),
                    "est_cost_cny": round(mv["est_cost_cny"], 4),
                    "peak_calls": mv["peak_calls"],
                    "offpeak_calls": mv["offpeak_calls"],
                    "peak_cost_cny": round(mv["peak_cost_cny"], 4),
                    "offpeak_cost_cny": round(mv["offpeak_cost_cny"], 4),
                    "share": round(mv["weighted"] / tot_w_weighted, 4) if tot_w_weighted > 0 else 0.0,
                    "calls": mv["calls"],
                }
                for mod, mv in global_models.items()
            ],
            key=lambda x: x["weighted"],
            reverse=True,
        )

        active_threads = [t for t in threads if t["is_active"]]
        g_prompt = tot_w_in + tot_w_cache
        g_hit = (tot_w_cache / g_prompt) if g_prompt > 0 else 0.0

        return {
            "available": len(threads) > 0,
            "activity": external_activity("DeepSeek", nodes, held_locks, now_sec),
            "is_peak_now": is_deepseek_peak_bj(now_sec),
            "summary": {
                "root_thread_count": len(threads),
                "active_terminal_count": len(active_threads),
                "total_subagent_runs": sum(t["subagent_count"] for t in threads),
                "active_context_sum": sum(t["current_context_tokens"] for t in active_threads),
                "max_active_context": max((t["current_context_tokens"] for t in active_threads), default=0),
                "in_tokens": tot_w_in,
                "cache_tokens": tot_w_cache,
                "out_tokens": tot_w_out,
                "gross_tokens": tot_w_in + tot_w_cache + tot_w_out,
                "billable_tokens": tot_w_in + tot_w_out,
                "weighted_tokens": round(tot_w_weighted, 1),
                "est_cost_usd": round(tot_w_usd, 4),
                "est_cost_cny": round(tot_w_cny, 4),
                "peak_calls": tot_w_peak_calls,
                "offpeak_calls": tot_w_off_calls,
                "peak_cost_cny": round(tot_w_peak_cny, 4),
                "offpeak_cost_cny": round(tot_w_off_cny, 4),
                "all_est_cost_usd": round(tot_all_usd, 4),
                "all_est_cost_cny": round(tot_all_cny, 4),
                "all_gross_tokens": tot_all_gross,
                "all_calls": tot_all_calls,
                "calls": tot_w_calls,
                "cache_hit_rate": round(g_hit, 4),
                "usd_to_hkd": USD_TO_HKD_RATE,
            },
            "diagnostics": [],
            "timeline": {
                "bucket_seconds": bucket_sec,
                "series": [{"id": tid, "title": id_to_title.get(tid, tid[:8])} for tid in top_ids],
                "buckets": bucket_totals,
            },
            "models": models_summary,
            "threads": threads,
        }

    @staticmethod
    def _empty_payload(win_key: str, now_sec: int) -> dict[str, Any]:
        return {
            "available": False,
            "is_peak_now": is_deepseek_peak_bj(now_sec),
            "summary": {
                "root_thread_count": 0,
                "active_terminal_count": 0,
                "total_subagent_runs": 0,
                "active_context_sum": 0,
                "max_active_context": 0,
                "in_tokens": 0,
                "cache_tokens": 0,
                "out_tokens": 0,
                "gross_tokens": 0,
                "billable_tokens": 0,
                "weighted_tokens": 0.0,
                "est_cost_usd": 0.0,
                "est_cost_cny": 0.0,
                "peak_calls": 0,
                "offpeak_calls": 0,
                "peak_cost_cny": 0.0,
                "offpeak_cost_cny": 0.0,
                "all_est_cost_usd": 0.0,
                "all_est_cost_cny": 0.0,
                "all_gross_tokens": 0,
                "all_calls": 0,
                "calls": 0,
                "cache_hit_rate": 0.0,
                "usd_to_hkd": USD_TO_HKD_RATE,
            },
            "diagnostics": [],
            "timeline": {"bucket_seconds": 600, "series": [], "buckets": []},
            "models": [],
            "threads": [],
        }
