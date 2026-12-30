"""Incremental telemetry collectors for local Codex (~/.codex) and DeepSeek Harness (~/.dsh)."""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows compatibility guard
    fcntl = None  # type: ignore[assignment]
import glob
import json
import os
import re
import shlex
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any

from .activity import external_activity
from .codex_activity import probe_codex
from .utils import lru_get, lru_set, parse_iso_utc as _parse_iso_epoch, redact_secret_text, run_cmd_pg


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


_CODEX_CACHE_VERSION = 2
_DSH_CACHE_VERSION = 3
_EXT_CACHE_MAX_ENTRIES = 4096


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
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return []
    if len(words) >= 3 and words[0] == "cd" and words[2] == "&&":
        words = words[3:]
    while words and (words[0] in ("exec", "env", "nohup") or re.fullmatch(r"[A-Za-z_]\w*=.*", words[0])):
        words = words[1:]
    if words and re.fullmatch(r"python(?:3(?:\.\d+)?)?", os.path.basename(words[0])):
        words = words[1:]
    if len(words) < 3 or os.path.basename(words[0]) != "colab-run" or words[1] != "run":
        return []
    for pos, word in enumerate(words[2:], 2):
        if word == "--" or re.fullmatch(r"[;&|<>()]+", word):
            break
        if word in ("-s", "--session") and pos + 1 < len(words):
            session = words[pos + 1]
        elif word.startswith("--session="):
            session = word.partition("=")[2]
        else:
            continue
        return [session] if re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", session) else []
    return []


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
    if "6.2" in m and "astra" in m:
        r_in, r_cache, r_out = 8.00, 0.40, 40.00
    elif "astra" in m:
        r_in, r_cache, r_out = 10.00, 1.00, 50.00
    elif "6.2" in m and "sol" in m:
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


@dataclass
class _CodexRolloutCache:
    path: str
    colab_launches: list[tuple[str, int]] = field(default_factory=list)
    archived_file: bool = False
    mtime_ns: int = 0
    size: int = 0
    offset: int = 0
    session_id: str = ""
    parent_id: str = ""
    depth: int = 0
    agent_nickname: str = ""
    agent_path: str = ""
    cwd: str = ""
    model_provider: str = ""
    current_model: str = ""
    first_prompt: str = ""
    meta_seen: bool = False
    tot_seen: bool = False
    last_tot_sig: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0)
    last_context_tokens: int = 0
    peak_context_tokens: int = 0
    context_history: list[int] = field(default_factory=list)
    # Step tuple: (epoch, model, uncached_in, cached_in, out_tok, reason_tok, step_ctx)
    steps: list[tuple[int, str, int, int, int, int, int]] = field(default_factory=list)


class CodexCollector:
    """Incrementally collects OpenAI Codex CLI/App token usage from ~/.codex."""

    WINDOWS = {
        "1h": 3600,
        "5h": 5 * 3600,
        "24h": 24 * 3600,
        "7d": 7 * 86400,
        "all": 0,
    }

    def __init__(self, codex_dir: str | None = None, cache_path: str | None = None) -> None:
        self.codex_dir = codex_dir or os.path.join(os.path.expanduser("~"), ".codex")
        self.cache_path = cache_path
        self._lock = threading.Lock()
        self._rollouts: OrderedDict[str, _CodexRolloutCache] = OrderedDict()
        self._disk_cache_loaded: bool = False
        self._cache_dirty: bool = False
        self._sqlite_cache: tuple[int, int, dict[str, dict[str, Any]], dict[str, str]] | None = None
        self._index_cache: tuple[int, int, dict[str, str]] | None = None
        self._cfg_cache: tuple[int, int, dict[str, str]] | None = None
        self._ps_cache_at: float = 0.0
        self._ps_active_cwds: set[str] = set()
        self._ps_running_count: int = 0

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
                steps = [
                    (
                        int(s[0]),
                        str(s[1]),
                        int(s[2]),
                        int(s[3]),
                        int(s[4]),
                        int(s[5]),
                        int(s[6]),
                    )
                    for s in (rec.get("steps") or [])
                    if isinstance(s, (list, tuple)) and len(s) >= 7
                ]
                ent = _CodexRolloutCache(
                    path=str(rec.get("path") or p),
                    archived_file=bool(rec.get("archived_file", False)),
                    mtime_ns=int(rec.get("mtime_ns") or 0),
                    size=int(rec.get("size") or 0),
                    offset=int(rec.get("offset") or 0),
                    session_id=str(rec.get("session_id") or ""),
                    parent_id=str(rec.get("parent_id") or ""),
                    depth=int(rec.get("depth") or 0),
                    agent_nickname=str(rec.get("agent_nickname") or ""),
                    agent_path=str(rec.get("agent_path") or ""),
                    cwd=str(rec.get("cwd") or ""),
                    model_provider=str(rec.get("model_provider") or ""),
                    current_model=str(rec.get("current_model") or ""),
                    first_prompt=sanitize_preview(str(rec.get("first_prompt") or "")),
                    meta_seen=bool(rec.get("meta_seen", False)),
                    tot_seen=bool(rec.get("tot_seen", False)),
                    last_tot_sig=sig,
                    last_context_tokens=int(rec.get("last_context_tokens") or 0),
                    peak_context_tokens=int(rec.get("peak_context_tokens") or 0),
                    context_history=[int(x) for x in (rec.get("context_history") or [])[-30:]],
                    steps=steps,
                    colab_launches=[(str(name), int(epoch)) for name, epoch in rec.get("colab_launches", [])],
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
                "mtime_ns": ent.mtime_ns,
                "size": ent.size,
                "offset": ent.offset,
                "session_id": ent.session_id,
                "parent_id": ent.parent_id,
                "depth": ent.depth,
                "agent_nickname": ent.agent_nickname,
                "agent_path": ent.agent_path,
                "cwd": ent.cwd,
                "model_provider": ent.model_provider,
                "current_model": ent.current_model,
                "first_prompt": sanitize_preview(ent.first_prompt),
                "meta_seen": ent.meta_seen,
                "tot_seen": ent.tot_seen,
                "last_tot_sig": list(ent.last_tot_sig),
                "last_context_tokens": ent.last_context_tokens,
                "peak_context_tokens": ent.peak_context_tokens,
                "context_history": list(ent.context_history[-30:]),
                "steps": [list(s) for s in ent.steps],
                "colab_launches": ent.colab_launches,
            }
        _atomic_write_json_0600(
            self.cache_path,
            {"version": _CODEX_CACHE_VERSION, "files": files_out},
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
        if self._sqlite_cache and self._sqlite_cache[0] == st.st_mtime_ns and self._sqlite_cache[1] == st.st_size:
            return self._sqlite_cache[2], self._sqlite_cache[3]

        rows_map: dict[str, dict[str, Any]] = {}
        edges: dict[str, str] = {}
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db_p}?immutable=1", uri=True, timeout=0.5)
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
            self._sqlite_cache = (st.st_mtime_ns, st.st_size, rows_map, edges)
            return rows_map, edges
        except sqlite3.Error:
            return (
                (self._sqlite_cache[2], self._sqlite_cache[3])
                if self._sqlite_cache
                else ({}, {})
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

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

        entry = lru_get(self._rollouts, path, None)
        if entry is not None and entry.mtime_ns == st.st_mtime_ns and entry.size == st.st_size:
            return entry

        if entry is None or st.st_size < entry.size:
            entry = _CodexRolloutCache(path=path, archived_file=archived_file)
            m_id = _UUID_SUFFIX_RE.search(os.path.basename(path))
            if m_id:
                entry.session_id = m_id.group(1)

        try:
            with open(path, "rb") as f:
                f.seek(entry.offset)
                chunk = f.read()
        except OSError:
            return entry

        if not chunk:
            if entry.mtime_ns != st.st_mtime_ns or entry.size != st.st_size or path not in self._rollouts:
                entry.mtime_ns = st.st_mtime_ns
                entry.size = st.st_size
                lru_set(self._rollouts, path, entry, _EXT_CACHE_MAX_ENTRIES)
                self._cache_dirty = True
            return entry

        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            stripped = chunk.strip()
            if stripped.startswith(b"{") and stripped.endswith(b"}"):
                complete_bytes = chunk
            else:
                return entry
        else:
            complete_bytes = chunk[: last_nl + 1]

        entry.offset = entry.offset + len(complete_bytes)
        entry.mtime_ns = st.st_mtime_ns
        entry.size = st.st_size

        for raw_line in complete_bytes.splitlines():
            if not raw_line:
                continue
            # Fast-skip huge response_item payloads (diffs, tool outputs) before json.loads
            need_user = not entry.first_prompt and b'"user_message"' in raw_line
            if (
                b'"token_count"' not in raw_line
                and b'"turn_context"' not in raw_line
                and b'"thread_settings_applied"' not in raw_line
                and not (not entry.meta_seen and b'"session_meta"' in raw_line)
                and not need_user
                and not (b'"function_call"' in raw_line and b'colab-run' in raw_line)
            ):
                continue
            try:
                obj = json.loads(raw_line)
            except Exception:
                continue
            rec_type = obj.get("type")
            pl = obj.get("payload")
            if not isinstance(pl, dict):
                continue

            if rec_type == "session_meta":
                # Forked/resumed rollouts replay ancestor session_meta lines; keep only the first record
                if entry.meta_seen:
                    continue
                entry.meta_seen = True
                sid = str(pl.get("id") or pl.get("session_id") or "").strip()
                if sid:
                    entry.session_id = sid
                if pl.get("cwd"):
                    entry.cwd = str(pl["cwd"])
                if pl.get("model_provider"):
                    entry.model_provider = str(pl["model_provider"])
                if pl.get("agent_nickname"):
                    entry.agent_nickname = str(pl["agent_nickname"])
                if pl.get("agent_path"):
                    entry.agent_path = str(pl["agent_path"])

                src = pl.get("source")
                ts_info: dict[str, Any] = {}
                if isinstance(src, dict):
                    sub = src.get("subagent")
                    if isinstance(sub, dict):
                        if isinstance(sub.get("thread_spawn"), dict):
                            ts_info = sub["thread_spawn"]
                        elif isinstance(sub.get("other"), str) and not entry.agent_nickname:
                            entry.agent_nickname = str(sub["other"])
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
                    info = pl.get("info")
                    if not isinstance(info, dict):
                        continue
                    tot = info.get("total_token_usage")
                    if not isinstance(tot, dict):
                        continue
                    sig = (
                        int(tot.get("input_tokens") or 0),
                        int(tot.get("cached_input_tokens") or 0),
                        int(tot.get("cache_write_input_tokens") or 0),
                        int(tot.get("output_tokens") or 0),
                        int(tot.get("reasoning_output_tokens") or 0),
                    )
                    if entry.tot_seen and sig == entry.last_tot_sig:
                        continue

                    lt = info.get("last_token_usage")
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
                        d_in_tot = int(lt_dict.get("input_tokens") or 0)
                        d_cached = int(lt_dict.get("cached_input_tokens") or 0)
                        d_out = int(lt_dict.get("output_tokens") or 0)
                        d_reason = int(lt_dict.get("reasoning_output_tokens") or 0)
                    else:
                        d_in_tot = sig[0] - entry.last_tot_sig[0]
                        d_cached = sig[1] - entry.last_tot_sig[1]
                        d_out = sig[3] - entry.last_tot_sig[3]
                        d_reason = sig[4] - entry.last_tot_sig[4]

                    entry.tot_seen = True
                    entry.last_tot_sig = sig
                    d_uncached = max(0, d_in_tot - d_cached)
                    if d_uncached == 0 and d_cached == 0 and d_out == 0:
                        continue

                    epoch = _parse_iso_epoch(str(obj.get("timestamp") or ""))
                    if epoch <= 0:
                        epoch = int(st.st_mtime)
                    step_ctx = int(lt.get("input_tokens") or 0) or d_in_tot
                    if step_ctx > entry.peak_context_tokens:
                        entry.peak_context_tokens = step_ctx
                    entry.last_context_tokens = step_ctx
                    entry.context_history.append(step_ctx)
                    if len(entry.context_history) > 30:
                        entry.context_history = entry.context_history[-30:]

                    model = entry.current_model or default_model or "gpt-6.2-astra"
                    entry.steps.append(
                        (epoch, model, d_uncached, d_cached, d_out, d_reason, step_ctx)
                    )

        lru_set(self._rollouts, path, entry, _EXT_CACHE_MAX_ENTRIES)
        self._cache_dirty = True
        return entry

    def collect(self, window: str = "5h", now_epoch: int | None = None) -> dict[str, Any]:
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
            sess_root = os.path.join(self.codex_dir, "sessions")
            arch_root = os.path.join(self.codex_dir, "archived_sessions")

            paths_to_scan: list[tuple[str, bool]] = []
            if os.path.isdir(sess_root):
                for p in glob.glob(os.path.join(sess_root, "**", "*.jsonl"), recursive=True):
                    paths_to_scan.append((p, False))
            if os.path.isdir(arch_root):
                for p in glob.glob(os.path.join(arch_root, "*.jsonl")):
                    paths_to_scan.append((p, True))

            seen_paths: set[str] = set()
            for p, is_arch in paths_to_scan:
                seen_paths.add(p)
                ent = self._update_rollout(p, is_arch, default_model)
                if ent is None or not ent.session_id:
                    continue
                prev = entries_by_sid.get(ent.session_id)
                if prev is None or (len(ent.steps) > len(prev.steps)) or (
                    len(ent.steps) == len(prev.steps) and prev.archived_file and not ent.archived_file
                ):
                    entries_by_sid[ent.session_id] = _CodexRolloutCache(
                        path=ent.path,
                        archived_file=ent.archived_file,
                        mtime_ns=ent.mtime_ns,
                        size=ent.size,
                        offset=ent.offset,
                        session_id=ent.session_id,
                        parent_id=ent.parent_id,
                        depth=ent.depth,
                        agent_nickname=ent.agent_nickname,
                        agent_path=ent.agent_path,
                        cwd=ent.cwd,
                        model_provider=ent.model_provider,
                        current_model=ent.current_model,
                        first_prompt=ent.first_prompt,
                        meta_seen=ent.meta_seen,
                        tot_seen=ent.tot_seen,
                        last_tot_sig=ent.last_tot_sig,
                        last_context_tokens=ent.last_context_tokens,
                        peak_context_tokens=ent.peak_context_tokens,
                        context_history=list(ent.context_history),
                        steps=list(ent.steps),
                        colab_launches=list(ent.colab_launches),
                    )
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
        for sid, ent in entries_by_sid.items():
            pid = ent.parent_id or db_edges.get(sid, "")
            if pid and pid in entries_by_sid and pid != sid:
                parent_of[sid] = pid

        def find_root(sid: str) -> str:
            seen: set[str] = set()
            curr = sid
            while curr in parent_of and curr not in seen:
                seen.add(curr)
                curr = parent_of[curr]
            return curr

        all_epochs = [s[0] for ent in entries_by_sid.values() for s in ent.steps]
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

            for ep, mod, u_in, c_in, out_tok, r_tok, step_ctx in ent.steps:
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

            first_ep = min((s[0] for s in ent.steps), default=int(db_r.get("created_at") or 0))
            last_step_ep = max((s[0] for s in ent.steps), default=0)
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

        active_threads = [t for t in threads if t["is_active"]]
        g_prompt = tot_w_in + tot_w_cache
        g_hit = (tot_w_cache / g_prompt) if g_prompt > 0 else 0.0

        return {
            "available": len(threads) > 0 or pruned_count > 0,
            "activity": external_activity("Codex", nodes, active_locks, now_sec, live),
            "threads_complete": live["threads_complete"],
            "commands_complete": live["commands_complete"],
            "model_provider": default_provider or "SSCT",
            "default_model": default_model,
            "ps_running_processes": ps_procs,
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
            "diagnostics": self._build_diagnostics(threads),
            "timeline": {
                "bucket_seconds": bucket_sec,
                "series": [{"id": tid, "title": id_to_title.get(tid, tid[:8])} for tid in top_ids],
                "buckets": bucket_totals,
            },
            "models": models_summary,
            "threads": threads,
        }

    @staticmethod
    def _build_diagnostics(threads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        alerts: list[dict[str, Any]] = []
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
