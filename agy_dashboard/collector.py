"""Incremental data collector for Antigravity (AGY) thread token usage & account quota."""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows compatibility guard
    fcntl = None  # type: ignore[assignment]
import glob
import json
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlparse

from .activity import collect_activity
from .ag_models import (
    CACHE_READ_WEIGHT,
    INPUT_WEIGHT,
    OUTPUT_WEIGHT,
    USD_TO_HKD_RATE,
    _aistudio_rates_usd,
    _vertex_rates_usd,
    aistudio_model_rates_usd,
    classify_model,
    estimate_aistudio_cost_usd,
    estimate_api_cost_usd,
    estimate_vertex_cost_usd,
    is_aistudio_auth_method,
    is_aistudio_custom_model,
    normalize_aistudio_model_name,
    provider_from_auth_method,
    weighted_equiv,
)
from .cli_log_tracker import (
    ApprovalNotifier,
    CliLogAuthTracker,
    _CliLogParsed,
    _CliLogPendingConfirmation,
    _CliLogSpan,
    _escape_applescript_str,
)
from .colab_monitor import ColabMonitor
from .conversation_review import ConversationReviewStore
from .external_collectors import CodexCollector, DeepSeekCollector
from .feishu_bridge import FeishuBridgeMonitor
from .remote_control import RemoteControlMonitor
from .away_mode import AwayModeManager
from .utils import (
    lru_get,
    lru_set,
    parse_iso_epoch,
    redact_secret_text,
    resolve_default_data_dir,
    run_cmd_pg,
)


_PBTXT_ESCAPE_RE = re.compile(r'\\([0-7]{1,3}|x[0-9a-fA-F]{2}|["\\abfnrtv])')
_SIMPLE_ESCAPES = {
    '"': ord('"'),
    "\\": ord("\\"),
    "a": 7,
    "b": 8,
    "f": 12,
    "n": 10,
    "r": 13,
    "t": 9,
    "v": 11,
}


def unescape_pbtxt_string(raw: str) -> str:
    """Decode protobuf text-format escaped UTF-8 string (octal/hex/standard escapes)."""
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.extend(ch.encode("utf-8"))
            i += 1
            continue
        m = _PBTXT_ESCAPE_RE.match(raw, i)
        if not m:
            out.append(ord("\\"))
            i += 1
            continue
        esc = m.group(1)
        if esc in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[esc])
        elif esc.startswith("x"):
            out.append(int(esc[1:], 16))
        else:
            out.append(int(esc, 8) & 0xFF)
        i = m.end()
    return out.decode("utf-8", errors="replace")


def parse_pbtxt_annotation(path: str) -> dict[str, Any]:
    """Extract user annotations (e.g. custom /rename title, archived, pinned) from .pbtxt."""
    result: dict[str, Any] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return result

    m_title = re.search(r'title:\s*"((?:[^"\\]|\\.)*)"', text)
    if m_title:
        result["title"] = unescape_pbtxt_string(m_title.group(1)).strip()
    if re.search(r"\barchived:\s*true\b", text):
        result["archived"] = True
    if re.search(r"\bpinned:\s*true\b", text):
        result["pinned"] = True
    if re.search(r"\bstarred:\s*true\b", text):
        result["starred"] = True
    return result


def clean_user_preview(content: str) -> str:
    """Strip <USER_REQUEST>/metadata wrapper tags and redact API secrets from prompt preview."""
    if not content:
        return ""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, flags=re.DOTALL)
    text = m.group(1) if m else content
    text = re.sub(r"<[^>]+>.*?</[^>]+>", "", text, flags=re.DOTALL).strip()
    text = redact_secret_text(text)
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return first_line[:120]


def format_workspace(workspace_uris_raw: str) -> tuple[str, str]:
    """Return (short_name, full_path) from workspace_uris JSON array."""
    if not workspace_uris_raw:
        return "", ""
    try:
        uris = json.loads(workspace_uris_raw)
        if isinstance(uris, list) and uris:
            u = uris[0]
            if u.startswith("file://"):
                p = unquote(urlparse(u).path)
            else:
                p = u
            p = p.rstrip("/")
            short = os.path.basename(p) or p
            return short, p
    except Exception:
        pass
    return "", ""


@dataclass
class TranscriptCacheEntry:
    path: str
    mtime_ns: int = 0
    size: int = 0
    offset: int = 0
    # Each step tuple: (epoch_sec, model, in_tok, cache_tok, out_tok)
    steps: list[tuple[int, str, int, int, int]] = field(default_factory=list)
    first_prompt: str = ""
    last_step_epoch: int = 0
    last_model: str = ""
    last_step_index: int = 0


class QuotaFetcher:
    """Non-blocking background fetcher & cache for `agy usage --json`."""

    def __init__(self, cache_file: str | None = None, ttl_seconds: int = 180) -> None:
        self.cache_file = cache_file
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._data: dict[str, Any] | None = None
        self._fetched_at: float = 0.0
        self._fetching: bool = False
        self._last_error: str = ""
        if cache_file and os.path.exists(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self._data = saved.get("data")
                self._fetched_at = float(saved.get("fetched_at", 0))
            except Exception:
                pass

    def get_quota(self, force_refresh: bool = False, blocking: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            should_refresh = force_refresh or self._data is None or (now - self._fetched_at > self.ttl_seconds)
        if should_refresh:
            if blocking:
                self._run_fetch()
            else:
                self._trigger_async()
        with self._lock:
            return {
                "available": self._data is not None,
                "fetched_at": int(self._fetched_at) if self._fetched_at else None,
                "fetching": self._fetching,
                "error": self._last_error,
                "groups": (self._data or {}).get("groups", []),
                "description": (self._data or {}).get("description", ""),
            }

    def _trigger_async(self) -> None:
        with self._lock:
            if self._fetching:
                return
            self._fetching = True
        t = threading.Thread(target=self._run_fetch, daemon=True)
        t.start()

    def _run_fetch(self) -> None:
        with self._lock:
            self._fetching = True
        try:
            rc, stdout_raw, stderr_raw = run_cmd_pg(
                ["agy", "usage", "--json"],
                timeout=35.0,
            )
            stdout = (stdout_raw or "").strip()
            # Find last JSON line in case stderr/info leaked
            json_obj = None
            for line in reversed(stdout.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    json_obj = json.loads(line)
                    break
            if json_obj and "command" in json_obj and "data" in json_obj["command"]:
                qdata = json_obj["command"]["data"]
                now = time.time()
                with self._lock:
                    self._data = qdata
                    self._fetched_at = now
                    self._last_error = ""
                if self.cache_file:
                    try:
                        c_dir = os.path.dirname(self.cache_file)
                        if c_dir:
                            os.makedirs(c_dir, mode=0o700, exist_ok=True)
                        tmp_c = f"{self.cache_file}.tmp.{threading.get_ident()}"
                        fd_c = os.open(tmp_c, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        try:
                            with os.fdopen(fd_c, "w", encoding="utf-8") as f:
                                json.dump({"fetched_at": now, "data": qdata}, f)
                            os.chmod(tmp_c, 0o600)
                            os.replace(tmp_c, self.cache_file)
                            os.chmod(self.cache_file, 0o600)
                        except OSError:
                            try:
                                os.unlink(tmp_c)
                            except OSError:
                                pass
                    except OSError:
                        pass
            else:
                err_msg = (stderr_raw or stdout or f"exit {rc}")[:240]
                with self._lock:
                    self._last_error = err_msg
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)[:240]
        finally:
            with self._lock:
                self._fetching = False


class AgyTokenCollector:
    """Incrementally scans AGY CLI (and optional Desktop) directories for thread token metrics."""

    WINDOWS = {
        "1h": 3600,
        "5h": 5 * 3600,
        "24h": 24 * 3600,
        "7d": 7 * 86400,
        "all": 0,
    }

    def __init__(
        self,
        cli_dir: str | None = None,
        desktop_dir: str | None = None,
        include_desktop: bool = True,
        quota_cache_path: str | None = None,
        auth_spans_cache_path: str | None = None,
        colab_dir: str | None = None,
        colab_cache_path: str | None = None,
        colab_ledger_path: str | None = None,
        enable_colab_cloud: bool = True,
        colab_run_state_dir: str | None = None,
        codex_dir: str | None = None,
        dsh_dir: str | None = None,
        zstd_bin: str | None = None,
        codex_cache_path: str | None = None,
        deepseek_cache_path: str | None = None,
        review_db_path: str | None = None,
        review_config_path: str | None = None,
        review_hooks_json_path: str | None = None,
        review_llm_fn: Any = None,
        remote_control_monitor: RemoteControlMonitor | None = None,
        enable_remote_control: bool | None = None,
        rc_config_path: str | None = None,
        feishu_queue_dir: str | None = None,
        feishu_wake_sock: str | None = None,
        feishu_bridge_monitor: FeishuBridgeMonitor | None = None,
        enable_feishu_bridge: bool | None = None,
        enable_approval_os_notify: bool | None = None,
        approval_notify_fn: Any = None,
        away_mode_manager: AwayModeManager | None = None,
        away_config_path: str | None = None,
        enable_away_mode: bool | None = None,
        away_power_probe_fn: Any = None,
        enable_quota_probe: bool = True,
    ) -> None:
        home = os.path.expanduser("~")
        default_cli_dir = os.path.join(home, ".gemini", "antigravity-cli")
        self.cli_dir = cli_dir or default_cli_dir
        self.desktop_dir = desktop_dir or os.path.join(home, ".gemini", "antigravity")
        self.include_desktop = include_desktop
        self._transcript_cache: OrderedDict[str, TranscriptCacheEntry] = OrderedDict()
        self._transcript_by_cid: OrderedDict[str, TranscriptCacheEntry] = OrderedDict()
        self._sqlite_cache: OrderedDict[str, tuple[int, int, dict[str, dict[str, Any]]]] = OrderedDict()
        self._ann_cache: OrderedDict[str, tuple[int, int, dict[str, Any]]] = OrderedDict()
        self._aistudio_cfg_cache: tuple[int, int, dict[str, Any]] | None = None
        self._lock = threading.Lock()
        self._pending_lock = threading.Lock()
        # Keep unit tests using synthetic cli_dir isolated from production .data/* caches/DBs
        is_custom_cli_dir = (
            cli_dir is not None
            and os.path.abspath(cli_dir) != os.path.abspath(default_cli_dir)
        )
        default_data_dir = resolve_default_data_dir()
        if auth_spans_cache_path is None:
            auth_spans_cache_path = (
                os.path.join(self.cli_dir, ".review_data", "cli_auth_spans.json")
                if is_custom_cli_dir
                else os.path.join(default_data_dir, "cli_auth_spans.json")
            )
        self.auth_tracker = CliLogAuthTracker(archive_path=auth_spans_cache_path)
        if quota_cache_path is not None:
            cache_path = quota_cache_path
        elif is_custom_cli_dir:
            cache_path = os.path.join(self.cli_dir, ".review_data", "quota_cache.json")
        else:
            cache_path = os.path.join(default_data_dir, "quota_cache.json")
        self.quota_fetcher = QuotaFetcher(cache_file=cache_path)
        self.colab_monitor = ColabMonitor(
            cli_dir=self.cli_dir,
            colab_dir=colab_dir,
            cache_path=colab_cache_path,
            ledger_path=colab_ledger_path,
            enable_cloud_probe=enable_colab_cloud,
            colab_run_state_dir=colab_run_state_dir,
        )
        if codex_cache_path is None:
            codex_cache_path = (
                os.path.join(self.cli_dir, ".review_data", "codex_cache.json")
                if is_custom_cli_dir
                else os.path.join(default_data_dir, "codex_cache.json")
            )
        if deepseek_cache_path is None:
            deepseek_cache_path = (
                os.path.join(self.cli_dir, ".review_data", "deepseek_cache.json")
                if is_custom_cli_dir
                else os.path.join(default_data_dir, "deepseek_cache.json")
            )
        if codex_dir is None and is_custom_cli_dir:
            codex_dir = os.path.join(self.cli_dir, "_isolated_codex")
        if dsh_dir is None and is_custom_cli_dir:
            dsh_dir = os.path.join(self.cli_dir, "_isolated_dsh")
        self.codex_collector = CodexCollector(
            codex_dir=codex_dir,
            cache_path=codex_cache_path,
            enable_rpc_quota=bool(enable_quota_probe),
        )
        self.deepseek_collector = DeepSeekCollector(
            dsh_dir=dsh_dir,
            zstd_bin=zstd_bin,
            cache_path=deepseek_cache_path,
        )
        if review_db_path is None and is_custom_cli_dir:
            review_db_path = os.path.join(self.cli_dir, ".review_data", "conversation_reviews.db")
        if review_config_path is None and is_custom_cli_dir:
            review_config_path = os.path.join(self.cli_dir, ".review_data", "review_config.json")
        self.review_store = ConversationReviewStore(
            db_path=review_db_path,
            config_path=review_config_path,
            hooks_json_path=review_hooks_json_path,
            llm_call_fn=review_llm_fn,
        )
        self._review_last_sync_at: float = 0.0
        eff_rc_probe = (
            bool(enable_remote_control)
            if enable_remote_control is not None
            else (not is_custom_cli_dir)
        )
        if is_custom_cli_dir and rc_config_path is None:
            rc_config_path = os.path.join(
                self.cli_dir, ".review_data", "remote_control_config.json"
            )
        if is_custom_cli_dir and feishu_queue_dir is None:
            feishu_queue_dir = os.path.join(self.cli_dir, ".feishu_queue")
        self.remote_control_monitor = remote_control_monitor or RemoteControlMonitor(
            enable_probe=eff_rc_probe,
            config_path=rc_config_path,
            feishu_queue_dir=feishu_queue_dir,
            feishu_wake_sock=feishu_wake_sock,
        )
        eff_feishu_probe = (
            bool(enable_feishu_bridge)
            if enable_feishu_bridge is not None
            else (not is_custom_cli_dir)
        )
        self.feishu_bridge_monitor = feishu_bridge_monitor or FeishuBridgeMonitor(
            enable_probe=eff_feishu_probe
        )
        eff_approval_os = (
            bool(enable_approval_os_notify)
            if enable_approval_os_notify is not None
            else (not is_custom_cli_dir)
        )
        self.approval_notifier = ApprovalNotifier(
            allow_osascript=eff_approval_os,
            notify_fn=approval_notify_fn,
        )
        if is_custom_cli_dir and away_config_path is None:
            away_config_path = os.path.join(
                self.cli_dir, ".review_data", "away_mode_config.json"
            )
        eff_away_enable = (
            bool(enable_away_mode)
            if enable_away_mode is not None
            else (not is_custom_cli_dir)
        )
        self.away_mode_manager = away_mode_manager or AwayModeManager(
            remote_control_monitor=self.remote_control_monitor,
            feishu_bridge_monitor=self.feishu_bridge_monitor,
            config_path=away_config_path,
            feishu_queue_dir=feishu_queue_dir,
            feishu_wake_sock=feishu_wake_sock,
            enable_probe=eff_away_enable,
            power_probe_fn=away_power_probe_fn,
        )
        self._last_pending_approvals: list[dict[str, Any]] = []
        self._last_pending_scan_at: float = 0.0
        self._last_base_dirs: list[str] = [self.cli_dir]
        self._collect_flight_lock = threading.Lock()
        self._collect_flights: dict[str, list[Any]] = {}
        self._review_sync_flight_lock = threading.Lock()
        self._review_sync_slot: list[Any] | None = None

    def _active_locks(self, base_dir: str) -> set[str]:
        """Detect live open AGY conversations via non-blocking shared flock test on presence/*.lock."""
        active: set[str] = set()
        pres_dir = os.path.join(base_dir, "presence")
        if fcntl is None or not os.path.isdir(pres_dir):
            return active
        for lock_path in glob.glob(os.path.join(pres_dir, "*.lock")):
            cid = os.path.basename(lock_path)[:-5]
            fd = -1
            try:
                fd = os.open(lock_path, os.O_RDONLY)
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                active.add(cid)
            except OSError:
                pass
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        return active

    def _load_annotations(self, base_dir: str) -> dict[str, dict[str, Any]]:
        ann_map: dict[str, dict[str, Any]] = {}
        ann_dir = os.path.join(base_dir, "annotations")
        if not os.path.isdir(ann_dir):
            return ann_map
        for p in glob.glob(os.path.join(ann_dir, "*.pbtxt")):
            try:
                st = os.stat(p)
            except OSError:
                continue
            cached = lru_get(self._ann_cache, p, None)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                parsed = cached[2]
            else:
                parsed = parse_pbtxt_annotation(p)
                lru_set(self._ann_cache, p, (st.st_mtime_ns, st.st_size, parsed), 1024)
            cid = os.path.basename(p)[:-6]
            ann_map[cid] = parsed
        return ann_map

    def _load_sqlite_summaries(self, base_dir: str, surface: str) -> dict[str, dict[str, Any]]:
        db_path = os.path.join(base_dir, "conversation_summaries.db")
        try:
            st = os.stat(db_path)
        except OSError:
            return {}

        cached = lru_get(self._sqlite_cache, db_path, None)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]

        sql = """
            SELECT conversation_id, title, preview, step_count, last_modified_time,
                   workspace_uris, status, parent_conversation_id, nesting_depth,
                   agent_name, app_data_dir, group_id
            FROM conversation_summaries
        """
        attempts = (
            (f"file:{db_path}?mode=ro", 1.0, 0.0),
            (f"file:{db_path}?mode=ro", 1.5, 0.06),
            (f"file:{db_path}?immutable=1", 0.5, 0.0),
        )
        for uri_arg, tm, delay in attempts:
            if delay > 0:
                time.sleep(delay)
            conn = None
            try:
                conn = sqlite3.connect(uri_arg, uri=True, timeout=tm)
                conn.row_factory = sqlite3.Row
                rows_map: dict[str, dict[str, Any]] = {}
                for r in conn.execute(sql).fetchall():
                    d = dict(r)
                    d["surface"] = surface
                    rows_map[d["conversation_id"]] = d
                lru_set(self._sqlite_cache, db_path, (st.st_mtime_ns, st.st_size, rows_map), 16)
                return rows_map
            except sqlite3.Error:
                continue
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass

        return cached[2] if cached is not None else {}

    def _update_transcript(self, cid: str, tp_path: str) -> TranscriptCacheEntry | None:
        try:
            st = os.stat(tp_path)
        except OSError:
            return None

        entry = lru_get(self._transcript_cache, tp_path, None)
        if entry is not None and entry.mtime_ns == st.st_mtime_ns and entry.size == st.st_size:
            return entry

        # Reset if shrunk/rewritten (e.g. /compact), otherwise read incrementally from previous offset
        if entry is None or st.st_size < entry.size:
            entry = TranscriptCacheEntry(path=tp_path)

        try:
            with open(tp_path, "rb") as f:
                f.seek(entry.offset)
                chunk = f.read()
        except OSError:
            return entry

        if not chunk:
            entry.mtime_ns = st.st_mtime_ns
            entry.size = st.st_size
            return entry

        # Only advance up to the last complete newline (or complete JSON object) so partial writes are safe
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
            has_user = not entry.first_prompt and b'"USER_INPUT"' in raw_line
            has_step = b'"step_index"' in raw_line
            has_tok = b'"input_tokens"' in raw_line or b'"output_tokens"' in raw_line
            if not (has_user or has_step or has_tok):
                continue
            try:
                obj = json.loads(raw_line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            s_idx = int(obj.get("step_index") or 0)
            if s_idx > entry.last_step_index:
                entry.last_step_index = s_idx
            if has_user and obj.get("type") == "USER_INPUT":
                entry.first_prompt = clean_user_preview(obj.get("content", ""))
            if not has_tok:
                continue
            in_tok = int(obj.get("input_tokens") or 0)
            cache_tok = int(obj.get("cache_read_tokens") or 0)
            out_tok = int(obj.get("output_tokens") or 0)
            if in_tok == 0 and cache_tok == 0 and out_tok == 0:
                continue
            epoch = parse_iso_epoch(obj.get("created_at", ""))
            if epoch <= 0:
                epoch = int(st.st_mtime)
            raw_model = obj.get("model")
            if raw_model:
                entry.last_model = str(raw_model)
            model = entry.last_model or "gemini-unspecified"
            entry.steps.append((epoch, model, in_tok, cache_tok, out_tok))
            if epoch > entry.last_step_epoch:
                entry.last_step_epoch = epoch

        lru_set(self._transcript_cache, tp_path, entry, 1024)
        lru_set(self._transcript_by_cid, cid, entry, 1024)
        return entry

    def _scan_and_aggregate_agy(
        self,
        *,
        win_key: str,
        now_sec: int,
        update_approvals: bool = True,
    ) -> dict[str, Any]:
        """Scan AGY local artifacts + single-pass CLI logs and aggregate per-provider threads."""
        win_seconds = self.WINDOWS[win_key]
        cutoff = (now_sec - win_seconds) if win_seconds > 0 else 0

        with self._lock:
            surfaces: list[tuple[str, str]] = [("cli", self.cli_dir)]
            if self.include_desktop and os.path.isdir(self.desktop_dir) and os.path.abspath(self.desktop_dir) != os.path.abspath(self.cli_dir):
                surfaces.append(("desktop", self.desktop_dir))

            meta_map: dict[str, dict[str, Any]] = {}
            ann_map: dict[str, dict[str, Any]] = {}
            active_locks: set[str] = set()
            transcripts: dict[str, TranscriptCacheEntry] = {}
            conv_surface: dict[str, str] = {}

            for surf_name, base_dir in surfaces:
                if not os.path.isdir(base_dir):
                    continue
                for cid, row in self._load_sqlite_summaries(base_dir, surf_name).items():
                    if cid not in meta_map or surf_name == "cli":
                        meta_map[cid] = row
                        conv_surface[cid] = (
                            "desktop" if row.get("app_data_dir") == "antigravity" else surf_name
                        )
                ann_map.update(self._load_annotations(base_dir))
                active_locks.update(self._active_locks(base_dir))

                brain_root = os.path.join(base_dir, "brain")
                if os.path.isdir(brain_root):
                    for bd in glob.glob(os.path.join(brain_root, "*")):
                        cid = os.path.basename(bd)
                        tp = os.path.join(bd, ".system_generated", "logs", "transcript.jsonl")
                        if os.path.isfile(tp):
                            entry = self._update_transcript(cid, tp)
                            if entry is not None:
                                prev = transcripts.get(cid)
                                if prev is None or len(entry.steps) >= len(prev.steps):
                                    transcripts[cid] = TranscriptCacheEntry(
                                        path=entry.path,
                                        mtime_ns=entry.mtime_ns,
                                        size=entry.size,
                                        offset=entry.offset,
                                        steps=list(entry.steps),
                                        first_prompt=entry.first_prompt,
                                        last_step_epoch=entry.last_step_epoch,
                                        last_model=entry.last_model,
                                        last_step_index=entry.last_step_index,
                                    )
                                    conv_surface.setdefault(cid, surf_name)

        all_cids = set(meta_map.keys()) | set(transcripts.keys()) | set(ann_map.keys())

        def find_root(cid: str) -> str:
            seen: set[str] = set()
            curr = cid
            while curr in meta_map:
                pid = (meta_map[curr].get("parent_conversation_id") or "").strip()
                if not pid or pid in seen:
                    break
                seen.add(curr)
                if pid not in all_cids:
                    break
                curr = pid
            return curr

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
            for tr in transcripts.values():
                if tr.steps and tr.steps[0][0] < earliest:
                    earliest = tr.steps[0][0]
            span = max(3600, now_sec - earliest)
            bucket_sec = max(3600, ((span // 28) // 3600 + 1) * 3600)
            timeline_start = now_sec - bucket_sec * 28

        timeline_start = (timeline_start // bucket_sec) * bucket_sec
        num_buckets = max(1, ((now_sec - timeline_start) // bucket_sec) + 1)

        base_dirs = [b for _, b in surfaces]
        with self._lock:
            self._last_base_dirs = base_dirs
            _, _, latest_auth, evidence_windows, raw_pending = self.auth_tracker.scan_all(
                base_dirs,
                now_sec,
                active_locks=active_locks,
                transcripts=transcripts,
                find_root=find_root,
            )

        def best_auth_window(target_cid: str, epoch: int) -> dict[str, Any] | None:
            best_w: dict[str, Any] | None = None
            best_score: tuple[int, int, int, int, int, int] = (-1, -1, -1, -1, -1, -1)
            for w in evidence_windows.get(target_cid, ()):
                if w["eff_start"] <= epoch <= w["eff_end"]:
                    live_end = max(w["end_epoch"], now_sec) if w["is_live"] else w["end_epoch"]
                    in_strict = 1 if (w["start_epoch"] <= epoch <= live_end) else 0
                    in_exact = 1 if (w["start_epoch"] - 2 <= epoch <= live_end + 2) else 0
                    has_turn = 1 if w["has_turn"] else 0
                    active_live = 1 if (w["is_live"] or not w["stopped"]) else 0
                    score = (in_strict, in_exact, has_turn, active_live, w["start_epoch"], w["end_epoch"])
                    if score > best_score:
                        best_score = score
                        best_w = w
            return best_w

        def classify_step_provider(
            cid: str, rid: str, model: str, epoch: int
        ) -> tuple[str, str]:
            if is_aistudio_custom_model(model):
                return "aistudio", ""
            w = best_auth_window(cid, epoch)
            if w is not None:
                return provider_from_auth_method(w["auth_method"]), w["quota_project"]
            if rid and rid != cid:
                rw = best_auth_window(rid, epoch)
                if rw is not None:
                    return provider_from_auth_method(rw["auth_method"]), rw["quota_project"]
            return "subscription", ""

        sub_steps: dict[str, list[tuple[int, str, int, int, int]]] = {}
        vtx_steps: dict[str, list[tuple[int, str, int, int, int]]] = {}
        ais_steps: dict[str, list[tuple[int, str, int, int, int]]] = {}
        vtx_projects: dict[str, set[str]] = defaultdict(set)

        for cid in all_cids:
            tr = transcripts.get(cid)
            if not tr or not tr.steps:
                continue
            rid = find_root(cid)
            s_list: list[tuple[int, str, int, int, int]] = []
            v_list: list[tuple[int, str, int, int, int]] = []
            a_list: list[tuple[int, str, int, int, int]] = []
            for step in tr.steps:
                prov, proj = classify_step_provider(cid, rid, step[1], step[0])
                if prov == "vertex":
                    v_list.append(step)
                    if proj:
                        vtx_projects[cid].add(proj)
                        vtx_projects[rid].add(proj)
                elif prov == "aistudio":
                    clean_mod = normalize_aistudio_model_name(step[1])
                    a_list.append((step[0], clean_mod, step[2], step[3], step[4]))
                else:
                    s_list.append(step)
            if s_list:
                sub_steps[cid] = s_list
            if v_list:
                vtx_steps[cid] = v_list
            if a_list:
                ais_steps[cid] = a_list

        shared_ctx = {
            "all_cids": all_cids,
            "meta_map": meta_map,
            "ann_map": ann_map,
            "active_locks": active_locks,
            "conv_surface": conv_surface,
            "transcripts": transcripts,
            "find_root": find_root,
            "latest_auth": latest_auth,
            "win_key": win_key,
            "now_sec": now_sec,
            "cutoff": cutoff,
            "timeline_start": timeline_start,
            "bucket_sec": bucket_sec,
            "num_buckets": num_buckets,
        }

        sub_view = self._aggregate_provider(
            steps_by_cid=sub_steps,
            provider="subscription",
            vtx_projects=vtx_projects,
            **shared_ctx,
        )
        vtx_view = self._aggregate_provider(
            steps_by_cid=vtx_steps,
            provider="vertex",
            vtx_projects=vtx_projects,
            **shared_ctx,
        )
        ais_view = self._aggregate_provider(
            steps_by_cid=ais_steps,
            provider="aistudio",
            vtx_projects=vtx_projects,
            **shared_ctx,
        )

        threads = sub_view["threads"]
        vtx_threads = vtx_view["threads"]
        ais_threads = ais_view["threads"]

        prov_by_cid: dict[str, str] = {}
        for prov_key, plist in (
            ("subscription", threads),
            ("vertex", vtx_threads),
            ("aistudio", ais_threads),
        ):
            for th in plist:
                prov_by_cid[th["id"]] = prov_key
                for ch in th.get("children") or []:
                    if ch.get("id"):
                        prov_by_cid[ch["id"]] = prov_key

        pending_approvals = self._enrich_pending_confirmations(
            raw_pending,
            now_sec=now_sec,
            meta_map=meta_map,
            ann_map=ann_map,
            conv_surface=conv_surface,
            latest_auth=latest_auth,
            prov_by_cid=prov_by_cid,
        )
        pending_by_cid: dict[str, dict[str, Any]] = {}
        pending_by_root: dict[str, dict[str, Any]] = {}
        for pa in pending_approvals:
            pending_by_cid.setdefault(pa["conv_id"], pa)
            pending_by_root.setdefault(pa["root_id"], pa)
        for th in threads + vtx_threads + ais_threads:
            pa_self = pending_by_cid.get(th["id"])
            pa_any = pa_self or pending_by_root.get(th["id"])
            th["pending_approval"] = pa_any
            for ch in th.get("children") or []:
                ch["pending_approval"] = pending_by_cid.get(ch.get("id") or "")

        rev_cfg = self.review_store.get_config()
        if update_approvals:
            with self._pending_lock:
                self._last_pending_approvals = list(pending_approvals)
                self._last_pending_scan_at = time.time()
            self.approval_notifier.process(
                pending_approvals,
                enabled=bool(rev_cfg.get("approval_os_notify", False)),
            )
            self.away_mode_manager.process_pending_approvals(
                pending_approvals,
                now_sec=now_sec,
            )

        return {
            "win_seconds": win_seconds,
            "timeline_start": timeline_start,
            "bucket_sec": bucket_sec,
            "num_buckets": num_buckets,
            "all_cids": all_cids,
            "meta_map": meta_map,
            "ann_map": ann_map,
            "active_locks": active_locks,
            "transcripts": transcripts,
            "conv_surface": conv_surface,
            "find_root": find_root,
            "latest_auth": latest_auth,
            "evidence_windows": evidence_windows,
            "sub_steps": sub_steps,
            "vtx_projects": vtx_projects,
            "sub_view": sub_view,
            "vtx_view": vtx_view,
            "ais_view": ais_view,
            "threads": threads,
            "vtx_threads": vtx_threads,
            "ais_threads": ais_threads,
            "pending_approvals": pending_approvals,
            "rev_cfg": rev_cfg,
        }

    def collect(
        self,
        window: str = "5h",
        refresh_quota: bool = False,
        blocking_quota: bool = False,
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Collect and aggregate per-thread token statistics for the requested window."""
        win_key = window if window in self.WINDOWS else "5h"
        if now_epoch is not None or refresh_quota or blocking_quota:
            return self._collect_impl(
                win_key=win_key,
                refresh_quota=refresh_quota,
                blocking_quota=blocking_quota,
                now_epoch=now_epoch,
            )

        slot: list[Any] | None = None
        is_leader = False
        with self._collect_flight_lock:
            existing = self._collect_flights.get(win_key)
            if existing is not None:
                slot = existing
            else:
                slot = [threading.Event(), None, None]
                self._collect_flights[win_key] = slot
                is_leader = True

        if not is_leader and slot is not None:
            slot[0].wait(timeout=45.0)
            if slot[2] is not None:
                raise slot[2]
            if slot[1] is not None:
                return slot[1]
            return self._collect_impl(
                win_key=win_key,
                refresh_quota=False,
                blocking_quota=False,
                now_epoch=None,
            )

        assert slot is not None
        try:
            res = self._collect_impl(
                win_key=win_key,
                refresh_quota=False,
                blocking_quota=False,
                now_epoch=None,
            )
            slot[1] = res
            return res
        except BaseException as exc:
            slot[2] = exc
            raise
        finally:
            slot[0].set()
            with self._collect_flight_lock:
                if self._collect_flights.get(win_key) is slot:
                    self._collect_flights.pop(win_key, None)

    def _collect_impl(
        self,
        *,
        win_key: str,
        refresh_quota: bool,
        blocking_quota: bool,
        now_epoch: int | None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        now_sec = now_epoch if now_epoch is not None else int(time.time())
        with ThreadPoolExecutor(max_workers=5, thread_name_prefix="agy-sub") as pool:
            fut_rc = pool.submit(
                self.remote_control_monitor.collect,
                force_refresh=refresh_quota,
                now_sec=now_sec,
            )
            fut_fb = pool.submit(
                self.feishu_bridge_monitor.collect,
                force_refresh=refresh_quota,
                now_sec=now_sec,
            )
            fut_codex = pool.submit(
                self.codex_collector.collect,
                window=win_key,
                now_epoch=now_sec,
                refresh_quota=refresh_quota,
            )
            fut_dsh = pool.submit(
                self.deepseek_collector.collect,
                window=win_key,
                now_epoch=now_sec,
            )
            fut_quota = pool.submit(
                self.quota_fetcher.get_quota,
                force_refresh=refresh_quota,
                blocking=blocking_quota,
            )
            agy = self._scan_and_aggregate_agy(
                win_key=win_key,
                now_sec=now_sec,
                update_approvals=True,
            )
            remote_control_info = fut_rc.result()
            feishu_bridge_info = fut_fb.result()
            try:
                codex_info = fut_codex.result()
            except Exception:
                codex_info = CodexCollector._empty_payload(win_key, now_sec)
            try:
                deepseek_info = fut_dsh.result()
            except Exception:
                deepseek_info = DeepSeekCollector._empty_payload(win_key, now_sec)
            raw_quota = fut_quota.result()

        win_seconds = agy["win_seconds"]
        timeline_start = agy["timeline_start"]
        bucket_sec = agy["bucket_sec"]
        num_buckets = agy["num_buckets"]
        all_cids = agy["all_cids"]
        meta_map = agy["meta_map"]
        ann_map = agy["ann_map"]
        active_locks = agy["active_locks"]
        transcripts = agy["transcripts"]
        conv_surface = agy["conv_surface"]
        find_root = agy["find_root"]
        latest_auth = agy["latest_auth"]
        evidence_windows = agy["evidence_windows"]
        sub_steps = agy["sub_steps"]
        vtx_projects = agy["vtx_projects"]
        sub_view = agy["sub_view"]
        vtx_view = agy["vtx_view"]
        ais_view = agy["ais_view"]
        threads = agy["threads"]
        vtx_threads = agy["vtx_threads"]
        ais_threads = agy["ais_threads"]
        pending_approvals = agy["pending_approvals"]
        rev_cfg = agy["rev_cfg"]

        colab_info = self.colab_monitor.collect(
            threads=threads + vtx_threads + ais_threads,
            external_threads={"codex": codex_info.get("threads", []), "deepseek": deepseek_info.get("threads", [])},
            find_root_fn=find_root,
            window_seconds=win_seconds,
            now_sec=now_sec,
            timeline_start=timeline_start,
            bucket_sec=bucket_sec,
            num_buckets=num_buckets,
            refresh_cloud=refresh_quota,
            blocking_cloud=blocking_quota,
            active_cids=active_locks,
        )

        # Actionable diagnostics ("Why is my quota / CCU / Vertex / AI Studio bill dropping fast?")
        sub_pending = [p for p in pending_approvals if p["provider"] == "subscription"]
        vtx_pending = [p for p in pending_approvals if p["provider"] == "vertex"]
        ais_pending = [p for p in pending_approvals if p["provider"] == "aistudio"]
        diagnostics = self._build_diagnostics(
            threads,
            win_key,
            colab_info,
            provider="subscription",
            pending_approvals=sub_pending,
            remote_control=remote_control_info,
            feishu_bridge=feishu_bridge_info,
        )
        vtx_diagnostics = self._build_diagnostics(
            vtx_threads,
            win_key,
            None,
            provider="vertex",
            pending_approvals=vtx_pending,
        )
        ais_diagnostics = self._build_diagnostics(
            ais_threads,
            win_key,
            None,
            provider="aistudio",
            pending_approvals=ais_pending,
        )

        sub_tot = sub_view["totals"]
        vtx_tot = vtx_view["totals"]
        ais_tot = ais_view["totals"]
        all_quota_projects = sorted(
            {p for projs in vtx_projects.values() for p in projs if p}
        )
        combined_weighted = (
            sub_tot["weighted_tokens"]
            + vtx_tot["weighted_tokens"]
            + ais_tot["weighted_tokens"]
        )
        vtx_share_of_total = (
            round(vtx_tot["weighted_tokens"] / combined_weighted, 4)
            if combined_weighted > 0
            else 0.0
        )
        ais_share_of_total = (
            round(ais_tot["weighted_tokens"] / combined_weighted, 4)
            if combined_weighted > 0
            else 0.0
        )
        detected_aistudio_in_logs = bool(
            ais_tot["all_calls"] > 0
            or any(
                is_aistudio_auth_method(w.get("auth_method", ""))
                for wlist in evidence_windows.values()
                for w in wlist
            )
        )
        ais_config = self._inspect_aistudio_config(
            detected_in_logs=detected_aistudio_in_logs,
            active_count=ais_tot["active_terminal_count"],
            all_calls=ais_tot["all_calls"],
        )

        quota_info = self._enrich_quota_capacity(
            raw_quota,
            sub_steps=sub_steps,
            now_sec=now_sec,
        )
        codex_tot = codex_info.get("summary") or {}
        dsh_tot = deepseek_info.get("summary") or {}
        all_channels_weighted = (
            combined_weighted
            + float(codex_tot.get("weighted_tokens") or 0.0)
            + float(dsh_tot.get("weighted_tokens") or 0.0)
        )
        projects = self._build_projects_rollup(
            sub_threads=threads,
            vtx_threads=vtx_threads,
            ais_threads=ais_threads,
            cdx_threads=list(codex_info.get("threads") or []),
            dsh_threads=list(deepseek_info.get("threads") or []),
            total_combined_weighted=all_channels_weighted,
            total_win_ccu=float((colab_info.get("ccu") or {}).get("win_used_ccu") or 0.0),
        )

        review_counts = self._sync_review_store_from_scan(
            all_cids=all_cids,
            meta_map=meta_map,
            ann_map=ann_map,
            active_locks=active_locks,
            transcripts=transcripts,
            conv_surface=conv_surface,
            find_root=find_root,
            latest_auth=latest_auth,
            all_threads=threads + vtx_threads + ais_threads,
            now_sec=now_sec,
        )
        away_mode_info = self.away_mode_manager.get_snapshot(
            rc_info=remote_control_info,
            fb_info=feishu_bridge_info,
            pending_count=len(pending_approvals),
            now_sec=now_sec,
        )
        activity = collect_activity(agy, codex_info, deepseek_info, now_sec)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

        return {
            "generated_at": now_sec,
            "elapsed_ms": elapsed_ms,
            "activity": activity,
            "window": win_key,
            "window_seconds": win_seconds,
            "quota": quota_info,
            "colab": colab_info,
            "remote_control": remote_control_info,
            "feishu_bridge": feishu_bridge_info,
            "away_mode": away_mode_info,
            "projects": projects,
            "codex": codex_info,
            "deepseek": deepseek_info,
            "summary": {
                **sub_tot,
                "usd_to_hkd": USD_TO_HKD_RATE,
                "active_colab_gpus": colab_info["fleet"]["active_count"],
                "colab_burn_rate_hourly": colab_info["ccu"]["burn_rate_hourly"],
                "colab_agent_jobs_live": colab_info["fleet"].get("agent_jobs_live_count", 0),
                "colab_grabbing_count": colab_info["fleet"].get("grabbing_count", 0),
                "colab_bootstrapping_count": colab_info["fleet"].get("bootstrapping_count", 0),
                "colab_warm_hold_count": colab_info["fleet"].get("warm_hold_count", 0),
                "vertex_calls": vtx_tot["calls"],
                "vertex_gross_tokens": vtx_tot["gross_tokens"],
                "vertex_weighted": vtx_tot["weighted_tokens"],
                "vertex_est_cost_usd": vtx_tot["est_cost_usd"],
                "vertex_all_est_cost_usd": vtx_tot["all_est_cost_usd"],
                "vertex_active_count": vtx_tot["active_terminal_count"],
                "aistudio_calls": ais_tot["calls"],
                "aistudio_all_calls": ais_tot["all_calls"],
                "aistudio_gross_tokens": ais_tot["gross_tokens"],
                "aistudio_weighted": ais_tot["weighted_tokens"],
                "aistudio_est_cost_usd": ais_tot["est_cost_usd"],
                "aistudio_all_est_cost_usd": ais_tot["all_est_cost_usd"],
                "aistudio_active_count": ais_tot["active_terminal_count"],
                "codex_calls": codex_tot.get("calls", 0),
                "codex_active_count": codex_tot.get("active_terminal_count", 0),
                "codex_est_cost_usd": codex_tot.get("est_cost_usd", 0.0),
                "codex_all_est_cost_usd": codex_tot.get("all_est_cost_usd", 0.0),
                "deepseek_calls": dsh_tot.get("calls", 0),
                "deepseek_active_count": dsh_tot.get("active_terminal_count", 0),
                "deepseek_est_cost_usd": dsh_tot.get("est_cost_usd", 0.0),
                "deepseek_est_cost_cny": dsh_tot.get("est_cost_cny", 0.0),
                "deepseek_all_est_cost_cny": dsh_tot.get("all_est_cost_cny", 0.0),
                "project_count": len(projects),
                "cross_channel_project_count": sum(
                    1
                    for p in projects
                    if len(p["providers"]) >= 2
                ),
                "review_total_sessions": review_counts.get("total_sessions", 0),
                "review_running_count": review_counts.get("running_count", 0),
                "review_completed_count": review_counts.get("completed_count", 0),
                "review_error_count": review_counts.get("error_count", 0),
                "review_total_turns": review_counts.get("total_turns", 0),
                "review_hook_synced_count": review_counts.get("hook_synced_count", 0),
                "pending_approval_count": len(pending_approvals),
                "approval_os_notify": bool(rev_cfg.get("approval_os_notify", False)),
            },
            "pending_approvals": pending_approvals,
            "timeline": sub_view["timeline"],
            "models": sub_view["models"],
            "diagnostics": diagnostics,
            "threads": threads,
            "vertex": {
                "summary": {
                    **vtx_tot,
                    "usd_to_hkd": USD_TO_HKD_RATE,
                    "quota_projects": all_quota_projects,
                    "share_of_total_weighted": vtx_share_of_total,
                },
                "diagnostics": vtx_diagnostics,
                "timeline": vtx_view["timeline"],
                "models": vtx_view["models"],
                "threads": vtx_threads,
            },
            "aistudio": {
                "summary": {
                    **ais_tot,
                    "usd_to_hkd": USD_TO_HKD_RATE,
                    "share_of_total_weighted": ais_share_of_total,
                },
                "config": ais_config,
                "diagnostics": ais_diagnostics,
                "timeline": ais_view["timeline"],
                "models": ais_view["models"],
                "threads": ais_threads,
            },
        }

    def _sync_review_store_from_scan(
        self,
        *,
        all_cids: set[str],
        meta_map: dict[str, dict[str, Any]],
        ann_map: dict[str, dict[str, Any]],
        active_locks: set[str],
        transcripts: dict[str, TranscriptCacheEntry],
        conv_surface: dict[str, str],
        find_root: Any,
        latest_auth: dict[str, tuple[str, str, int]],
        all_threads: list[dict[str, Any]],
        now_sec: int,
    ) -> dict[str, int]:
        """Feed already-discovered AGY sessions & transcripts into ConversationReviewStore."""
        root_rollups: dict[str, dict[str, int]] = defaultdict(
            lambda: {
                "in_tokens": 0,
                "cache_tokens": 0,
                "out_tokens": 0,
                "gross_tokens": 0,
                "subagent_count": 0,
            }
        )
        root_sub_cids: dict[str, set[str]] = defaultdict(set)
        for t in all_threads:
            rid = str(t.get("id") or "")
            if not rid:
                continue
            a = t.get("all") or {}
            rr = root_rollups[rid]
            rr["in_tokens"] += int(a.get("in_tokens") or 0)
            rr["cache_tokens"] += int(a.get("cache_tokens") or 0)
            rr["out_tokens"] += int(a.get("out_tokens") or 0)
            rr["gross_tokens"] += int(a.get("gross_tokens") or 0)
            for ch in t.get("children") or []:
                if ch.get("id"):
                    root_sub_cids[rid].add(str(ch["id"]))
        for rid, sset in root_sub_cids.items():
            root_rollups[rid]["subagent_count"] = len(sset)

        # Fallback subagent counts for DB children without token steps yet
        sub_counts_raw: dict[str, int] = defaultdict(int)
        for cid in all_cids:
            rid = find_root(cid)
            if cid != rid:
                sub_counts_raw[rid] += 1

        sessions_meta: list[dict[str, Any]] = []
        for cid in all_cids:
            m = meta_map.get(cid, {})
            rm = meta_map.get(find_root(cid), {})
            ann = ann_map.get(cid, {})
            tr = transcripts.get(cid)
            if tr is None and not m:
                continue
            rid = find_root(cid)
            is_subagent = (cid != rid) or (int(m.get("nesting_depth") or 0) > 0)
            _, ws_full = format_workspace(m.get("workspace_uris", "") or rm.get("workspace_uris", ""))

            custom_title = redact_secret_text(ann.get("title") or "")
            auto_title = redact_secret_text((m.get("title") or "").strip())
            agent_name_clean = redact_secret_text((m.get("agent_name") or "").strip())
            preview = (m.get("preview") or (tr.first_prompt if tr else "") or "").strip()
            title = (
                custom_title
                or auto_title
                or agent_name_clean
                or clean_user_preview(preview)
                or f"Thread {cid[:8]}"
            )

            auth_info = latest_auth.get(cid) or latest_auth.get(rid)
            prov = provider_from_auth_method(auth_info[0]) if auth_info else "subscription"
            if not auth_info and tr and tr.last_model and is_aistudio_custom_model(tr.last_model):
                prov = "aistudio"

            is_running = m.get("status") == "CASCADE_RUN_STATUS_RUNNING"
            is_open = cid in active_locks
            steps = tr.steps if tr else []
            first_ep = min((s[0] for s in steps), default=0)
            last_step_ep = max((s[0] for s in steps), default=0)
            last_ep = max(last_step_ep, parse_iso_epoch(str(m.get("last_modified_time") or "")))

            if not is_subagent and cid in root_rollups:
                rr = root_rollups[cid]
                in_tok = rr["in_tokens"]
                cache_tok = rr["cache_tokens"]
                out_tok = rr["out_tokens"]
                gross_tok = rr["gross_tokens"]
                sub_cnt = max(rr["subagent_count"], sub_counts_raw.get(cid, 0))
            else:
                in_tok = sum(s[2] for s in steps)
                cache_tok = sum(s[3] for s in steps)
                out_tok = sum(s[4] for s in steps)
                gross_tok = in_tok + cache_tok + out_tok
                sub_cnt = sub_counts_raw.get(cid, 0) if not is_subagent else 0

            sessions_meta.append(
                {
                    "session_id": cid,
                    "root_session_id": rid,
                    "is_subagent": is_subagent,
                    "agent_name": agent_name_clean,
                    "title": title,
                    "cwd": ws_full,
                    "surface": conv_surface.get(cid, "cli"),
                    "provider": prov,
                    "transcript_path": tr.path if tr else "",
                    "is_running": is_running,
                    "is_terminal_open": is_open,
                    "subagent_count": sub_cnt,
                    "in_tokens": in_tok,
                    "cache_tokens": cache_tok,
                    "out_tokens": out_tok,
                    "gross_tokens": gross_tok,
                    "started_at": first_ep,
                    "last_active_at": last_ep,
                }
            )

        counts = self.review_store.sync_from_snapshot(
            sessions_meta=sessions_meta,
            now_sec=now_sec,
        )
        self._review_last_sync_at = time.time()
        return counts

    def _enrich_pending_confirmations(
        self,
        raw_pending: list[dict[str, Any]],
        *,
        now_sec: int,
        meta_map: dict[str, dict[str, Any]],
        ann_map: dict[str, dict[str, Any]],
        conv_surface: dict[str, str],
        latest_auth: dict[str, tuple[str, str, int]],
        prov_by_cid: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        enriched: list[dict[str, Any]] = []
        prov_map = prov_by_cid or {}
        for raw in raw_pending:
            cid = str(raw.get("conv_id") or "")
            rid = str(raw.get("root_id") or cid)
            m = meta_map.get(cid) or meta_map.get(rid) or {}
            rm = meta_map.get(rid) or m
            ann = ann_map.get(cid) or ann_map.get(rid) or {}
            ws_short, ws_full = format_workspace(
                m.get("workspace_uris", "") or rm.get("workspace_uris", "")
            )
            custom_t = redact_secret_text(ann.get("title") or "")
            auto_t = redact_secret_text((m.get("title") or "").strip())
            ag_name = redact_secret_text((m.get("agent_name") or "").strip())
            prev_txt = clean_user_preview(m.get("preview") or "")
            title = custom_t or auto_t or ag_name or prev_txt or f"Thread {cid[:8]}"
            auth_info = latest_auth.get(cid) or latest_auth.get(rid)
            provider = (
                prov_map.get(cid)
                or prov_map.get(rid)
                or (provider_from_auth_method(auth_info[0]) if auth_info else "subscription")
            )
            surfaced_at = int(raw.get("surfaced_at") or now_sec)
            step_idx = int(raw.get("step_idx") or 0)
            is_subagent = (cid != rid) or (int(m.get("nesting_depth") or 0) > 0)
            enriched.append(
                {
                    "key": f"{cid}:{step_idx}:{surfaced_at}",
                    "conv_id": cid,
                    "root_id": rid,
                    "short_id": cid[:8],
                    "is_subagent": is_subagent,
                    "agent_name": ag_name,
                    "title": title,
                    "cwd": ws_full,
                    "workspace_short": ws_short or (os.path.basename(ws_full) if ws_full else ""),
                    "provider": provider,
                    "surface": conv_surface.get(cid, conv_surface.get(rid, "cli")),
                    "tool_name": str(raw.get("tool_name") or "Tool"),
                    "step_idx": step_idx,
                    "surfaced_at": surfaced_at,
                    "wait_sec": max(0, now_sec - surfaced_at),
                    "log_file": str(raw.get("log_file") or ""),
                    "is_terminal_open": bool(raw.get("is_terminal_open")),
                }
            )
        return enriched

    def poll_pending_approvals(self, now_epoch: int | None = None) -> list[dict[str, Any]]:
        """Lightweight pending tool-confirmation check for fast background OS notifications."""
        now_sec = now_epoch if now_epoch is not None else int(time.time())
        surfaces: list[tuple[str, str]] = [("cli", self.cli_dir)]
        if (
            self.include_desktop
            and os.path.isdir(self.desktop_dir)
            and os.path.abspath(self.desktop_dir) != os.path.abspath(self.cli_dir)
        ):
            surfaces.append(("desktop", self.desktop_dir))
        base_dirs = [b for _, b in surfaces]

        with self._lock:
            active_locks: set[str] = set()
            meta_map: dict[str, dict[str, Any]] = {}
            ann_map: dict[str, dict[str, Any]] = {}
            conv_surface: dict[str, str] = {}
            for surf_name, base_dir in surfaces:
                if not os.path.isdir(base_dir):
                    continue
                active_locks.update(self._active_locks(base_dir))
                for cid, row in self._load_sqlite_summaries(base_dir, surf_name).items():
                    if cid not in meta_map or surf_name == "cli":
                        meta_map[cid] = row
                        conv_surface[cid] = (
                            "desktop" if row.get("app_data_dir") == "antigravity" else surf_name
                        )

            all_cids = set(meta_map.keys()) | set(self._transcript_by_cid.keys())

            def find_root(cid: str) -> str:
                seen: set[str] = set()
                curr = cid
                while curr in meta_map:
                    pid = (meta_map[curr].get("parent_conversation_id") or "").strip()
                    if not pid or pid in seen:
                        break
                    seen.add(curr)
                    if pid not in all_cids:
                        break
                    curr = pid
                return curr

            log_entries, disk_locks = self.auth_tracker._collect_log_entries(
                base_dirs, include_presence=True
            )
            raw_pending = self.auth_tracker._filter_pending_from_entries(
                log_entries,
                disk_locks,
                now_sec,
                active_locks=active_locks,
                transcripts=self._transcript_by_cid,
                find_root=find_root,
            )
            # Refresh transcript step index on only candidate pending cids if files grew since last full scan
            if raw_pending:
                refreshed = False
                for pc in raw_pending:
                    pc_cid = pc["conv_id"]
                    for _, base_dir in surfaces:
                        tp = os.path.join(base_dir, "brain", pc_cid, ".system_generated", "logs", "transcript.jsonl")
                        if os.path.isfile(tp):
                            tr_new = self._update_transcript(pc_cid, tp)
                            if tr_new is not None and tr_new.last_step_index > pc["step_idx"]:
                                refreshed = True
                if refreshed:
                    raw_pending = self.auth_tracker._filter_pending_from_entries(
                        log_entries,
                        disk_locks,
                        now_sec,
                        active_locks=active_locks,
                        transcripts=self._transcript_by_cid,
                        find_root=find_root,
                    )
                for _, base_dir in surfaces:
                    if os.path.isdir(base_dir):
                        ann_map.update(self._load_annotations(base_dir))
            _, _, latest_auth, _ = (
                self.auth_tracker._build_auth_from_entries(log_entries, now_sec)
                if raw_pending
                else ({}, {}, {}, {})
            )

        pending_approvals = self._enrich_pending_confirmations(
            raw_pending,
            now_sec=now_sec,
            meta_map=meta_map,
            ann_map=ann_map,
            conv_surface=conv_surface,
            latest_auth=latest_auth,
        )
        with self._pending_lock:
            self._last_pending_approvals = list(pending_approvals)
            self._last_pending_scan_at = time.time()
        rev_cfg = self.review_store.get_config()
        self.approval_notifier.process(
            pending_approvals,
            enabled=bool(rev_cfg.get("approval_os_notify", False)),
        )
        self.away_mode_manager.process_pending_approvals(
            pending_approvals,
            now_sec=now_sec,
        )
        return pending_approvals

    def _overlay_review_pending(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._pending_lock:
            pending = list(self._last_pending_approvals)
        by_cid: dict[str, dict[str, Any]] = {}
        by_root: dict[str, dict[str, Any]] = {}
        for pa in pending:
            by_cid.setdefault(pa["conv_id"], pa)
            by_root.setdefault(pa["root_id"], pa)
        for sess in payload.get("sessions") or []:
            sid = str(sess.get("session_id") or "")
            pa = by_cid.get(sid) or by_root.get(sid)
            sess["pending_approval"] = pa
            if pa:
                step_idx = int(pa.get("step_idx") or 0)
                turns = sess.get("turns") or []
                matched_any = False
                for t in turns:
                    s0 = int(t.get("start_step_index") or 0)
                    s1 = int(t.get("end_step_index") or 0)
                    matched = bool((s0 or s1) and s0 <= step_idx <= s1)
                    t["pending_approval"] = pa if matched else None
                    if matched:
                        matched_any = True
                if not matched_any and turns:
                    turns[-1]["pending_approval"] = pa
        payload["pending_approvals"] = pending
        if isinstance(payload.get("summary"), dict):
            payload["summary"]["pending_approval_count"] = len(pending)
        return payload

    def _sync_agy_for_review(self, now_epoch: int | None = None) -> dict[str, int]:
        """Sync AGY transcripts + review DB + pending approvals without probing external collectors."""
        if now_epoch is not None:
            return self._sync_agy_for_review_impl(now_epoch)

        slot: list[Any] | None = None
        is_leader = False
        with self._review_sync_flight_lock:
            if self._review_sync_slot is not None:
                slot = self._review_sync_slot
            else:
                slot = [threading.Event(), None, None]
                self._review_sync_slot = slot
                is_leader = True

        if not is_leader and slot is not None:
            slot[0].wait(timeout=30.0)
            if slot[2] is not None:
                raise slot[2]
            if slot[1] is not None:
                return slot[1]
            return self._sync_agy_for_review_impl(None)

        assert slot is not None
        try:
            res = self._sync_agy_for_review_impl(None)
            slot[1] = res
            return res
        except BaseException as exc:
            slot[2] = exc
            raise
        finally:
            slot[0].set()
            with self._review_sync_flight_lock:
                if self._review_sync_slot is slot:
                    self._review_sync_slot = None

    def _sync_agy_for_review_impl(self, now_epoch: int | None) -> dict[str, int]:
        now_sec = now_epoch if now_epoch is not None else int(time.time())
        agy = self._scan_and_aggregate_agy(
            win_key="all",
            now_sec=now_sec,
            update_approvals=True,
        )
        return self._sync_review_store_from_scan(
            all_cids=agy["all_cids"],
            meta_map=agy["meta_map"],
            ann_map=agy["ann_map"],
            active_locks=agy["active_locks"],
            transcripts=agy["transcripts"],
            conv_surface=agy["conv_surface"],
            find_root=agy["find_root"],
            latest_auth=agy["latest_auth"],
            all_threads=agy["threads"] + agy["vtx_threads"] + agy["ais_threads"],
            now_sec=now_sec,
        )

    def collect_reviews(
        self,
        *,
        range_key: str = "all",
        cwd: str = "",
        status: str = "all",
        query: str = "",
        agent: str = "",
        include_subagents: bool = False,
        include_turns: bool = False,
        order: str = "desc",
        limit: int = 200,
        force_sync: bool = True,
        min_sync_age_sec: float = 3.0,
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Return Conversation Review sessions + facets, syncing AGY transcripts if stale."""
        now_sec = now_epoch or int(time.time())
        if force_sync and (
            self._review_last_sync_at == 0.0
            or (time.time() - self._review_last_sync_at) > float(min_sync_age_sec)
        ):
            self._sync_agy_for_review(now_epoch=now_sec)
        else:
            self.poll_pending_approvals(now_epoch=now_sec)
        res = self.review_store.query_sessions(
            range_key=range_key,
            cwd=cwd,
            status=status,
            query=query,
            agent=agent,
            include_subagents=include_subagents,
            include_turns=include_turns,
            order=order,
            limit=limit,
            now_epoch=now_sec,
        )
        return self._overlay_review_pending(res)

    def get_review_session(self, session_id: str, *, force_sync: bool = False) -> dict[str, Any] | None:
        if force_sync or self._review_last_sync_at == 0.0:
            self._sync_agy_for_review()
        else:
            self.poll_pending_approvals()
        detail = self.review_store.get_session_detail(session_id)
        if detail is None:
            return None
        with self._pending_lock:
            pending = list(self._last_pending_approvals)
        pa = next((p for p in pending if p.get("conv_id") == session_id), None) or next(
            (p for p in pending if p.get("root_id") == session_id), None
        )
        detail["pending_approval"] = pa
        if pa:
            step_idx = int(pa.get("step_idx") or 0)
            turns = detail.get("turns") or []
            matched_any = False
            for t in turns:
                s0 = int(t.get("start_step_index") or 0)
                s1 = int(t.get("end_step_index") or 0)
                if s0 <= step_idx <= s1:
                    t["pending_approval"] = pa
                    matched_any = True
                else:
                    t["pending_approval"] = None
            if not matched_any and turns:
                turns[-1]["pending_approval"] = pa
        return detail

    def ingest_review_hook(self, payload: dict[str, Any], now_epoch: int | None = None) -> dict[str, Any]:
        return self.review_store.ingest_hook(payload, now_epoch=now_epoch)

    def get_review_config(self) -> dict[str, Any]:
        return self.review_store.get_config()

    def update_review_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        return self.review_store.update_config(updates)

    def summarize_review_session(self, session_id: str, *, async_only: bool = True) -> dict[str, Any]:
        cfg = self.review_store.get_config()
        if not cfg.get("llm_async_enabled"):
            return {
                "ok": False,
                "error": "mode_b_disabled",
                "message": "Mode B (异步轻量 LLM 总结) 当前未开启；请先在配置中开启。",
            }
        if async_only:
            queued = self.review_store.llm_worker.enqueue(session_id)
            return {"ok": True, "queued": queued, "session_id": session_id}
        return self.review_store.run_mode_b_for_session(session_id)

    def get_remote_control_status(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return self.remote_control_monitor.collect(force_refresh=force_refresh)

    def toggle_remote_control(
        self,
        action: str,
        *,
        session: bool = False,
        name: str = "",
    ) -> dict[str, Any]:
        return self.remote_control_monitor.toggle(action, session=session, name=name)

    def reconnect_remote_control(
        self,
        *,
        session: bool = False,
        name: str = "",
    ) -> dict[str, Any]:
        return self.remote_control_monitor.reconnect(session=session, name=name)

    def connect_remote_control(
        self,
        *,
        session: bool | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        return self.remote_control_monitor.connect(session=session, name=name)

    def update_remote_control_config(
        self,
        *,
        auto_reconnect_enabled: bool | None = None,
        feishu_notify_enabled: bool | None = None,
        reset_breaker: bool = False,
    ) -> dict[str, Any]:
        return self.remote_control_monitor.update_config(
            auto_reconnect_enabled=auto_reconnect_enabled,
            feishu_notify_enabled=feishu_notify_enabled,
            reset_breaker=reset_breaker,
        )

    def reset_remote_control_breaker(
        self,
        *,
        reconnect_now: bool = True,
        session: bool | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        if reconnect_now:
            return self.remote_control_monitor.reset_breaker_and_reconnect(
                session=session,
                name=name,
            )
        return self.remote_control_monitor.update_config(reset_breaker=True)

    def poll_remote_control_auto_reconnect(self) -> dict[str, Any] | None:
        if not self.remote_control_monitor.enable_probe:
            return None
        return self.remote_control_monitor.maybe_auto_reconnect()

    def get_feishu_bridge_status(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return self.feishu_bridge_monitor.collect(force_refresh=force_refresh)

    def toggle_feishu_bridge(self, action: str) -> dict[str, Any]:
        res = self.feishu_bridge_monitor.toggle(action)
        if res.get("ok") and action in ("stayawake_on", "stayawake_off"):
            self.away_mode_manager.note_manual_stayawake_toggle(action)
        return res

    def get_away_mode_status(self, *, force_refresh: bool = False) -> dict[str, Any]:
        with self._pending_lock:
            pend = list(self._last_pending_approvals)
        if force_refresh:
            res = self.away_mode_manager.check(
                pending_approvals=pend,
                auto_heal=False,
            )
            return dict(res.get("away_mode") or {})
        rc_info = self.remote_control_monitor.collect(force_refresh=False)
        fb_info = self.feishu_bridge_monitor.collect(force_refresh=False)
        return self.away_mode_manager.get_snapshot(
            rc_info=rc_info,
            fb_info=fb_info,
            pending_count=len(pend),
        )

    def toggle_away_mode(
        self,
        action: str,
        *,
        suppress_feishu_notify: bool = False,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        try:
            self.poll_pending_approvals()
        except Exception:
            pass
        with self._pending_lock:
            pend = list(self._last_pending_approvals)
        if act == "toggle":
            act = "exit" if self.away_mode_manager.is_enabled() else "enter"
        if act == "enter":
            return self.away_mode_manager.enter(
                pending_approvals=pend,
                suppress_feishu_notify=bool(suppress_feishu_notify),
            )
        if act == "exit":
            return self.away_mode_manager.exit(
                pending_approvals=pend,
                suppress_feishu_notify=bool(suppress_feishu_notify),
            )
        if act == "check":
            return self.away_mode_manager.check(pending_approvals=pend)
        return {
            "ok": False,
            "error": "invalid_action",
            "message": "action must be one of enter, exit, toggle, check",
        }

    def update_away_mode_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        return self.away_mode_manager.update_config(
            strong_approval_notify=updates.get("strong_approval_notify")
            if "strong_approval_notify" in updates
            else None,
            approval_repeat_sec=updates.get("approval_repeat_sec")
            if "approval_repeat_sec" in updates
            else None,
            approval_max_repeats=updates.get("approval_max_repeats")
            if "approval_max_repeats" in updates
            else None,
            auto_heal_remote=updates.get("auto_heal_remote")
            if "auto_heal_remote" in updates
            else None,
            auto_heal_feishu=updates.get("auto_heal_feishu")
            if "auto_heal_feishu" in updates
            else None,
        )

    def poll_away_mode(self) -> dict[str, Any] | None:
        with self._pending_lock:
            pend = list(self._last_pending_approvals)
        return self.away_mode_manager.monitor_tick(
            pending_approvals=pend,
        )

    @staticmethod
    def _compute_pool_5h_peak(
        sorted_steps: list[tuple[int, int, int, int, float, float]],
    ) -> dict[str, Any]:
        """Compute max sliding 5h token consumption observed locally for one pool."""
        if not sorted_steps:
            return {
                "calls": 0,
                "in_tokens": 0,
                "cache_tokens": 0,
                "out_tokens": 0,
                "gross_tokens": 0,
                "billable_tokens": 0,
                "weighted": 0.0,
                "est_cost_usd": 0.0,
                "start_epoch": 0,
                "end_epoch": 0,
            }

        win_sec = 5 * 3600
        left = 0
        cur_in = cur_cache = cur_out = cur_calls = 0
        cur_w = 0.0
        cur_cost = 0.0

        best_w = -1.0
        best_snap: tuple[int, int, int, int, float, float, int, int] = (
            0, 0, 0, 0, 0.0, 0.0, 0, 0
        )

        for r, (ep, in_tok, cache_tok, out_tok, w, cost) in enumerate(sorted_steps):
            cur_in += in_tok
            cur_cache += cache_tok
            cur_out += out_tok
            cur_w += w
            cur_cost += cost
            cur_calls += 1

            while left < r and (ep - sorted_steps[left][0]) > win_sec:
                _, l_in, l_cache, l_out, l_w, l_cost = sorted_steps[left]
                cur_in -= l_in
                cur_cache -= l_cache
                cur_out -= l_out
                cur_w -= l_w
                cur_cost -= l_cost
                cur_calls -= 1
                left += 1

            if cur_w > best_w:
                best_w = cur_w
                best_snap = (
                    cur_in,
                    cur_cache,
                    cur_out,
                    cur_calls,
                    cur_w,
                    cur_cost,
                    sorted_steps[left][0],
                    ep,
                )

        b_in, b_cache, b_out, b_calls, b_w, b_cost, b_start, b_end = best_snap
        return {
            "calls": b_calls,
            "in_tokens": b_in,
            "cache_tokens": b_cache,
            "out_tokens": b_out,
            "gross_tokens": b_in + b_cache + b_out,
            "billable_tokens": b_in + b_out,
            "weighted": round(b_w, 1),
            "est_cost_usd": round(b_cost, 4),
            "start_epoch": b_start,
            "end_epoch": b_end,
        }

    def _enrich_quota_capacity(
        self,
        quota_info: dict[str, Any],
        sub_steps: dict[str, list[tuple[int, str, int, int, int]]],
        now_sec: int,
    ) -> dict[str, Any]:
        """Calibrate Quota % -> Token Capacity using exact subscription cycle steps."""
        out_quota = dict(quota_info)
        groups = quota_info.get("groups") or []
        if not quota_info.get("available") or not groups:
            out_quota["capacity_summary"] = {}
            return out_quota

        pool_steps: dict[str, list[tuple[int, int, int, int, float, float]]] = {
            "gemini": [],
            "claude_gpt": [],
        }
        earliest_sub_epoch = 0
        for steps in sub_steps.values():
            for epoch, model, in_tok, cache_tok, out_tok in steps:
                if epoch > 0 and (earliest_sub_epoch == 0 or epoch < earliest_sub_epoch):
                    earliest_sub_epoch = epoch
                grp, _ = classify_model(model)
                w = weighted_equiv(model, in_tok, cache_tok, out_tok)
                cost = estimate_vertex_cost_usd(model, in_tok, cache_tok, out_tok)
                target_pool = "claude_gpt" if grp == "claude_gpt" else "gemini"
                pool_steps[target_pool].append((epoch, in_tok, cache_tok, out_tok, w, cost))

        for plist in pool_steps.values():
            plist.sort(key=lambda x: x[0])

        hist_peak_5h = {
            pool: self._compute_pool_5h_peak(plist)
            for pool, plist in pool_steps.items()
        }

        new_groups: list[dict[str, Any]] = []
        capacity_summary: dict[str, Any] = {}

        for grp in groups:
            grp_name = str(grp.get("name") or "")
            pool = "gemini" if "gemini" in grp_name.lower() else "claude_gpt"
            plist = pool_steps[pool]
            new_buckets: list[dict[str, Any]] = []
            weekly_est: dict[str, Any] | None = None
            win5h_est: dict[str, Any] | None = None

            for b in grp.get("buckets") or []:
                b_copy = dict(b)
                win_name = str(b.get("window") or "")
                is_5h = win_name == "5h"
                dur_sec = 5 * 3600 if is_5h else 7 * 86400
                rem_frac = max(0.0, min(1.0, float(b.get("remaining_fraction") or 0.0)))
                used_frac = max(0.0, 1.0 - rem_frac)
                reset_str = str(b.get("reset_time") or "")
                reset_epoch = parse_iso_epoch(reset_str)

                has_valid_reset = reset_epoch > now_sec
                is_stale_reset = reset_epoch > 0 and reset_epoch <= now_sec
                if has_valid_reset:
                    win_start = reset_epoch - dur_sec
                else:
                    win_start = max(0, now_sec - dur_sec)

                u_in = u_cache = u_out = u_calls = 0
                u_weighted = 0.0
                u_cost = 0.0
                first_win_step = 0
                for ep, in_tok, cache_tok, out_tok, w, cost in plist:
                    if ep < win_start or ep > now_sec:
                        continue
                    u_in += in_tok
                    u_cache += cache_tok
                    u_out += out_tok
                    u_weighted += w
                    u_cost += cost
                    u_calls += 1
                    if first_win_step == 0 or ep < first_win_step:
                        first_win_step = ep

                u_gross = u_in + u_cache + u_out
                u_billable = u_in + u_out
                u_prompt = u_in + u_cache
                u_hit = (u_cache / u_prompt) if u_prompt > 0 else 0.0
                covers_full = (earliest_sub_epoch > 0) and (earliest_sub_epoch <= win_start)

                if used_frac < 0.01:
                    status = "idle"
                elif is_stale_reset:
                    status = "quota_stale"
                elif u_calls < 3 or u_weighted <= 0:
                    status = "insufficient_samples"
                elif not has_valid_reset:
                    status = "estimated_sliding"
                elif not covers_full:
                    status = "partial_window"
                else:
                    status = "calibrated"

                can_extrapolate = (
                    status in ("calibrated", "partial_window", "estimated_sliding")
                    and used_frac >= 0.01
                    and u_weighted > 0
                )

                est: dict[str, Any] = {
                    "pool": pool,
                    "window": win_name,
                    "status": status,
                    "used_fraction": round(used_frac, 4),
                    "remaining_fraction": round(rem_frac, 4),
                    "window_start_epoch": win_start,
                    "reset_epoch": reset_epoch,
                    "covers_full_window": covers_full,
                    "earliest_local_epoch": earliest_sub_epoch,
                    "used": {
                        "calls": u_calls,
                        "in_tokens": u_in,
                        "cache_tokens": u_cache,
                        "out_tokens": u_out,
                        "gross_tokens": u_gross,
                        "billable_tokens": u_billable,
                        "weighted": round(u_weighted, 1),
                        "est_cost_usd": round(u_cost, 4),
                        "cache_hit_rate": round(u_hit, 4),
                        "first_step_epoch": first_win_step,
                    },
                }
                if is_5h:
                    est["hist_peak_5h"] = hist_peak_5h[pool]

                if can_extrapolate:
                    est["total"] = {
                        "weighted": round(u_weighted / used_frac, 1),
                        "gross_tokens": int(round(u_gross / used_frac)),
                        "billable_tokens": int(round(u_billable / used_frac)),
                        "in_tokens": int(round(u_in / used_frac)),
                        "cache_tokens": int(round(u_cache / used_frac)),
                        "out_tokens": int(round(u_out / used_frac)),
                        "est_cost_usd": round(u_cost / used_frac, 2),
                    }
                    est["remaining"] = {
                        "weighted": round((u_weighted / used_frac) * rem_frac, 1),
                        "gross_tokens": int(round((u_gross / used_frac) * rem_frac)),
                        "billable_tokens": int(round((u_billable / used_frac) * rem_frac)),
                        "in_tokens": int(round((u_in / used_frac) * rem_frac)),
                        "cache_tokens": int(round((u_cache / used_frac) * rem_frac)),
                        "out_tokens": int(round((u_out / used_frac) * rem_frac)),
                        "est_cost_usd": round((u_cost / used_frac) * rem_frac, 2),
                    }
                    est["per_1pct"] = {
                        "weighted": round((u_weighted / used_frac) * 0.01, 1),
                        "gross_tokens": int(round((u_gross / used_frac) * 0.01)),
                        "billable_tokens": int(round((u_billable / used_frac) * 0.01)),
                        "est_cost_usd": round((u_cost / used_frac) * 0.01, 2),
                    }
                else:
                    est["total"] = None
                    est["remaining"] = None
                    est["per_1pct"] = None

                b_copy["estimate"] = est
                new_buckets.append(b_copy)
                if is_5h:
                    win5h_est = est
                else:
                    weekly_est = est

            g_copy = dict(grp)
            g_copy["pool"] = pool
            g_copy["buckets"] = new_buckets
            new_groups.append(g_copy)

            if pool not in capacity_summary:
                capacity_summary[pool] = {
                    "pool": pool,
                    "group_name": grp_name,
                    "weekly": weekly_est,
                    "window_5h": win5h_est,
                    "hist_peak_5h": hist_peak_5h[pool],
                    "earliest_local_epoch": earliest_sub_epoch,
                }

        out_quota["groups"] = new_groups
        out_quota["capacity_summary"] = capacity_summary
        return out_quota

    def _inspect_aistudio_config(
        self,
        *,
        detected_in_logs: bool,
        active_count: int,
        all_calls: int,
    ) -> dict[str, Any]:
        """Inspect non-secret AI Studio readiness markers in AGY CLI settings.json."""
        settings_path = os.path.join(self.cli_dir, "settings.json")
        model_provider = ""
        active_model = ""
        custom_models: list[dict[str, str]] = []
        settings_exists = False
        try:
            st = os.stat(settings_path)
            settings_exists = os.path.isfile(settings_path)
        except OSError:
            st = None
        if st is not None and settings_exists:
            with self._lock:
                cached = self._aistudio_cfg_cache
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                cobj = cached[2]
                model_provider = cobj["model_provider"]
                active_model = cobj["active_model"]
                custom_models = list(cobj["custom_models"])
            else:
                try:
                    with open(settings_path, "r", encoding="utf-8", errors="replace") as f:
                        cfg = json.load(f)
                    if isinstance(cfg, dict):
                        model_provider = redact_secret_text(str(cfg.get("modelProvider") or "").strip())
                        raw_model = redact_secret_text(str(cfg.get("model") or "").strip())
                        active_model = (
                            normalize_aistudio_model_name(raw_model)
                            if is_aistudio_custom_model(raw_model)
                            else raw_model
                        )
                        raw_custom = cfg.get("customModels") or cfg.get("custom_models") or []
                        if isinstance(raw_custom, list):
                            for item in raw_custom[:24]:
                                if not isinstance(item, dict):
                                    continue
                                cid_raw = str(item.get("id") or item.get("model") or "").strip()
                                cname_raw = str(item.get("displayName") or item.get("name") or "").strip()
                                url_raw = str(item.get("url") or item.get("baseUrl") or "").lower()
                                if (
                                    is_aistudio_custom_model(cid_raw)
                                    or "generativelanguage.googleapis.com" in url_raw
                                    or str(item.get("provider") or "").strip().lower() == "gemini"
                                ):
                                    custom_models.append(
                                        {
                                            "model": normalize_aistudio_model_name(redact_secret_text(cid_raw or cname_raw)),
                                            "name": redact_secret_text(cname_raw or cid_raw),
                                        }
                                    )
                except Exception:
                    pass
                with self._lock:
                    self._aistudio_cfg_cache = (
                        st.st_mtime_ns,
                        st.st_size,
                        {
                            "model_provider": model_provider,
                            "active_model": active_model,
                            "custom_models": list(custom_models),
                        },
                    )

        gemini_provider_enabled = model_provider.lower() == "gemini"
        if active_count > 0:
            status = "active"
        elif all_calls > 0 or detected_in_logs or gemini_provider_enabled or bool(custom_models):
            status = "ready"
        else:
            status = "standby"

        return {
            "status": status,
            "settings_exists": settings_exists,
            "model_provider": model_provider,
            "active_model": active_model,
            "gemini_provider_enabled": gemini_provider_enabled,
            "detected_in_logs": detected_in_logs,
            "custom_models": custom_models[:10],
            "auth_methods": ["gemini_api_key"],
            "env_var_names": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        }

    def _build_projects_rollup(
        self,
        sub_threads: list[dict[str, Any]],
        vtx_threads: list[dict[str, Any]],
        total_combined_weighted: float,
        total_win_ccu: float,
        ais_threads: list[dict[str, Any]] | None = None,
        cdx_threads: list[dict[str, Any]] | None = None,
        dsh_threads: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate Subscription, Vertex AI, AI Studio, Codex, DeepSeek & Colab GPU/CCU telemetry per workspace directory."""
        buckets: dict[str, dict[str, Any]] = {}

        tagged_threads: list[tuple[str, dict[str, Any]]] = (
            [(str(t.get("provider") or "subscription"), t) for t in sub_threads]
            + [("vertex", t) for t in vtx_threads]
            + [("aistudio", t) for t in (ais_threads or [])]
            + [("codex", t) for t in (cdx_threads or [])]
            + [("deepseek", t) for t in (dsh_threads or [])]
        )

        for prov, t in tagged_threads:
            ws_path = (t.get("workspace_path") or "").rstrip("/")
            ws_key = ws_path or "__unassigned__"
            ws_short = (
                (t.get("workspace_short") or os.path.basename(ws_path))
                if ws_path
                else "未绑定工作区"
            )
            proj = buckets.get(ws_key)
            if proj is None:
                proj = {
                    "workspace_key": ws_key,
                    "workspace_path": ws_path,
                    "workspace_short": ws_short,
                    "providers_set": set(),
                    "quota_projects_set": set(),
                    "sub_threads": 0,
                    "sub_active": 0,
                    "sub_weighted": 0.0,
                    "sub_in_tokens": 0,
                    "sub_cache_tokens": 0,
                    "sub_out_tokens": 0,
                    "sub_billable_tokens": 0,
                    "sub_gross_tokens": 0,
                    "sub_calls": 0,
                    "sub_cost_usd": 0.0,
                    "sub_all_cost_usd": 0.0,
                    "sub_all_weighted": 0.0,
                    "vtx_threads": 0,
                    "vtx_active": 0,
                    "vtx_weighted": 0.0,
                    "vtx_in_tokens": 0,
                    "vtx_cache_tokens": 0,
                    "vtx_out_tokens": 0,
                    "vtx_billable_tokens": 0,
                    "vtx_gross_tokens": 0,
                    "vtx_calls": 0,
                    "vtx_cost_usd": 0.0,
                    "vtx_all_cost_usd": 0.0,
                    "vtx_all_weighted": 0.0,
                    "ais_threads": 0,
                    "ais_active": 0,
                    "ais_weighted": 0.0,
                    "ais_in_tokens": 0,
                    "ais_cache_tokens": 0,
                    "ais_out_tokens": 0,
                    "ais_billable_tokens": 0,
                    "ais_gross_tokens": 0,
                    "ais_calls": 0,
                    "ais_cost_usd": 0.0,
                    "ais_all_cost_usd": 0.0,
                    "ais_all_weighted": 0.0,
                    "cdx_threads": 0,
                    "cdx_active": 0,
                    "cdx_weighted": 0.0,
                    "cdx_in_tokens": 0,
                    "cdx_cache_tokens": 0,
                    "cdx_out_tokens": 0,
                    "cdx_billable_tokens": 0,
                    "cdx_gross_tokens": 0,
                    "cdx_calls": 0,
                    "cdx_cost_usd": 0.0,
                    "cdx_all_cost_usd": 0.0,
                    "cdx_all_weighted": 0.0,
                    "dsh_threads": 0,
                    "dsh_active": 0,
                    "dsh_weighted": 0.0,
                    "dsh_in_tokens": 0,
                    "dsh_cache_tokens": 0,
                    "dsh_out_tokens": 0,
                    "dsh_billable_tokens": 0,
                    "dsh_gross_tokens": 0,
                    "dsh_calls": 0,
                    "dsh_cost_usd": 0.0,
                    "dsh_all_cost_usd": 0.0,
                    "dsh_cost_cny": 0.0,
                    "dsh_all_cost_cny": 0.0,
                    "dsh_all_weighted": 0.0,
                    "colab_win_ccu": 0.0,
                    "colab_all_ccu": 0.0,
                    "colab_burn_rate_hourly": 0.0,
                    "colab_active_gpus": 0,
                    "colab_win_hours": 0.0,
                    "last_active_epoch": 0,
                    "members": [],
                }
                buckets[ws_key] = proj

            proj["providers_set"].add(prov)
            w = t.get("win") or {}
            a = t.get("all") or {}
            cc = t.get("colab_ccu") or {}

            if prov == "vertex":
                proj["vtx_threads"] += 1
                if t.get("is_active"):
                    proj["vtx_active"] += 1
                proj["vtx_weighted"] += float(w.get("weighted") or 0.0)
                proj["vtx_in_tokens"] += int(w.get("in_tokens") or 0)
                proj["vtx_cache_tokens"] += int(w.get("cache_tokens") or 0)
                proj["vtx_out_tokens"] += int(w.get("out_tokens") or 0)
                proj["vtx_billable_tokens"] += int(w.get("billable_tokens") or 0)
                proj["vtx_gross_tokens"] += int(w.get("gross_tokens") or 0)
                proj["vtx_calls"] += int(w.get("calls") or 0)
                proj["vtx_cost_usd"] += float(w.get("est_cost_usd") or 0.0)
                proj["vtx_all_cost_usd"] += float(a.get("est_cost_usd") or 0.0)
                proj["vtx_all_weighted"] += float(a.get("weighted") or 0.0)
                if t.get("quota_project"):
                    proj["quota_projects_set"].add(str(t["quota_project"]))
            elif prov == "aistudio":
                proj["ais_threads"] += 1
                if t.get("is_active"):
                    proj["ais_active"] += 1
                proj["ais_weighted"] += float(w.get("weighted") or 0.0)
                proj["ais_in_tokens"] += int(w.get("in_tokens") or 0)
                proj["ais_cache_tokens"] += int(w.get("cache_tokens") or 0)
                proj["ais_out_tokens"] += int(w.get("out_tokens") or 0)
                proj["ais_billable_tokens"] += int(w.get("billable_tokens") or 0)
                proj["ais_gross_tokens"] += int(w.get("gross_tokens") or 0)
                proj["ais_calls"] += int(w.get("calls") or 0)
                proj["ais_cost_usd"] += float(w.get("est_cost_usd") or 0.0)
                proj["ais_all_cost_usd"] += float(a.get("est_cost_usd") or 0.0)
                proj["ais_all_weighted"] += float(a.get("weighted") or 0.0)
            elif prov == "codex":
                proj["cdx_threads"] += 1
                if t.get("is_active"):
                    proj["cdx_active"] += 1
                proj["cdx_weighted"] += float(w.get("weighted") or 0.0)
                proj["cdx_in_tokens"] += int(w.get("in_tokens") or 0)
                proj["cdx_cache_tokens"] += int(w.get("cache_tokens") or 0)
                proj["cdx_out_tokens"] += int(w.get("out_tokens") or 0)
                proj["cdx_billable_tokens"] += int(w.get("billable_tokens") or 0)
                proj["cdx_gross_tokens"] += int(w.get("gross_tokens") or 0)
                proj["cdx_calls"] += int(w.get("calls") or 0)
                proj["cdx_cost_usd"] += float(w.get("est_cost_usd") or 0.0)
                proj["cdx_all_cost_usd"] += float(a.get("est_cost_usd") or 0.0)
                proj["cdx_all_weighted"] += float(a.get("weighted") or 0.0)
            elif prov == "deepseek":
                proj["dsh_threads"] += 1
                if t.get("is_active"):
                    proj["dsh_active"] += 1
                proj["dsh_weighted"] += float(w.get("weighted") or 0.0)
                proj["dsh_in_tokens"] += int(w.get("in_tokens") or 0)
                proj["dsh_cache_tokens"] += int(w.get("cache_tokens") or 0)
                proj["dsh_out_tokens"] += int(w.get("out_tokens") or 0)
                proj["dsh_billable_tokens"] += int(w.get("billable_tokens") or 0)
                proj["dsh_gross_tokens"] += int(w.get("gross_tokens") or 0)
                proj["dsh_calls"] += int(w.get("calls") or 0)
                proj["dsh_cost_usd"] += float(w.get("est_cost_usd") or 0.0)
                proj["dsh_all_cost_usd"] += float(a.get("est_cost_usd") or 0.0)
                proj["dsh_cost_cny"] += float(w.get("est_cost_cny") or 0.0)
                proj["dsh_all_cost_cny"] += float(a.get("est_cost_cny") or 0.0)
                proj["dsh_all_weighted"] += float(a.get("weighted") or 0.0)
            else:
                proj["sub_threads"] += 1
                if t.get("is_active"):
                    proj["sub_active"] += 1
                proj["sub_weighted"] += float(w.get("weighted") or 0.0)
                proj["sub_in_tokens"] += int(w.get("in_tokens") or 0)
                proj["sub_cache_tokens"] += int(w.get("cache_tokens") or 0)
                proj["sub_out_tokens"] += int(w.get("out_tokens") or 0)
                proj["sub_billable_tokens"] += int(w.get("billable_tokens") or 0)
                proj["sub_gross_tokens"] += int(w.get("gross_tokens") or 0)
                proj["sub_calls"] += int(w.get("calls") or 0)
                proj["sub_cost_usd"] += float(w.get("est_cost_usd") or 0.0)
                proj["sub_all_cost_usd"] += float(a.get("est_cost_usd") or 0.0)
                proj["sub_all_weighted"] += float(a.get("weighted") or 0.0)

            proj["colab_win_ccu"] += float(cc.get("win_ccu") or 0.0)
            proj["colab_all_ccu"] += float(cc.get("all_ccu") or 0.0)
            proj["colab_burn_rate_hourly"] += float(cc.get("burn_rate_hourly") or 0.0)
            proj["colab_active_gpus"] += int(t.get("active_gpu_count") or 0)
            proj["colab_win_hours"] += float(cc.get("win_hours") or 0.0)
            proj["last_active_epoch"] = max(
                proj["last_active_epoch"],
                int(t.get("last_active_epoch") or 0),
            )
            proj["members"].append(
                {
                    "id": t["id"],
                    "short_id": t.get("short_id") or t["id"][:8],
                    "title": t.get("title") or t["id"][:8],
                    "provider": prov,
                    "is_active": bool(t.get("is_active")),
                    "win_weighted": round(float(w.get("weighted") or 0.0), 1),
                    "all_weighted": round(float(a.get("weighted") or 0.0), 1),
                    "calls": int(w.get("calls") or 0),
                    "all_calls": int(a.get("calls") or 0),
                    "est_cost_usd": round(float(w.get("est_cost_usd") or 0.0), 4),
                    "all_est_cost_usd": round(float(a.get("est_cost_usd") or 0.0), 4),
                    "est_cost_cny": round(float(w.get("est_cost_cny") or 0.0), 4),
                    "all_est_cost_cny": round(float(a.get("est_cost_cny") or 0.0), 4),
                    "win_ccu": round(float(cc.get("win_ccu") or 0.0), 2),
                    "all_ccu": round(float(cc.get("all_ccu") or 0.0), 2),
                    "burn_rate_hourly": round(float(cc.get("burn_rate_hourly") or 0.0), 2),
                    "active_gpus": int(t.get("active_gpu_count") or 0),
                    "active_gpu_summary": t.get("active_gpu_summary") or "",
                    "last_active_epoch": int(t.get("last_active_epoch") or 0),
                }
            )

        out: list[dict[str, Any]] = []
        for p in buckets.values():
            combined_w = (
                p["sub_weighted"]
                + p["vtx_weighted"]
                + p["ais_weighted"]
                + p["cdx_weighted"]
                + p["dsh_weighted"]
            )
            combined_all_w = (
                p["sub_all_weighted"]
                + p["vtx_all_weighted"]
                + p["ais_all_weighted"]
                + p["cdx_all_weighted"]
                + p["dsh_all_weighted"]
            )
            p["members"].sort(
                key=lambda m: (
                    1 if (m["is_active"] or m["active_gpus"] > 0) else 0,
                    m["win_weighted"] + m["win_ccu"] * 1_000_000,
                    m["all_weighted"] + m["all_ccu"] * 1_000_000,
                    m["last_active_epoch"],
                ),
                reverse=True,
            )
            out.append(
                {
                    "workspace_key": p["workspace_key"],
                    "workspace_path": p["workspace_path"],
                    "workspace_short": p["workspace_short"],
                    "providers": sorted(p["providers_set"]),
                    "quota_projects": sorted(p["quota_projects_set"]),
                    "is_active": bool(
                        p["sub_active"] > 0
                        or p["vtx_active"] > 0
                        or p["ais_active"] > 0
                        or p["cdx_active"] > 0
                        or p["dsh_active"] > 0
                        or p["colab_active_gpus"] > 0
                    ),
                    "sub_threads": p["sub_threads"],
                    "sub_active": p["sub_active"],
                    "sub_weighted": round(p["sub_weighted"], 1),
                    "sub_in_tokens": p["sub_in_tokens"],
                    "sub_cache_tokens": p["sub_cache_tokens"],
                    "sub_out_tokens": p["sub_out_tokens"],
                    "sub_billable_tokens": p["sub_billable_tokens"],
                    "sub_gross_tokens": p["sub_gross_tokens"],
                    "sub_calls": p["sub_calls"],
                    "sub_cost_usd": round(p["sub_cost_usd"], 4),
                    "sub_all_cost_usd": round(p["sub_all_cost_usd"], 4),
                    "sub_all_weighted": round(p["sub_all_weighted"], 1),
                    "vtx_threads": p["vtx_threads"],
                    "vtx_active": p["vtx_active"],
                    "vtx_weighted": round(p["vtx_weighted"], 1),
                    "vtx_in_tokens": p["vtx_in_tokens"],
                    "vtx_cache_tokens": p["vtx_cache_tokens"],
                    "vtx_out_tokens": p["vtx_out_tokens"],
                    "vtx_billable_tokens": p["vtx_billable_tokens"],
                    "vtx_gross_tokens": p["vtx_gross_tokens"],
                    "vtx_calls": p["vtx_calls"],
                    "vtx_cost_usd": round(p["vtx_cost_usd"], 4),
                    "vtx_all_cost_usd": round(p["vtx_all_cost_usd"], 4),
                    "vtx_all_weighted": round(p["vtx_all_weighted"], 1),
                    "ais_threads": p["ais_threads"],
                    "ais_active": p["ais_active"],
                    "ais_weighted": round(p["ais_weighted"], 1),
                    "ais_in_tokens": p["ais_in_tokens"],
                    "ais_cache_tokens": p["ais_cache_tokens"],
                    "ais_out_tokens": p["ais_out_tokens"],
                    "ais_billable_tokens": p["ais_billable_tokens"],
                    "ais_gross_tokens": p["ais_gross_tokens"],
                    "ais_calls": p["ais_calls"],
                    "ais_cost_usd": round(p["ais_cost_usd"], 4),
                    "ais_all_cost_usd": round(p["ais_all_cost_usd"], 4),
                    "ais_all_weighted": round(p["ais_all_weighted"], 1),
                    "cdx_threads": p["cdx_threads"],
                    "cdx_active": p["cdx_active"],
                    "cdx_weighted": round(p["cdx_weighted"], 1),
                    "cdx_in_tokens": p["cdx_in_tokens"],
                    "cdx_cache_tokens": p["cdx_cache_tokens"],
                    "cdx_out_tokens": p["cdx_out_tokens"],
                    "cdx_billable_tokens": p["cdx_billable_tokens"],
                    "cdx_gross_tokens": p["cdx_gross_tokens"],
                    "cdx_calls": p["cdx_calls"],
                    "cdx_cost_usd": round(p["cdx_cost_usd"], 4),
                    "cdx_all_cost_usd": round(p["cdx_all_cost_usd"], 4),
                    "cdx_all_weighted": round(p["cdx_all_weighted"], 1),
                    "dsh_threads": p["dsh_threads"],
                    "dsh_active": p["dsh_active"],
                    "dsh_weighted": round(p["dsh_weighted"], 1),
                    "dsh_in_tokens": p["dsh_in_tokens"],
                    "dsh_cache_tokens": p["dsh_cache_tokens"],
                    "dsh_out_tokens": p["dsh_out_tokens"],
                    "dsh_billable_tokens": p["dsh_billable_tokens"],
                    "dsh_gross_tokens": p["dsh_gross_tokens"],
                    "dsh_calls": p["dsh_calls"],
                    "dsh_cost_usd": round(p["dsh_cost_usd"], 4),
                    "dsh_all_cost_usd": round(p["dsh_all_cost_usd"], 4),
                    "dsh_cost_cny": round(p["dsh_cost_cny"], 4),
                    "dsh_all_cost_cny": round(p["dsh_all_cost_cny"], 4),
                    "dsh_all_weighted": round(p["dsh_all_weighted"], 1),
                    "combined_weighted": round(combined_w, 1),
                    "combined_all_weighted": round(combined_all_w, 1),
                    "combined_calls": (
                        p["sub_calls"]
                        + p["vtx_calls"]
                        + p["ais_calls"]
                        + p["cdx_calls"]
                        + p["dsh_calls"]
                    ),
                    "token_share": round(combined_w / total_combined_weighted, 4)
                    if total_combined_weighted > 0
                    else 0.0,
                    "colab_win_ccu": round(p["colab_win_ccu"], 2),
                    "colab_all_ccu": round(p["colab_all_ccu"], 2),
                    "colab_burn_rate_hourly": round(p["colab_burn_rate_hourly"], 2),
                    "colab_active_gpus": p["colab_active_gpus"],
                    "colab_win_hours": round(p["colab_win_hours"], 2),
                    "ccu_share": round(p["colab_win_ccu"] / total_win_ccu, 4)
                    if total_win_ccu > 0
                    else 0.0,
                    "last_active_epoch": p["last_active_epoch"],
                    "members": p["members"],
                }
            )

        out.sort(
            key=lambda p: (
                1 if p["colab_active_gpus"] > 0 else 0,
                1 if p["is_active"] else 0,
                round(p["combined_weighted"] + p["colab_win_ccu"] * 500_000, 1),
                p["colab_win_ccu"],
                p["vtx_cost_usd"] + p["ais_cost_usd"] + p["cdx_cost_usd"] + p["dsh_cost_usd"],
                p["combined_all_weighted"] + p["colab_all_ccu"] * 100_000,
                p["last_active_epoch"],
            ),
            reverse=True,
        )
        return out

    def _aggregate_provider(
        self,
        *,
        steps_by_cid: dict[str, list[tuple[int, str, int, int, int]]],
        provider: str,
        vtx_projects: dict[str, set[str]],
        all_cids: set[str],
        meta_map: dict[str, dict[str, Any]],
        ann_map: dict[str, dict[str, Any]],
        active_locks: set[str],
        conv_surface: dict[str, str],
        transcripts: dict[str, TranscriptCacheEntry],
        find_root: Any,
        latest_auth: dict[str, tuple[str, str, int]],
        win_key: str,
        now_sec: int,
        cutoff: int,
        timeline_start: int,
        bucket_sec: int,
        num_buckets: int,
    ) -> dict[str, Any]:
        """Aggregate threads, timeline, models, and totals for one provider ('subscription' | 'vertex' | 'aistudio')."""
        norm_provider = provider if provider in ("subscription", "vertex", "aistudio") else "subscription"
        is_aistudio = (norm_provider == "aistudio")
        cost_fn = estimate_aistudio_cost_usd if is_aistudio else estimate_api_cost_usd
        conv_nodes: dict[str, dict[str, Any]] = {}
        root_children: dict[str, list[str]] = defaultdict(list)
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
                "calls": 0,
                "group": "gemini",
            }
        )

        for cid in all_cids:
            m = meta_map.get(cid, {})
            ann = ann_map.get(cid, {})
            tr = transcripts.get(cid)
            steps = steps_by_cid.get(cid, [])
            rid = find_root(cid)
            if cid != rid:
                root_children[rid].append(cid)

            win_in = win_cache = win_out = win_calls = 0
            win_weighted = 0.0
            win_gemini_weighted = 0.0
            win_claude_weighted = 0.0
            win_cost = 0.0
            win_gemini_cost = 0.0
            win_claude_cost = 0.0

            all_in = all_cache = all_out = all_calls = 0
            all_weighted = 0.0
            all_cost = 0.0
            all_gemini_cost = 0.0
            all_claude_cost = 0.0
            rate_15m_weighted = 0.0
            cut_15m = now_sec - 900

            per_model: dict[str, dict[str, Any]] = defaultdict(
                lambda: {"in_tokens": 0, "cache_tokens": 0, "out_tokens": 0, "weighted": 0.0, "est_cost_usd": 0.0, "calls": 0}
            )

            peak_ctx = 0
            for epoch, model, in_tok, cache_tok, out_tok in steps:
                w = weighted_equiv(model, in_tok, cache_tok, out_tok)
                cost = cost_fn(model, in_tok, cache_tok, out_tok)
                grp, _ = classify_model(model)
                all_in += in_tok
                all_cache += cache_tok
                all_out += out_tok
                all_calls += 1
                all_weighted += w
                all_cost += cost
                if grp == "claude_gpt":
                    all_claude_cost += cost
                else:
                    all_gemini_cost += cost
                ctx = in_tok + cache_tok
                if ctx > peak_ctx:
                    peak_ctx = ctx
                if epoch >= cut_15m:
                    rate_15m_weighted += w

                if epoch >= cutoff:
                    win_in += in_tok
                    win_cache += cache_tok
                    win_out += out_tok
                    win_calls += 1
                    win_weighted += w
                    win_cost += cost
                    if grp == "claude_gpt":
                        win_claude_weighted += w
                        win_claude_cost += cost
                    else:
                        win_gemini_weighted += w
                        win_gemini_cost += cost

                    pm = per_model[model]
                    pm["in_tokens"] += in_tok
                    pm["cache_tokens"] += cache_tok
                    pm["out_tokens"] += out_tok
                    pm["weighted"] += w
                    pm["est_cost_usd"] += cost
                    pm["calls"] += 1

                    gm = global_models[model]
                    gm["in_tokens"] += in_tok
                    gm["cache_tokens"] += cache_tok
                    gm["out_tokens"] += out_tok
                    gm["weighted"] += w
                    gm["est_cost_usd"] += cost
                    gm["calls"] += 1
                    gm["group"] = grp

                if epoch >= timeline_start:
                    b_idx = min(num_buckets - 1, max(0, (epoch - timeline_start) // bucket_sec))
                    bt = bucket_totals[b_idx]
                    bt["in_tokens"] += in_tok
                    bt["cache_tokens"] += cache_tok
                    bt["out_tokens"] += out_tok
                    bt["weighted"] += w
                    bt["calls"] += 1
                    bucket_by_root[b_idx][rid] += w

            last_ctx = (steps[-1][2] + steps[-1][3]) if steps else 0
            recent_src = tr.steps[-30:] if (tr and steps) else steps[-30:]
            ctx_sparkline = [s[2] + s[3] for s in recent_src] if steps else []

            first_step_ep = min((s[0] for s in steps), default=0) if steps else 0
            last_step_ep = max((s[0] for s in steps), default=0) if steps else 0
            ws_short, ws_full = format_workspace(m.get("workspace_uris", ""))

            custom_title = redact_secret_text(ann.get("title") or "")
            auto_title = redact_secret_text((m.get("title") or "").strip())
            agent_name_clean = redact_secret_text((m.get("agent_name") or "").strip())
            preview = (m.get("preview") or (tr.first_prompt if tr else "") or "").strip()
            display_title = (
                custom_title
                or auto_title
                or agent_name_clean
                or clean_user_preview(preview)
                or f"Thread {cid[:8]}"
            )

            auth_info = latest_auth.get(cid) or latest_auth.get(rid)
            auth_provider_now = (
                provider_from_auth_method(auth_info[0]) if auth_info else "subscription"
            )
            matches_provider_now = (auth_provider_now == norm_provider)
            if not auth_info and tr and tr.last_model and is_aistudio_custom_model(tr.last_model):
                matches_provider_now = (norm_provider == "aistudio")
            is_running_raw = (m.get("status") == "CASCADE_RUN_STATUS_RUNNING")
            is_locked_for_provider = (cid in active_locks) and matches_provider_now
            is_running_for_provider = is_running_raw and matches_provider_now
            if norm_provider == "subscription":
                last_epoch = max(last_step_ep, parse_iso_epoch(str(m.get("last_modified_time") or "")))
            else:
                last_epoch = last_step_ep or (
                    int(auth_info[2]) if (is_locked_for_provider and auth_info) else 0
                )

            conv_nodes[cid] = {
                "id": cid,
                "root_id": rid,
                "parent_id": (m.get("parent_conversation_id") or "").strip(),
                "nesting_depth": int(m.get("nesting_depth") or 0),
                "agent_name": agent_name_clean,
                "title": display_title,
                "custom_title": custom_title,
                "auto_title": auto_title,
                "preview": clean_user_preview(preview),
                "workspace_short": ws_short,
                "workspace_path": ws_full,
                "surface": conv_surface.get(cid, "cli"),
                "archived": bool(ann.get("archived", False)),
                "pinned": bool(ann.get("pinned", False)),
                "is_locked": is_locked_for_provider,
                "is_running": is_running_for_provider,
                "first_step_epoch": first_step_ep,
                "last_active_epoch": last_epoch,
                "last_context_tokens": last_ctx,
                "peak_context_tokens": peak_ctx,
                "context_sparkline": ctx_sparkline,
                "rate_15m_weighted": rate_15m_weighted,
                "win": {
                    "in_tokens": win_in,
                    "cache_tokens": win_cache,
                    "out_tokens": win_out,
                    "gross_tokens": win_in + win_cache + win_out,
                    "billable_tokens": win_in + win_out,
                    "weighted": round(win_weighted, 1),
                    "gemini_weighted": round(win_gemini_weighted, 1),
                    "claude_weighted": round(win_claude_weighted, 1),
                    "est_cost_usd": round(win_cost, 4),
                    "gemini_cost_usd": round(win_gemini_cost, 4),
                    "claude_cost_usd": round(win_claude_cost, 4),
                    "calls": win_calls,
                },
                "all": {
                    "in_tokens": all_in,
                    "cache_tokens": all_cache,
                    "out_tokens": all_out,
                    "gross_tokens": all_in + all_cache + all_out,
                    "billable_tokens": all_in + all_out,
                    "weighted": round(all_weighted, 1),
                    "est_cost_usd": round(all_cost, 4),
                    "gemini_cost_usd": round(all_gemini_cost, 4),
                    "claude_cost_usd": round(all_claude_cost, 4),
                    "calls": all_calls,
                },
                "models": dict(per_model),
            }

        root_ids = {n["root_id"] for n in conv_nodes.values()}
        threads: list[dict[str, Any]] = []

        total_win_in = total_win_cache = total_win_out = total_win_calls = 0
        total_win_weighted = 0.0
        total_gemini_weighted = 0.0
        total_claude_weighted = 0.0
        total_win_cost = 0.0
        total_win_gem_cost = 0.0
        total_win_cld_cost = 0.0
        total_all_cost = 0.0
        total_all_gem_cost = 0.0
        total_all_cld_cost = 0.0
        total_all_calls = 0

        for rid in root_ids:
            self_node = conv_nodes.get(rid)
            child_ids = root_children.get(rid, [])
            if self_node is None and not child_ids:
                continue

            family_ids = ([rid] if self_node else []) + child_ids
            fam_nodes = [conv_nodes[x] for x in family_ids if x in conv_nodes]

            if sum(n["all"]["calls"] for n in fam_nodes) == 0 and not any(n["is_locked"] for n in fam_nodes):
                continue

            fam_win_in = sum(n["win"]["in_tokens"] for n in fam_nodes)
            fam_win_cache = sum(n["win"]["cache_tokens"] for n in fam_nodes)
            fam_win_out = sum(n["win"]["out_tokens"] for n in fam_nodes)
            fam_win_calls = sum(n["win"]["calls"] for n in fam_nodes)
            fam_win_weighted = sum(n["win"]["weighted"] for n in fam_nodes)
            fam_gem_weighted = sum(n["win"]["gemini_weighted"] for n in fam_nodes)
            fam_cld_weighted = sum(n["win"]["claude_weighted"] for n in fam_nodes)
            fam_win_cost = sum(n["win"]["est_cost_usd"] for n in fam_nodes)
            fam_win_gem_cost = sum(n["win"]["gemini_cost_usd"] for n in fam_nodes)
            fam_win_cld_cost = sum(n["win"]["claude_cost_usd"] for n in fam_nodes)

            fam_all_in = sum(n["all"]["in_tokens"] for n in fam_nodes)
            fam_all_cache = sum(n["all"]["cache_tokens"] for n in fam_nodes)
            fam_all_out = sum(n["all"]["out_tokens"] for n in fam_nodes)
            fam_all_calls = sum(n["all"]["calls"] for n in fam_nodes)
            fam_all_weighted = sum(n["all"]["weighted"] for n in fam_nodes)
            fam_all_cost = sum(n["all"]["est_cost_usd"] for n in fam_nodes)
            fam_all_gem_cost = sum(n["all"]["gemini_cost_usd"] for n in fam_nodes)
            fam_all_cld_cost = sum(n["all"]["claude_cost_usd"] for n in fam_nodes)

            sub_win_weighted = sum(conv_nodes[c]["win"]["weighted"] for c in child_ids if c in conv_nodes)
            sub_all_weighted = sum(conv_nodes[c]["all"]["weighted"] for c in child_ids if c in conv_nodes)

            fam_models: dict[str, dict[str, Any]] = defaultdict(
                lambda: {"in_tokens": 0, "cache_tokens": 0, "out_tokens": 0, "weighted": 0.0, "est_cost_usd": 0.0, "calls": 0, "group": "gemini"}
            )
            for n in fam_nodes:
                for mod, mv in n["models"].items():
                    fm = fam_models[mod]
                    fm["in_tokens"] += mv["in_tokens"]
                    fm["cache_tokens"] += mv["cache_tokens"]
                    fm["out_tokens"] += mv["out_tokens"]
                    fm["weighted"] += mv["weighted"]
                    fm["est_cost_usd"] += mv["est_cost_usd"]
                    fm["calls"] += mv["calls"]
                    fm["group"] = classify_model(mod)[0]

            models_list = sorted(
                [
                    {
                        "model": mod,
                        "group": mv["group"],
                        "in_tokens": mv["in_tokens"],
                        "cache_tokens": mv["cache_tokens"],
                        "out_tokens": mv["out_tokens"],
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
                        "id": conv_nodes[c]["id"],
                        "parent_id": conv_nodes[c]["parent_id"],
                        "agent_name": conv_nodes[c]["agent_name"] or "subagent",
                        "title": conv_nodes[c]["title"],
                        "nesting_depth": conv_nodes[c]["nesting_depth"],
                        "last_active_epoch": conv_nodes[c]["last_active_epoch"],
                        "last_context_tokens": conv_nodes[c]["last_context_tokens"],
                        "is_running": conv_nodes[c]["is_running"],
                        "win": conv_nodes[c]["win"],
                        "all": conv_nodes[c]["all"],
                        "top_model": max(
                            conv_nodes[c]["models"].items(),
                            key=lambda kv: kv[1]["weighted"],
                            default=("—", {}),
                        )[0]
                        if conv_nodes[c]["models"]
                        else "—",
                    }
                    for c in child_ids
                    if c in conv_nodes and (conv_nodes[c]["all"]["calls"] > 0 or conv_nodes[c]["is_running"])
                ],
                key=lambda x: (x["win"]["weighted"], x["all"]["weighted"]),
                reverse=True,
            )

            base = self_node or fam_nodes[0]
            is_active = any(n["is_locked"] or n["is_running"] for n in fam_nodes)
            first_active = min(
                (n["first_step_epoch"] for n in fam_nodes if n["first_step_epoch"] > 0),
                default=0,
            )
            last_active = max((n["last_active_epoch"] for n in fam_nodes), default=0)
            prompt_total = fam_win_in + fam_win_cache
            cache_hit_rate = (fam_win_cache / prompt_total) if prompt_total > 0 else 0.0
            all_prompt_total = fam_all_in + fam_all_cache
            all_cache_hit_rate = (fam_all_cache / all_prompt_total) if all_prompt_total > 0 else 0.0
            rate_15m = sum(n["rate_15m_weighted"] for n in fam_nodes) / 15.0

            total_win_in += fam_win_in
            total_win_cache += fam_win_cache
            total_win_out += fam_win_out
            total_win_calls += fam_win_calls
            total_win_weighted += fam_win_weighted
            total_gemini_weighted += fam_gem_weighted
            total_claude_weighted += fam_cld_weighted
            total_win_cost += fam_win_cost
            total_win_gem_cost += fam_win_gem_cost
            total_win_cld_cost += fam_win_cld_cost
            total_all_cost += fam_all_cost
            total_all_gem_cost += fam_all_gem_cost
            total_all_cld_cost += fam_all_cld_cost
            total_all_calls += fam_all_calls

            projs = sorted(vtx_projects.get(rid, set()))
            if not projs and norm_provider == "vertex":
                auth_info = latest_auth.get(rid)
                if auth_info and auth_info[0] == "adc" and auth_info[1]:
                    projs = [auth_info[1]]

            threads.append(
                {
                    "id": rid,
                    "short_id": rid[:8],
                    "provider": norm_provider,
                    "title": base["title"],
                    "custom_title": base["custom_title"],
                    "auto_title": base["auto_title"],
                    "preview": base["preview"],
                    "workspace_short": base["workspace_short"],
                    "workspace_path": base["workspace_path"],
                    "surface": base["surface"],
                    "quota_project": projs[0] if (projs and norm_provider == "vertex") else "",
                    "archived": base["archived"],
                    "pinned": base["pinned"],
                    "is_active": is_active,
                    "is_running": any(n["is_running"] for n in fam_nodes),
                    "first_active_epoch": first_active,
                    "last_active_epoch": last_active,
                    "current_context_tokens": base["last_context_tokens"],
                    "peak_context_tokens": max((n["peak_context_tokens"] for n in fam_nodes), default=0),
                    "context_sparkline": base["context_sparkline"],
                    "burn_rate_per_min": round(rate_15m, 1),
                    "subagent_count": len(children_detail),
                    "subagent_win_share": round(sub_win_weighted / fam_win_weighted, 4) if fam_win_weighted > 0 else 0.0,
                    "subagent_all_share": round(sub_all_weighted / fam_all_weighted, 4) if fam_all_weighted > 0 else 0.0,
                    "cache_hit_rate": round(cache_hit_rate, 4),
                    "all_cache_hit_rate": round(all_cache_hit_rate, 4),
                    "self_win": base["win"] if self_node else None,
                    "win": {
                        "in_tokens": fam_win_in,
                        "cache_tokens": fam_win_cache,
                        "out_tokens": fam_win_out,
                        "gross_tokens": fam_win_in + fam_win_cache + fam_win_out,
                        "billable_tokens": fam_win_in + fam_win_out,
                        "weighted": round(fam_win_weighted, 1),
                        "gemini_weighted": round(fam_gem_weighted, 1),
                        "claude_weighted": round(fam_cld_weighted, 1),
                        "est_cost_usd": round(fam_win_cost, 4),
                        "calls": fam_win_calls,
                    },
                    "all": {
                        "in_tokens": fam_all_in,
                        "cache_tokens": fam_all_cache,
                        "out_tokens": fam_all_out,
                        "gross_tokens": fam_all_in + fam_all_cache + fam_all_out,
                        "billable_tokens": fam_all_in + fam_all_out,
                        "weighted": round(fam_all_weighted, 1),
                        "est_cost_usd": round(fam_all_cost, 4),
                        "calls": fam_all_calls,
                    },
                    "models": models_list,
                    "children": children_detail[:100],
                }
            )

        for t in threads:
            w = t["win"]["weighted"]
            gw = t["win"]["gemini_weighted"]
            cw = t["win"]["claude_weighted"]
            t["win"]["share"] = round(w / total_win_weighted, 4) if total_win_weighted > 0 else 0.0
            t["win"]["gemini_share"] = round(gw / total_gemini_weighted, 4) if total_gemini_weighted > 0 else 0.0
            t["win"]["claude_share"] = round(cw / total_claude_weighted, 4) if total_claude_weighted > 0 else 0.0

        threads.sort(
            key=lambda x: (x["win"]["weighted"], 1 if x["is_active"] else 0, x["all"]["weighted"]),
            reverse=True,
        )

        top_thread_ids = [t["id"] for t in threads[:6] if t["win"]["weighted"] > 0 or win_key == "all"]
        id_to_label = {t["id"]: t["title"] for t in threads}
        for i, bt in enumerate(bucket_totals):
            by_r = bucket_by_root[i]
            breakdown: dict[str, float] = {}
            other = 0.0
            for rid_k, val in by_r.items():
                if rid_k in top_thread_ids:
                    breakdown[rid_k] = round(val, 1)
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
                    "group": mv["group"],
                    "in_tokens": mv["in_tokens"],
                    "cache_tokens": mv["cache_tokens"],
                    "out_tokens": mv["out_tokens"],
                    "gross_tokens": mv["in_tokens"] + mv["cache_tokens"] + mv["out_tokens"],
                    "weighted": round(mv["weighted"], 1),
                    "est_cost_usd": round(mv["est_cost_usd"], 4),
                    "share": round(mv["weighted"] / total_win_weighted, 4) if total_win_weighted > 0 else 0.0,
                    "calls": mv["calls"],
                }
                for mod, mv in global_models.items()
            ],
            key=lambda x: x["weighted"],
            reverse=True,
        )

        active_threads = [t for t in threads if t["is_active"]]
        active_context_sum = sum(t["current_context_tokens"] for t in active_threads)
        prompt_sum = total_win_in + total_win_cache
        global_cache_hit = (total_win_cache / prompt_sum) if prompt_sum > 0 else 0.0

        return {
            "threads": threads,
            "timeline": {
                "bucket_seconds": bucket_sec,
                "series": [
                    {"id": tid, "title": id_to_label.get(tid, tid[:8])}
                    for tid in top_thread_ids
                ],
                "buckets": bucket_totals,
            },
            "models": models_summary,
            "totals": {
                "root_thread_count": len(threads),
                "active_terminal_count": len(active_threads),
                "total_subagent_runs": sum(t["subagent_count"] for t in threads),
                "active_context_sum": active_context_sum,
                "max_active_context": max((t["current_context_tokens"] for t in active_threads), default=0),
                "in_tokens": total_win_in,
                "cache_tokens": total_win_cache,
                "out_tokens": total_win_out,
                "gross_tokens": total_win_in + total_win_cache + total_win_out,
                "billable_tokens": total_win_in + total_win_out,
                "weighted_tokens": round(total_win_weighted, 1),
                "gemini_weighted": round(total_gemini_weighted, 1),
                "claude_weighted": round(total_claude_weighted, 1),
                "est_cost_usd": round(total_win_cost, 4),
                "gemini_est_cost_usd": round(total_win_gem_cost, 4),
                "claude_est_cost_usd": round(total_win_cld_cost, 4),
                "all_est_cost_usd": round(total_all_cost, 4),
                "all_gemini_est_cost_usd": round(total_all_gem_cost, 4),
                "all_claude_est_cost_usd": round(total_all_cld_cost, 4),
                "all_calls": total_all_calls,
                "calls": total_win_calls,
                "cache_hit_rate": round(global_cache_hit, 4),
            },
        }

    def _build_diagnostics(
        self,
        threads: list[dict[str, Any]],
        win_key: str,
        colab_info: dict[str, Any] | None = None,
        provider: str = "subscription",
        pending_approvals: list[dict[str, Any]] | None = None,
        remote_control: dict[str, Any] | None = None,
        feishu_bridge: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        alerts: list[dict[str, Any]] = []
        norm_provider = provider if provider in ("subscription", "vertex", "aistudio") else "subscription"

        if norm_provider == "subscription":
            if (
                remote_control
                and remote_control.get("running")
                and remote_control.get("cloud_connected") is False
            ):
                ar = remote_control.get("auto_reconnect") or {}
                base_detail = (
                    remote_control.get("error")
                    or remote_control.get("cloud_reason")
                    or "WebChannel 长连接已断开，手机端将显示 instance disconnected；建议在顶栏 Remote 面板重启守护进程或重新登录。"
                )
                if ar.get("circuit_open"):
                    extra = ar.get("circuit_reason") or (
                        f"自动重连连续失败 {ar.get('consecutive_failures', 0)} 次已熔断，请在确认登录有效后手动重启或重置熔断。"
                    )
                    detail_txt = f"{base_detail}（{extra}）"
                elif ar.get("enabled"):
                    fails = int(ar.get("consecutive_failures") or 0)
                    max_f = int(ar.get("max_failures") or 5)
                    detail_txt = f"{base_detail}（已开启断联自动重连守护 · 失败计数 {fails}/{max_f}）"
                else:
                    detail_txt = base_detail
                alerts.append(
                    {
                        "severity": "high",
                        "kind": "remote_control_disconnected",
                        "title": (
                            "agy remote-control 云端已断连 · 自动重连已熔断"
                            if ar.get("circuit_open")
                            else "agy remote-control 本地进程存活，但云端隧道已断连 (instance disconnected)"
                        ),
                        "detail": detail_txt,
                        "thread_ids": [],
                    }
                )
            if (
                feishu_bridge
                and feishu_bridge.get("installed")
                and feishu_bridge.get("status") == "degraded"
            ):
                alerts.append(
                    {
                        "severity": "medium",
                        "kind": "feishu_bridge_degraded",
                        "title": f"飞书远程桥接状态异常 ({feishu_bridge.get('state_label') or 'degraded'})",
                        "detail": (
                            feishu_bridge.get("error")
                            or "飞书 WebSocket 长连接未建立或异常断开，请在顶栏「飞书」面板查看日志或重启。"
                        ),
                        "thread_ids": [],
                    }
                )

        if pending_approvals:
            names = "、".join(
                f"{p['title']} · {p['tool_name']} (Step {p['step_idx']})"
                for p in pending_approvals[:4]
            )
            alerts.append(
                {
                    "severity": "high",
                    "kind": "pending_tool_confirmation",
                    "title": f"{len(pending_approvals)} 个终端正在等待工具权限审批（Surfacing tool confirmation）",
                    "detail": (
                        f"会话 {names} 已暂停在工具权限确认提示。"
                        "请切换至对应终端按下审批快捷键或确认操作后继续执行。"
                    ),
                    "thread_ids": [p["root_id"] or p["conv_id"] for p in pending_approvals[:6]],
                }
            )
        if norm_provider == "vertex":
            chan_lbl = "Vertex AI 终端"
            cost_note = "（即使命中缓存，每 100M Cache Read 仍按 Vertex AI 缓存单价持续计费）"
        elif norm_provider == "aistudio":
            chan_lbl = "AI Studio 终端"
            cost_note = "（Paid Tier 下每次 Cache Read 仍按缓存单价持续计费；Pro 模型 >200K 上下文将触发高阶费率，Free Tier 请留意 RPM/TPM 上限）"
        else:
            chan_lbl = "活跃终端"
            cost_note = "（即使命中缓存，每 100M Cache Read 仍等价约 10M 新输入配额）"

        # 1. Bloated active context windows (>160K tokens per step)
        bloated = [
            t for t in threads
            if t["is_active"] and t["current_context_tokens"] >= 160_000
        ]
        bloated.sort(key=lambda t: t["current_context_tokens"], reverse=True)
        if bloated:
            names = "、".join(
                f"{t['title']} ({t['current_context_tokens'] / 1000:.0f}K)"
                for t in bloated[:4]
            )
            alerts.append(
                {
                    "severity": "high",
                    "kind": "context_bloat",
                    "title": f"{len(bloated)} 个{chan_lbl}单步上下文已超 160K",
                    "detail": (
                        f"终端 {names} 每次工具调用都会携带超大历史上下文{cost_note}。"
                        "建议在这些终端输入 /compact 压缩上下文或开启新会话。"
                    ),
                    "thread_ids": [t["id"] for t in bloated[:4]],
                }
            )

        # 2. High parallel cache-miss burn (Uncached input > 1.5M in window & cache hit < 92%)
        cache_miss_heavy = [
            t for t in threads
            if t["win"]["in_tokens"] >= 1_500_000 and t["cache_hit_rate"] < 0.92
        ]
        cache_miss_heavy.sort(key=lambda t: t["win"]["in_tokens"], reverse=True)
        if cache_miss_heavy:
            names = "、".join(
                f"{t['title']} (未缓存 {t['win']['in_tokens'] / 1e6:.2f}M, 命中率 {t['cache_hit_rate'] * 100:.0f}%)"
                for t in cache_miss_heavy[:3]
            )
            alerts.append(
                {
                    "severity": "medium",
                    "kind": "cache_miss",
                    "title": "并行终端间歇唤醒导致 Prompt Cache 失效重传",
                    "detail": (
                        f"{names} 产生了大量未缓存输入 Token。多终端并行切换时，若某终端闲置超过缓存 TTL 后继续追问，"
                        "整段长历史会按 100% 全价重新计费。建议闲置长会话恢复前先 /compact。"
                    ),
                    "thread_ids": [t["id"] for t in cache_miss_heavy[:3]],
                }
            )

        # 3. Subagent / Swarm fan-out amplification
        swarm_heavy = [
            t for t in threads
            if t["subagent_count"] >= 3 and (
                (t["win"]["weighted"] > 500_000 and t["subagent_win_share"] >= 0.35)
                or (win_key == "all" and t["subagent_all_share"] >= 0.35)
            )
        ]
        swarm_heavy.sort(key=lambda t: t["subagent_count"], reverse=True)
        if swarm_heavy:
            names = "、".join(
                f"{t['title']} ({t['subagent_count']} 个子代理)"
                for t in swarm_heavy[:3]
            )
            alerts.append(
                {
                    "severity": "medium",
                    "kind": "subagent_fanout",
                    "title": "子代理 / Swarm 并发放大效应显著",
                    "detail": (
                        f"主线程 {names} 派生了大量后台 Subagent / Swarm Worker，每个子代理独立维护上下文与工具循环。"
                        "点击下方对应行可展开查看各子代理的具体消耗。"
                    ),
                    "thread_ids": [t["id"] for t in swarm_heavy[:3]],
                }
            )

        # 4. High parallel active count
        active_cnt = sum(1 for t in threads if t["is_active"])
        if active_cnt >= 5:
            ctx_m = sum(t["current_context_tokens"] for t in threads if t["is_active"]) / 1e6
            if norm_provider == "vertex":
                chan_prefix = "Vertex AI "
                detail_msg = (
                    f"当前 {active_cnt} 个活跃 Vertex AI 终端合计驻留上下文 {ctx_m:.2f}M Token，每次并发调用按 GCP API 用量独立计费。"
                )
            elif norm_provider == "aistudio":
                chan_prefix = "AI Studio "
                detail_msg = (
                    f"当前 {active_cnt} 个活跃 AI Studio 终端合计驻留上下文 {ctx_m:.2f}M Token，"
                    "并发调用共享 API Key 所属项目的 RPM / TPM 与 RPD 配额上限，Paid Tier 按实际 Token 计费。"
                )
            else:
                chan_prefix = "AGY "
                detail_msg = (
                    f"所有终端共享同一账号的 5 小时滚动限额与周限额。当前 {active_cnt} 个活跃终端合计驻留上下文 {ctx_m:.2f}M Token。"
                )
            alerts.append(
                {
                    "severity": "info",
                    "kind": "parallel_terminals",
                    "title": f"当前同时开启了 {active_cnt} 个活跃 {chan_prefix}终端",
                    "detail": detail_msg,
                    "thread_ids": [t["id"] for t in threads if t["is_active"]],
                }
            )

        # 5. Colab GPU fleet alerts (idle GPU burn / missing keepalive / low CCU runway)
        if colab_info:
            vms = colab_info.get("active_vms") or []
            ccu = colab_info.get("ccu") or {}

            unattached = [
                v for v in vms
                if v["keepalive_count"] == 0
                and v["kernel_connections"] == 0
                and not v.get("warm_hold")
                and not v.get("bootstrapping")
            ]
            if unattached:
                names = "、".join(f"{v['name']} ({v['accelerator']})" for v in unattached[:4])
                alerts.append(
                    {
                        "severity": "high",
                        "kind": "colab_no_keepalive",
                        "title": f"{len(unattached)} 台 Colab GPU 实例无保活连接（空烧或 3600s 回收风险）",
                        "detail": (
                            f"实例 {names} 当前既无本地 colab exec 保活进程，也无活跃 Jupyter WebSocket。"
                            "若实验已结束请执行 colab stop -s <name> 释放算力；若后台任务仍在跑，将在 3600s 触发空闲断连回收。"
                        ),
                        "thread_ids": [v["thread_id"] for v in unattached if v.get("thread_id")],
                    }
                )

            zero_gpu = [
                v for v in vms
                if v not in unattached
                and not v.get("warm_hold")
                and not v.get("bootstrapping")
                and v["accelerator"] != "CPU"
                and v["uptime_sec"] >= 300
                and v.get("gpu_util_pct") is not None
                and float(v["gpu_util_pct"]) == 0.0
                and float(v.get("vram_used_mib") or 0.0) < 512.0
            ]
            if zero_gpu:
                names = "、".join(
                    f"{v['name']} ({v['accelerator']}, ~{v['est_ccu_per_hr']:.1f} CCU/h)"
                    for v in zero_gpu[:4]
                )
                alerts.append(
                    {
                        "severity": "medium",
                        "kind": "colab_zero_gpu",
                        "title": f"{len(zero_gpu)} 台 Colab GPU 当前显卡利用率 0% 且几乎未占显存",
                        "detail": (
                            f"实例 {names} 已运行超过 5 分钟，但显存占用 < 512MB 且 GPU 利用率为 0%（可能正在跑纯 CPU 阶段或等待任务），仍在按 GPU 单价消耗 CCU。"
                        ),
                        "thread_ids": [v["thread_id"] for v in zero_gpu if v.get("thread_id")],
                    }
                )

            runway = ccu.get("runway_hours")
            if runway is not None and float(runway) < 12.0 and vms:
                alerts.append(
                    {
                        "severity": "high" if float(runway) < 4.0 else "medium",
                        "kind": "colab_low_ccu",
                        "title": f"Colab 算力单元 (CCU) 预计仅够续航 {runway:.1f} 小时",
                        "detail": (
                            f"当前余额 {ccu.get('balance', 0):.1f} CCU，{len(vms)} 台在线实例合计燃烧速率 "
                            f"{ccu.get('burn_rate_hourly', 0):.2f} CCU/h。请留意 Google Drive 权重同步与算力余量。"
                        ),
                        "thread_ids": [],
                    }
                )

            all_jobs = colab_info.get("agent_jobs_all") or colab_info.get("agent_jobs") or []
            warm_jobs = [j for j in all_jobs if j.get("is_live") and j.get("overall_state") == "hold"]
            kw_holds = [j for j in warm_jobs if j.get("keep_warm_unreleased")]
            auto_holds = [j for j in warm_jobs if not j.get("keep_warm_unreleased")]
            if kw_holds:
                names = "、".join(
                    f"{j['session']} ({j.get('sku_label') or j.get('accelerator') or 'VM'})"
                    for j in kw_holds[:4]
                )
                alerts.append(
                    {
                        "severity": "high",
                        "kind": "colab_keep_warm",
                        "title": f"{len(kw_holds)} 个 --keep-warm 实验结束后未释放 GPU（仍在计费）",
                        "detail": (
                            f"会话 {names} 通过 --keep-warm 保留在云端。确认无需复跑后请运行 colab-run stop -s <session>。"
                        ),
                        "thread_ids": [j["thread_id"] for j in kw_holds if j.get("thread_id")],
                    }
                )
            if auto_holds:
                parts = []
                for j in auto_holds[:4]:
                    rem_s = j.get("reaper_remaining_sec")
                    rem_tag = f"剩余 {rem_s // 60}m{rem_s % 60:02d}s" if isinstance(rem_s, int) else "10m 自动回收保护中"
                    parts.append(f"{j['session']} ({rem_tag})")
                alerts.append(
                    {
                        "severity": "info",
                        "kind": "colab_warm_hold",
                        "title": f"{len(auto_holds)} 个失败会话处于 10m 暖保留复用窗口",
                        "detail": (
                            f"会话 {'、'.join(parts)} 触发早期失败暖保留（可直接 0s 复用 VM 续跑，超时无新任务将自动 colab stop）。"
                        ),
                        "thread_ids": [j["thread_id"] for j in auto_holds if j.get("thread_id")],
                    }
                )

            win_jobs = colab_info.get("agent_jobs") or []
            sync_bad = [j for j in win_jobs if j.get("sync_issue") and not j.get("process_lost")]
            if sync_bad:
                names = "、".join(f"{j['session']} ({j.get('overall_label') or j.get('phase')})" for j in sync_bad[:4])
                alerts.append(
                    {
                        "severity": "medium",
                        "kind": "colab_sync_warning",
                        "title": f"{len(sync_bad)} 个 Colab 任务结果同步不完整或缺失预期文件",
                        "detail": (
                            f"会话 {names} 在终态 rclone / manifest 校验中存在未同步或缺失预期产出。"
                            "建议在 Colab 页对应任务卡片检查本地产物目录与 Drive 路径。"
                        ),
                        "thread_ids": [j["thread_id"] for j in sync_bad if j.get("thread_id")],
                    }
                )

            lost_jobs = [
                j for j in win_jobs
                if j.get("process_lost") and not j.get("is_archived_attempt")
            ]
            if lost_jobs:
                names = "、".join(f"{j['session']} ({j.get('phase')})" for j in lost_jobs[:4])
                alerts.append(
                    {
                        "severity": "medium",
                        "kind": "colab_process_lost",
                        "title": f"{len(lost_jobs)} 个 Colab 任务本地控制进程失联（云端无对应 VM）",
                        "detail": (
                            f"会话 {names} 本地 PID 已退出但未写入终态，且云端已无活跃实例。"
                            "可在 Colab 页展开任务抽屉查看末尾日志或重跑恢复。"
                        ),
                        "thread_ids": [j["thread_id"] for j in lost_jobs if j.get("thread_id")],
                    }
                )

            fleet = colab_info.get("fleet") or {}
            slots_used = int(fleet.get("slots_used") if fleet.get("slots_used") is not None else len(vms))
            slots_limit = int(fleet.get("slots_limit") or 5)
            a100_hm_used = int(fleet.get("a100_hm_used") or 0)
            a100_hm_limit = int(fleet.get("a100_hm_limit") or 2)
            alloc_issues = [
                j for j in win_jobs
                if not j.get("is_archived_attempt")
                and (
                    j.get("effective_phase") == "ALLOCATION_FAILED"
                    or (
                        j.get("is_live")
                        and j.get("overall_state") == "grabbing"
                        and any("HTTP_412" in str(g.get("code") or "") for g in (j.get("last_grab_results") or []))
                    )
                )
            ]
            if alloc_issues:
                parts = []
                for j in alloc_issues[:4]:
                    codes = [str(g.get("code") or "") for g in (j.get("last_grab_results") or []) if g.get("code")]
                    code_tag = ",".join(dict.fromkeys(codes[:2]))
                    parts.append(f"{j['session']} ({code_tag or j.get('overall_label')})")
                alerts.append(
                    {
                        "severity": "medium",
                        "kind": "colab_alloc_failed",
                        "title": f"{len(alloc_issues)} 个 Colab 任务 GPU 抢卡受限或全梯队失败",
                        "detail": (
                            f"会话 {'、'.join(parts)} 触发抢卡失败/并发上限。"
                            f"当前账户并发槽位 {slots_used}/{slots_limit}（A100 High-RAM {a100_hm_used}/{a100_hm_limit}）。"
                        ),
                        "thread_ids": [j["thread_id"] for j in alloc_issues if j.get("thread_id")],
                    }
                )

            raw_cli_jobs = [
                j for j in all_jobs
                if j.get("is_live") and j.get("source") == "colab_cli"
            ]
            if raw_cli_jobs:
                names = "、".join(f"{j['session']} ({j.get('sku_label') or 'VM'})" for j in raw_cli_jobs[:4])
                alerts.append(
                    {
                        "severity": "info",
                        "kind": "colab_raw_cli",
                        "title": f"{len(raw_cli_jobs)} 台在线 GPU 通过原生 colab CLI 运行（无自动同步/停机保护）",
                        "detail": (
                            f"实例 {names} 未使用 colab-run 托管。实验结束后请及时手动回传产物并执行 colab stop。"
                        ),
                        "thread_ids": [j["thread_id"] for j in raw_cli_jobs if j.get("thread_id")],
                    }
                )

        return alerts
