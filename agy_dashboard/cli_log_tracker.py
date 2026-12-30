"""Incremental cli-*.log parser and optional macOS confirmation notification dispatcher."""

from __future__ import annotations

import glob
import json
import os
import re
import threading
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .ag_models import is_aistudio_auth_method
from .utils import redact_secret_text, run_cmd_pg


_CLILOG_SESSION_CONV_RE = re.compile(
    r"(?:Created conversation|Streaming conversation|Resuming conversation|Loaded conversation|Loading/Resuming session:|Starting conversation update stream for|Sending user message to conversation|Forwarding user message to conversation|Tool confirmation for conversation)\s+([0-9a-f-]{36})"
)
_LOG_NAME_YM_RE = re.compile(r"(?:^|-)(\d{4})(\d{2})\d{2}_")
_CLILOG_TURN_CONV_RE = re.compile(
    r"(?:Created conversation|Sending user message to conversation|Forwarding user message to conversation|Tool confirmation for conversation)\s+([0-9a-f-]{36})"
)
_CLILOG_AUTH_RE = re.compile(
    r"applyAuthResult:.*authMethod=([^,\s]+)(?:.*quotaProject=([^\s]*))?"
)
_CLILOG_CHAINED_AUTH_RE = re.compile(
    r"ChainedAuth:\s+authenticated via\s+([^\s(]+)",
    re.IGNORECASE,
)
_CLILOG_TS_RE = re.compile(r"^[IWEF](\d{2})(\d{2})\s+(\d{2}:\d{2}:\d{2})")
_CLILOG_SURFACING_RE = re.compile(
    r'Surfacing tool confirmation:\s+"([^"]+)"\s+at step\s+(\d+)'
)
_CLILOG_RESPONDING_RE = re.compile(
    r"Responding to tool confirmation:\s+convID=([0-9a-f-]{36}),\s*stepIdx=(\d+)"
)
_CLILOG_RESOLVED_CONV_RE = re.compile(
    r"Tool confirmation for conversation\s+([0-9a-f-]{36})\s+step\s+(\d+)"
)
_CLILOG_CANCEL_CASCADE_RE = re.compile(
    r'(?:CancelCascadeInvocation requested:\s+cascade_id="?|Cancel requested for cascade\s+)([0-9a-f-]{36})'
)
_CLILOG_RESET_PROMPT_RE = re.compile(
    r"(?:Created conversation|Resuming conversation|Loaded conversation|Sending user message to conversation|Forwarding user message to conversation)\s+([0-9a-f-]{36})"
)


@dataclass(frozen=True)
class _CliLogSpan:
    cid: str
    auth_method: str
    quota_project: str
    start_epoch: int
    end_epoch: int
    has_turn: bool
    stopped: bool
    switched: bool = False


@dataclass(frozen=True)
class _CliLogPendingConfirmation:
    cid: str
    tool_name: str
    step_idx: int
    surfaced_epoch: int


@dataclass
class _CliLogParsed:
    mtime_ns: int
    size: int
    spans: list[_CliLogSpan]
    pending_confirmations: list[_CliLogPendingConfirmation] = field(default_factory=list)


def _escape_applescript_str(text: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", str(text or "")).strip()
    return cleaned.replace("\\", "\\\\").replace('"', '\\"')


class ApprovalNotifier:
    """Watermarked, deduplicated optional macOS native notification dispatcher for pending approvals."""

    def __init__(
        self,
        *,
        allow_osascript: bool = True,
        notify_fn: Any = None,
        boot_epoch: int | None = None,
    ) -> None:
        self._allow_osascript = bool(allow_osascript)
        self._notify_fn = notify_fn
        self._boot_epoch = int(boot_epoch if boot_epoch is not None else time.time())
        self._lock = threading.Lock()
        self._seen_keys: set[str] = set()

    def process(self, pending_approvals: list[dict[str, Any]], *, enabled: bool) -> list[str]:
        dispatched: list[str] = []
        if not pending_approvals:
            return dispatched
        to_send: list[dict[str, Any]] = []
        with self._lock:
            for item in pending_approvals:
                key = str(item.get("key") or "")
                if not key or key in self._seen_keys:
                    continue
                surfaced_at = int(item.get("surfaced_at") or 0)
                if surfaced_at > 0 and surfaced_at < (self._boot_epoch - 5):
                    # Mark historical pre-boot confirmations seen without firing popup spam on restart
                    self._seen_keys.add(key)
                    continue
                if not enabled:
                    continue
                self._seen_keys.add(key)
                to_send.append(item)
                dispatched.append(key)
            if len(self._seen_keys) > 2000:
                self._seen_keys = set(list(self._seen_keys)[-800:])

        for item in to_send:
            title = f"AGY 需要审批: {item.get('tool_name') or 'Tool'}"
            subtitle = f"{item.get('title') or item.get('short_id') or ''} · Step {item.get('step_idx') or 0}"
            ws = item.get("workspace_short") or ""
            body = (
                f"项目 {ws} 等待确认操作 ({item.get('tool_name') or 'Tool'})"
                if ws
                else f"会话 {item.get('short_id') or ''} 等待确认操作"
            )
            if self._notify_fn is not None:
                try:
                    self._notify_fn(title, subtitle, body, item)
                except Exception:
                    pass
            elif self._allow_osascript:
                t = threading.Thread(
                    target=self._run_osascript,
                    args=(title, subtitle, body),
                    daemon=True,
                )
                t.start()
        return dispatched

    @staticmethod
    def _run_osascript(title: str, subtitle: str, body: str) -> None:
        script = (
            f'display notification "{_escape_applescript_str(body)}" '
            f'with title "{_escape_applescript_str(title)}" '
            f'subtitle "{_escape_applescript_str(subtitle)}"'
        )
        try:
            run_cmd_pg(["osascript", "-e", script], timeout=4.0)
        except Exception:
            pass


class CliLogAuthTracker:
    """Incrementally parses cli-*.log / acp-server-*.log files and persists auth spans across log rotation."""

    def __init__(self, *, archive_path: str | None = None) -> None:
        self._cache: OrderedDict[str, _CliLogParsed] = OrderedDict()
        self._hour_epoch_cache: dict[tuple[int, int, int, int], int] = {}
        self._archive_path: str | None = str(archive_path or "").strip() or None
        self._archive_lock = threading.Lock()
        self._archived_by_log: OrderedDict[str, list[_CliLogSpan]] = OrderedDict()
        if self._archive_path:
            self._load_archive()

    @staticmethod
    def _make_log_key(base_dir: str, log_path: str) -> str:
        surf = os.path.basename(os.path.normpath(base_dir)) or "cli"
        return f"{surf}/{os.path.basename(log_path)}"

    def _load_archive(self) -> None:
        if not self._archive_path or not os.path.isfile(self._archive_path):
            return
        try:
            with open(self._archive_path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            files_map = obj.get("files") if isinstance(obj, dict) else None
            if not isinstance(files_map, dict):
                return
            with self._archive_lock:
                for lkey, raw_spans in files_map.items():
                    if not isinstance(lkey, str) or not isinstance(raw_spans, list):
                        continue
                    parsed_spans: list[_CliLogSpan] = []
                    for item in raw_spans:
                        if not isinstance(item, dict):
                            continue
                        cid = str(item.get("cid") or "").strip()
                        if not cid:
                            continue
                        parsed_spans.append(
                            _CliLogSpan(
                                cid=cid,
                                auth_method=str(item.get("auth_method") or "consumer"),
                                quota_project=str(item.get("quota_project") or ""),
                                start_epoch=int(item.get("start_epoch") or 0),
                                end_epoch=int(item.get("end_epoch") or 0),
                                has_turn=bool(item.get("has_turn", False)),
                                stopped=bool(item.get("stopped", True)),
                                switched=bool(item.get("switched", False)),
                            )
                        )
                    if parsed_spans:
                        self._archived_by_log[lkey] = parsed_spans
        except Exception:
            pass

    def _flush_archive(self) -> None:
        if not self._archive_path:
            return
        with self._archive_lock:
            if len(self._archived_by_log) > 4000:
                removable = [
                    k
                    for k, sps in self._archived_by_log.items()
                    if not k.startswith("recovered:")
                    and all(sp.auth_method == "consumer" for sp in sps)
                ]
                for k in removable[: max(0, len(self._archived_by_log) - 3500)]:
                    self._archived_by_log.pop(k, None)
            files_payload = {
                lkey: [
                    {
                        "cid": sp.cid,
                        "auth_method": sp.auth_method,
                        "quota_project": sp.quota_project,
                        "start_epoch": sp.start_epoch,
                        "end_epoch": sp.end_epoch,
                        "has_turn": sp.has_turn,
                        "stopped": sp.stopped,
                        "switched": sp.switched,
                    }
                    for sp in sps
                ]
                for lkey, sps in self._archived_by_log.items()
                if sps
            }
        try:
            parent = os.path.dirname(self._archive_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_p = f"{self._archive_path}.tmp.{threading.get_ident()}"
            with open(tmp_p, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "updated_at": int(time.time()),
                        "files": files_payload,
                    },
                    f,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            try:
                os.chmod(tmp_p, 0o600)
            except OSError:
                pass
            os.replace(tmp_p, self._archive_path)
        except OSError:
            pass

    def _collect_log_entries(
        self,
        base_dirs: list[str],
        *,
        include_presence: bool = False,
    ) -> tuple[list[tuple[str, os.stat_result, _CliLogParsed]], set[str]]:
        disk_locks: set[str] = set()
        log_entries: list[tuple[str, os.stat_result, _CliLogParsed]] = []
        archive_dirty = False
        for base_dir in base_dirs:
            if include_presence:
                pres_dir = os.path.join(base_dir, "presence")
                if os.path.isdir(pres_dir):
                    for lp in glob.glob(os.path.join(pres_dir, "*.lock")):
                        disk_locks.add(os.path.basename(lp)[:-5])
            log_dir = os.path.join(base_dir, "log")
            if not os.path.isdir(log_dir):
                continue
            for pat in ("cli-*.log", "acp-server-*.log"):
                for p in glob.glob(os.path.join(log_dir, pat)):
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    lkey = self._make_log_key(base_dir, p)
                    cached = self._cache.get(p)
                    re_parsed = False
                    if cached is not None and cached.mtime_ns == st.st_mtime_ns and cached.size == st.st_size:
                        self._cache.move_to_end(p)
                        parsed = cached
                    else:
                        parsed = self._parse_file(p, st)
                        self._cache[p] = parsed
                        self._cache.move_to_end(p)
                        re_parsed = True
                    if self._archive_path and parsed.spans:
                        with self._archive_lock:
                            if re_parsed or lkey not in self._archived_by_log:
                                self._archived_by_log[lkey] = list(parsed.spans)
                                self._archived_by_log.move_to_end(lkey)
                                archive_dirty = True
                    log_entries.append((p, st, parsed))
        self._prune_cache()
        if archive_dirty:
            self._flush_archive()
        return log_entries, disk_locks

    def _build_auth_from_entries(
        self,
        log_entries: list[tuple[str, os.stat_result, _CliLogParsed]],
        now_sec: int,
    ) -> tuple[
        dict[str, list[tuple[int, int, str]]],
        dict[str, list[tuple[int, int]]],
        dict[str, tuple[str, str, int]],
        dict[str, list[dict[str, Any]]],
    ]:
        adc_windows: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
        consumer_windows: dict[str, list[tuple[int, int]]] = defaultdict(list)
        evidence_windows: dict[str, list[dict[str, Any]]] = defaultdict(list)
        latest_auth: dict[str, tuple[str, str, int]] = {}
        latest_rank: dict[str, tuple[int, int, int]] = {}

        def _record_span(sp: _CliLogSpan, *, file_live: bool) -> None:
            is_live = (not sp.stopped) and (not sp.switched) and file_live
            if sp.switched:
                eff_end = sp.end_epoch
                eff_start = sp.start_epoch - 5
            elif sp.stopped:
                eff_end = sp.end_epoch + 2
                eff_start = sp.start_epoch - 5
            elif is_live:
                eff_end = max(sp.end_epoch + 30, now_sec + 30)
                eff_start = sp.start_epoch - 5
            else:
                eff_end = sp.end_epoch + 15
                eff_start = sp.start_epoch - 5
            if sp.auth_method == "adc":
                adc_windows[sp.cid].append((eff_start, eff_end, sp.quota_project))
            elif not is_aistudio_auth_method(sp.auth_method):
                consumer_windows[sp.cid].append((eff_start, eff_end))
            evidence_windows[sp.cid].append(
                {
                    "auth_method": sp.auth_method,
                    "quota_project": sp.quota_project,
                    "start_epoch": sp.start_epoch,
                    "end_epoch": sp.end_epoch,
                    "eff_start": eff_start,
                    "eff_end": eff_end,
                    "has_turn": sp.has_turn,
                    "stopped": sp.stopped,
                    "is_live": is_live,
                }
            )
            rank = (1 if is_live else 0, 1 if sp.has_turn else 0, sp.end_epoch)
            prev_rank = latest_rank.get(sp.cid)
            if prev_rank is None or rank >= prev_rank:
                latest_rank[sp.cid] = rank
                latest_auth[sp.cid] = (sp.auth_method, sp.quota_project, sp.end_epoch)

        active_keys: set[str] = set()
        for p, st, parsed in log_entries:
            active_keys.add(self._make_log_key(os.path.dirname(os.path.dirname(p)), p))
            file_live = -10 <= (now_sec - int(st.st_mtime)) < 120
            for sp in parsed.spans:
                _record_span(sp, file_live=file_live)

        with self._archive_lock:
            archived_items = [
                sps for lkey, sps in self._archived_by_log.items() if lkey not in active_keys
            ]
        for sps in archived_items:
            for sp in sps:
                _record_span(sp, file_live=False)

        return adc_windows, consumer_windows, latest_auth, evidence_windows

    @staticmethod
    def _filter_pending_from_entries(
        log_entries: list[tuple[str, os.stat_result, _CliLogParsed]],
        disk_locks: set[str],
        now_sec: int,
        *,
        active_locks: set[str] | None = None,
        transcripts: dict[str, Any] | None = None,
        find_root: Any = None,
    ) -> list[dict[str, Any]]:
        has_any_pending = any(parsed.pending_confirmations for _, _, parsed in log_entries)
        if not has_any_pending:
            return []

        cid_log_spans: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
        for p, _, parsed in log_entries:
            for sp in parsed.spans:
                cid_log_spans[sp.cid].append((p, sp.start_epoch, sp.end_epoch))

        dedup: dict[tuple[str, int], dict[str, Any]] = {}
        for p, st, parsed in log_entries:
            if not parsed.pending_confirmations:
                continue
            log_mtime = int(st.st_mtime)
            file_age = now_sec - log_mtime
            for pc in parsed.pending_confirmations:
                if not pc.cid:
                    continue
                rid = find_root(pc.cid) if find_root is not None else pc.cid
                in_lock = bool(
                    active_locks and (pc.cid in active_locks or (rid and rid in active_locks))
                )
                has_disk_lock = (pc.cid in disk_locks) or (bool(rid) and rid in disk_locks)

                if in_lock:
                    if file_age > 43200 or file_age < -30:
                        continue
                elif has_disk_lock:
                    # Lock file exists on disk without flock => CLI process has exited
                    continue
                else:
                    # Fallback when no lock file exists (e.g. minimal fixtures or early startup)
                    if file_age > 300 or file_age < -30:
                        continue

                # If a newer cli-*.log resumed or started turns for this cid after surfacing, drop older prompt
                if any(
                    other_p != p and other_start > (pc.surfaced_epoch + 5)
                    for other_p, other_start, _ in cid_log_spans.get(pc.cid, ())
                ):
                    continue

                # If transcript already progressed past step_idx, the tool confirmation already resolved
                if transcripts:
                    tr = transcripts.get(pc.cid)
                    if tr is not None and tr.last_step_index > pc.step_idx:
                        continue

                key = (pc.cid, pc.step_idx)
                prev = dedup.get(key)
                if prev is not None and prev["surfaced_at"] >= pc.surfaced_epoch:
                    continue
                dedup[key] = {
                    "conv_id": pc.cid,
                    "root_id": rid or pc.cid,
                    "tool_name": pc.tool_name,
                    "step_idx": pc.step_idx,
                    "surfaced_at": pc.surfaced_epoch,
                    "log_file": os.path.basename(p),
                    "log_mtime": log_mtime,
                    "is_terminal_open": in_lock,
                }

        items = list(dedup.values())
        items.sort(key=lambda x: (x["surfaced_at"], x["step_idx"]), reverse=True)
        return items

    def scan(
        self, base_dirs: list[str], now_sec: int
    ) -> tuple[
        dict[str, list[tuple[int, int, str]]],
        dict[str, list[tuple[int, int]]],
        dict[str, tuple[str, str, int]],
    ]:
        adc_windows, consumer_windows, latest_auth, _ = self.scan_with_evidence(base_dirs, now_sec)
        return adc_windows, consumer_windows, latest_auth

    def scan_with_evidence(
        self, base_dirs: list[str], now_sec: int
    ) -> tuple[
        dict[str, list[tuple[int, int, str]]],
        dict[str, list[tuple[int, int]]],
        dict[str, tuple[str, str, int]],
        dict[str, list[dict[str, Any]]],
    ]:
        log_entries, _ = self._collect_log_entries(base_dirs, include_presence=False)
        return self._build_auth_from_entries(log_entries, now_sec)

    def scan_all(
        self,
        base_dirs: list[str],
        now_sec: int,
        *,
        active_locks: set[str] | None = None,
        transcripts: dict[str, Any] | None = None,
        find_root: Any = None,
    ) -> tuple[
        dict[str, list[tuple[int, int, str]]],
        dict[str, list[tuple[int, int]]],
        dict[str, tuple[str, str, int]],
        dict[str, list[dict[str, Any]]],
        list[dict[str, Any]],
    ]:
        """Single-pass glob/stat scan returning both auth windows and pending confirmations."""
        log_entries, disk_locks = self._collect_log_entries(base_dirs, include_presence=True)
        adc_w, con_w, latest_a, ev_w = self._build_auth_from_entries(log_entries, now_sec)
        pending = self._filter_pending_from_entries(
            log_entries,
            disk_locks,
            now_sec,
            active_locks=active_locks,
            transcripts=transcripts,
            find_root=find_root,
        )
        return adc_w, con_w, latest_a, ev_w, pending

    def _prune_cache(self, max_entries: int = 4096) -> None:
        if len(self._cache) <= max_entries:
            return
        for k in [k for k in self._cache.keys() if not os.path.exists(k)]:
            self._cache.pop(k, None)
        target = max(1, max_entries - 64)
        while len(self._cache) > target:
            self._cache.popitem(last=False)

    def scan_pending_confirmations(
        self,
        base_dirs: list[str],
        now_sec: int,
        *,
        active_locks: set[str] | None = None,
        transcripts: dict[str, Any] | None = None,
        find_root: Any = None,
    ) -> list[dict[str, Any]]:
        """Detect unclosed 'Surfacing tool confirmation' prompts across recent cli-*.log files."""
        log_entries, disk_locks = self._collect_log_entries(base_dirs, include_presence=True)
        return self._filter_pending_from_entries(
            log_entries,
            disk_locks,
            now_sec,
            active_locks=active_locks,
            transcripts=transcripts,
            find_root=find_root,
        )

    def _parse_file(self, path: str, st: os.stat_result) -> _CliLogParsed:
        bname = os.path.basename(path)
        ym_m = _LOG_NAME_YM_RE.search(bname)
        if ym_m:
            year = int(ym_m.group(1))
            file_mo = int(ym_m.group(2))
        else:
            dt_m = datetime.fromtimestamp(st.st_mtime)
            year = dt_m.year
            file_mo = dt_m.month

        cur_auth: str | None = None
        pending_chained_auth: str | None = None
        cur_proj = ""
        last_ts = 0
        fallback_ts = int(st.st_mtime)
        prev_ts_key = ""
        prev_ts_val = 0
        # cid -> [start_ts, end_ts, has_turn]
        pre_auth_spans: dict[str, list[Any]] = {}
        open_spans: dict[str, list[Any]] = {}
        closed_spans: list[_CliLogSpan] = []
        after_stop = False
        stop_ts = 0
        cur_conv_cid = ""
        # step_idx -> (cid_hint, tool_name, surfaced_epoch)
        open_prompts: dict[int, tuple[str, str, int]] = {}

        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    ch0 = line[0] if line else ""
                    if ch0 in ("I", "W", "E", "F"):
                        if prev_ts_key and len(line) >= 14 and line[1:14] == prev_ts_key:
                            last_ts = prev_ts_val
                        else:
                            tm = _CLILOG_TS_RE.match(line)
                            if tm:
                                mo = int(tm.group(1))
                                dy = int(tm.group(2))
                                hms = tm.group(3)
                                yr = year + 1 if (file_mo == 12 and mo == 1) else year
                                try:
                                    hr = int(hms[:2])
                                    mn = int(hms[3:5])
                                    sc = int(hms[6:8])
                                    if not (0 <= mn <= 59 and 0 <= sc <= 59):
                                        raise ValueError("invalid minute/second")
                                    hk = (yr, mo, dy, hr)
                                    hr_epoch = self._hour_epoch_cache.get(hk)
                                    if hr_epoch is None:
                                        hr_epoch = int(datetime(yr, mo, dy, hr, 0, 0).timestamp())
                                        if len(self._hour_epoch_cache) > 4096:
                                            self._hour_epoch_cache.clear()
                                        self._hour_epoch_cache[hk] = hr_epoch
                                    last_ts = hr_epoch + mn * 60 + sc
                                    if tm.end() == 14:
                                        prev_ts_key = line[1:14]
                                        prev_ts_val = last_ts
                                except ValueError:
                                    pass

                    ts_now = last_ts or fallback_ts

                    if "Stopping conversation stream" in line:
                        after_stop = True
                        stop_ts = ts_now
                        open_prompts.clear()
                        for sp in pre_auth_spans.values():
                            sp[1] = max(sp[1], ts_now)
                        for sp in open_spans.values():
                            sp[1] = max(sp[1], ts_now)
                        continue

                    if "Surfacing tool confirmation:" in line:
                        sm_conf = _CLILOG_SURFACING_RE.search(line)
                        if sm_conf:
                            tname = redact_secret_text(sm_conf.group(1).strip())[:64]
                            sidx = int(sm_conf.group(2))
                            open_prompts[sidx] = (cur_conv_cid, tname, ts_now)
                        continue

                    if "Responding to tool confirmation:" in line:
                        rm_conf = _CLILOG_RESPONDING_RE.search(line)
                        if rm_conf:
                            r_cid = rm_conf.group(1)
                            r_step = int(rm_conf.group(2))
                            cur_conv_cid = r_cid
                            open_prompts.pop(r_step, None)
                        continue

                    if "Cancel" in line:
                        cam = _CLILOG_CANCEL_CASCADE_RE.search(line)
                        if cam:
                            c_cid = cam.group(1)
                            for sk in [
                                k
                                for k, (pcid, _, _) in open_prompts.items()
                                if not pcid or pcid == c_cid
                            ]:
                                open_prompts.pop(sk, None)

                    if "ChainedAuth:" in line and cur_auth is None:
                        cm_auth = _CLILOG_CHAINED_AUTH_RE.search(line)
                        if cm_auth:
                            via = cm_auth.group(1).strip().lower()
                            if is_aistudio_auth_method(via):
                                pending_chained_auth = "gemini_api_key"
                            elif via == "adc":
                                pending_chained_auth = "adc"
                            elif via in ("keyring", "oauth", "consumer", "google_oauth"):
                                pending_chained_auth = "consumer"

                    if "applyAuthResult:" in line:
                        am = _CLILOG_AUTH_RE.search(line)
                        if am:
                            new_auth = am.group(1)
                            new_proj = (am.group(2) or "").strip()
                            if cur_auth is None:
                                cur_auth = new_auth
                                cur_proj = new_proj
                                for p_cid, p_sp in pre_auth_spans.items():
                                    open_spans[p_cid] = [p_sp[0], max(p_sp[1], ts_now), bool(p_sp[2])]
                                pre_auth_spans.clear()
                            elif new_auth != cur_auth or new_proj != cur_proj:
                                for o_cid, o_sp in open_spans.items():
                                    closed_spans.append(
                                        _CliLogSpan(
                                            cid=o_cid,
                                            auth_method=cur_auth,
                                            quota_project=cur_proj,
                                            start_epoch=o_sp[0],
                                            end_epoch=max(o_sp[1], ts_now),
                                            has_turn=bool(o_sp[2]),
                                            stopped=True,
                                            switched=True,
                                        )
                                    )
                                carry_cids = list(open_spans.keys())
                                open_spans.clear()
                                cur_auth = new_auth
                                cur_proj = new_proj
                                for o_cid in carry_cids:
                                    open_spans[o_cid] = [ts_now, ts_now, False]
                        continue

                    if "conversation" in line or "Loading/Resuming session:" in line:
                        if "Tool confirmation for conversation" in line:
                            cm_res = _CLILOG_RESOLVED_CONV_RE.search(line)
                            if cm_res:
                                c_cid = cm_res.group(1)
                                c_step = int(cm_res.group(2))
                                if not cur_conv_cid:
                                    cur_conv_cid = c_cid
                                open_prompts.pop(c_step, None)
                        cm = _CLILOG_SESSION_CONV_RE.search(line)
                        if cm:
                            cid = cm.group(1)
                            is_turn = bool(_CLILOG_TURN_CONV_RE.search(line))
                            if _CLILOG_RESET_PROMPT_RE.search(line):
                                for sk in [
                                    k
                                    for k, (pcid, _, sep) in open_prompts.items()
                                    if not pcid or pcid != cid or ts_now >= sep
                                ]:
                                    open_prompts.pop(sk, None)
                            if "Tool confirmation for conversation" not in line:
                                cur_conv_cid = cid
                            after_stop = False
                            target_map = pre_auth_spans if cur_auth is None else open_spans
                            sp = target_map.get(cid)
                            if sp is None:
                                target_map[cid] = [ts_now, ts_now, is_turn]
                            else:
                                sp[1] = max(sp[1], ts_now)
                                if is_turn:
                                    sp[2] = True
        except OSError:
            pass

        if cur_auth is None:
            cur_auth = pending_chained_auth or "consumer"
            open_spans = pre_auth_spans

        eof_ts = stop_ts if (after_stop and stop_ts) else (last_ts or fallback_ts)
        for o_cid, o_sp in open_spans.items():
            end_ep = max(o_sp[0], eof_ts if after_stop else max(o_sp[1], eof_ts))
            closed_spans.append(
                _CliLogSpan(
                    cid=o_cid,
                    auth_method=cur_auth,
                    quota_project=cur_proj,
                    start_epoch=o_sp[0],
                    end_epoch=end_ep,
                    has_turn=bool(o_sp[2]),
                    stopped=after_stop,
                )
            )

        pending_confs = [
            _CliLogPendingConfirmation(
                cid=pcid,
                tool_name=tname,
                step_idx=sidx,
                surfaced_epoch=sep,
            )
            for sidx, (pcid, tname, sep) in sorted(open_prompts.items())
            if pcid
        ]

        return _CliLogParsed(
            mtime_ns=st.st_mtime_ns,
            size=st.st_size,
            spans=closed_spans,
            pending_confirmations=pending_confs,
        )
