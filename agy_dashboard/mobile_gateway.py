"""Real-time Tailscale Mobile Gateway: transcript delta engine, kqueue watcher & session control."""

from __future__ import annotations

import json
import os
import select
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .mobile_transcript import (
    _PROMPT_WRAPPER_TAGS,
    _compile_single_mobile_turn,
    _hydrate_lines_from_full,
    _read_jsonl_lines_indexed,
    _split_complete_jsonl_bytes,
    _summarize_tool_call,
    extract_full_user_prompt,
    parse_mobile_transcript_turns,
)
from .review_parser import (
    _TRUNCATED_MARKER_RE,
    _clip_text,
    _parse_iso_epoch,
)
from .terminal_bridge import TerminalBridge, classify_terminal_screen, detect_approval_prompt_kind, tail_digest
from .utils import redact_all_text, redact_secret_text
from .utils.cacheutil import lru_get, lru_set
from .ws_server import MobileWebSocketClient, MobileWebSocketHub

try:
    _O_KQ_FLAGS = os.O_RDONLY | getattr(os, "O_EVTONLY", 0)
except Exception:
    _O_KQ_FLAGS = os.O_RDONLY

MOBILE_CAPABILITIES = ["sessions", "transcripts", "terminal", "fleet", "controls"]
_VOLATILE_FLEET_KEYS = frozenset(
    {
        "generated_at",
        "checked_at",
        "fetched_at",
        "uptime_sec",
        "duration_sec",
        "wait_sec",
        "est_ccu_burned",
        "last_activity_epoch",
        "last_check_at",
        "updated_at",
    }
)


def _redact_mobile_value(val: Any) -> Any:
    if isinstance(val, str):
        return redact_all_text(val)
    if isinstance(val, list):
        return [_redact_mobile_value(v) for v in val]
    if isinstance(val, tuple):
        return [_redact_mobile_value(v) for v in val]
    if isinstance(val, dict):
        return {str(k): _redact_mobile_value(v) for k, v in val.items()}
    return val


def _strip_volatile_fleet_fields(val: Any) -> Any:
    if isinstance(val, list):
        return [_strip_volatile_fleet_fields(v) for v in val]
    if isinstance(val, dict):
        return {
            str(k): _strip_volatile_fleet_fields(v)
            for k, v in val.items()
            if str(k) not in _VOLATILE_FLEET_KEYS
        }
    return val


class _WatchedTranscript:
    __slots__ = (
        "session_id",
        "tp_path",
        "full_path",
        "cwd",
        "ino",
        "offset",
        "line_count",
        "fd",
    )

    def __init__(
        self,
        session_id: str,
        tp_path: str,
        full_path: str,
        cwd: str,
        ino: int = 0,
        offset: int = 0,
        line_count: int = 0,
        fd: int = -1,
    ) -> None:
        self.session_id = session_id
        self.tp_path = tp_path
        self.full_path = full_path
        self.cwd = cwd
        self.ino = ino
        self.offset = offset
        self.line_count = line_count
        self.fd = fd


class MobileGateway:
    """Unified Tailscale mobile backend for session listing, full transcripts, terminal I/O & kqueue WS push."""

    def __init__(
        self,
        *,
        collector: Any,
        ws_hub: MobileWebSocketHub,
        terminal_bridge: TerminalBridge | None = None,
        enable_probe: bool = True,
        kqueue_fallback_sec: float = 0.25,
    ) -> None:
        self.collector = collector
        self.ws_hub = ws_hub
        self.terminal_bridge = terminal_bridge or TerminalBridge(enable_probe=enable_probe)
        self.kqueue_fallback_sec = max(0.05, float(kqueue_fallback_sec))

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_r = -1
        self._wake_w = -1
        try:
            self._wake_r, self._wake_w = os.pipe()
            os.set_blocking(self._wake_r, False)
            os.set_blocking(self._wake_w, False)
        except OSError:
            self._wake_r = self._wake_w = -1

        self._wake_cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._poll_thread: threading.Thread | None = None
        self._watched: dict[str, _WatchedTranscript] = {}
        self._last_pending_keys: dict[str, str] = {}
        self._last_status_by_sid: dict[str, str] = {}
        self._last_sessions_check_at: float = 0.0
        self._last_pending_poll_at: float = 0.0
        self._last_terminal_poll_at: float = 0.0
        self._last_fleet_poll_at: float = 0.0
        self._last_fleet_sig: str = ""
        self._fleet_lock = threading.Lock()
        self._control_change_hooks: list[Any] = []
        self._pending_hook_pokes: list[str] = []
        self._handle_cache_lock = threading.Lock()
        self._handle_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def start(self) -> None:
        with self._lock:
            kq_alive = self._thread is not None and self._thread.is_alive()
            poll_alive = self._poll_thread is not None and self._poll_thread.is_alive()
            if kq_alive and poll_alive:
                return
            self._stop_event.clear()
            if not kq_alive:
                self._thread = threading.Thread(
                    target=self._stream_loop,
                    name="agy-mobile-kqueue",
                    daemon=True,
                )
                self._thread.start()
            if not poll_alive:
                self._poll_thread = threading.Thread(
                    target=self._poll_loop,
                    name="agy-mobile-poll",
                    daemon=True,
                )
                self._poll_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.poke()
        for t in (self._thread, self._poll_thread):
            if t is not None and t.is_alive():
                t.join(timeout=2.0)
        self._close_all_watched()
        for fd in (self._wake_r, self._wake_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._wake_r = self._wake_w = -1

    def _invalidate_handle_cache(self, session_id: str = "") -> None:
        if not session_id:
            return
        with self._handle_cache_lock:
            self._handle_cache.pop(session_id, None)
            for k in list(self._handle_cache.keys()):
                _, item = self._handle_cache[k]
                if session_id in (
                    item.get("id"),
                    item.get("session_id"),
                    item.get("conversation_id"),
                    item.get("session_key"),
                ):
                    self._handle_cache.pop(k, None)

    def _overlay_live_pending_approval(self, item: dict[str, Any]) -> dict[str, Any]:
        conv_id = str(item.get("conversation_id") or "")
        prim_id = str(item.get("id") or "")
        pending_lock = getattr(self.collector, "_pending_lock", None)
        if pending_lock is not None:
            with pending_lock:
                pending_list = list(getattr(self.collector, "_last_pending_approvals", []))
        else:
            pending_list = list(getattr(self.collector, "_last_pending_approvals", []))
        pa = None
        for cand in pending_list:
            if conv_id and cand.get("conv_id") == conv_id:
                pa = cand
                break
        if pa is None:
            for cand in pending_list:
                if (conv_id and cand.get("root_id") == conv_id) or (
                    prim_id and (cand.get("conv_id") == prim_id or cand.get("root_id") == prim_id)
                ):
                    pa = cand
                    break
        out = dict(item)
        out["terminal"] = dict(item.get("terminal") or {})
        if pa is not None:
            out["pending_approval"] = pa
            out["status"] = "waiting_approval"
            out["can_approve"] = bool(out.get("can_interact"))
        elif (out.get("pending_approval") or {}).get("source") != "terminal_screen":
            out["pending_approval"] = None
            if out.get("status") == "waiting_approval":
                screen_st = str(out["terminal"].get("screen_status") or "")
                if screen_st == "running":
                    out["status"] = "running"
                elif out.get("is_live"):
                    out["status"] = "idle"
            out["can_approve"] = False
        return out

    def _get_cached_target(self, key: str) -> dict[str, Any] | None:
        raw = (key or "").strip()
        if not raw:
            return None
        now_m = time.monotonic()
        with self._handle_cache_lock:
            entry = lru_get(self._handle_cache, raw, None)
            if entry is None:
                return None
            ts_cached, item = entry
            if (now_m - ts_cached) > 2.5:
                self._handle_cache.pop(raw, None)
                return None
        return self._overlay_live_pending_approval(item)

    def _put_cached_target(self, keys: list[str], item: dict[str, Any]) -> None:
        snap = dict(item)
        snap["terminal"] = dict(item.get("terminal") or {})
        now_m = time.monotonic()
        with self._handle_cache_lock:
            for k in keys:
                ks = str(k or "").strip()
                if ks:
                    lru_set(self._handle_cache, ks, (now_m, snap), 64)

    def poke(self, session_id: str = "") -> None:
        if session_id:
            self._invalidate_handle_cache(session_id)
            with self._lock:
                self._pending_hook_pokes.append(session_id)
        if self._wake_w >= 0:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass
        with self._wake_cond:
            self._wake_cond.notify_all()

    def notify_hook_event(self, payload: dict[str, Any]) -> None:
        """Called asynchronously/non-blockingly when Stop hook arrives to trigger immediate push."""
        sid = str(
            payload.get("conversation_id")
            or payload.get("session_id")
            or payload.get("cascade_id")
            or ""
        ).strip()
        if sid:
            self.poke(sid)

    def _candidate_base_dirs(self) -> list[str]:
        bases = [self.collector.cli_dir]
        desktop_dir = getattr(self.collector, "desktop_dir", "")
        if (
            getattr(self.collector, "include_desktop", False)
            and desktop_dir
            and os.path.isdir(desktop_dir)
            and os.path.abspath(desktop_dir) != os.path.abspath(self.collector.cli_dir)
        ):
            bases.append(desktop_dir)
        return bases

    def _resolve_transcript_paths(self, cid: str) -> tuple[str, str]:
        if not cid or "/" in cid or "\\" in cid or ".." in cid:
            return "", ""
        for base in self._candidate_base_dirs():
            logs_dir = os.path.join(base, "brain", cid, ".system_generated", "logs")
            tp = os.path.join(logs_dir, "transcript.jsonl")
            if os.path.isfile(tp):
                full_p = os.path.join(logs_dir, "transcript_full.jsonl")
                return tp, full_p if os.path.isfile(full_p) else ""

        try:
            tp = self.collector.review_store.get_transcript_path(cid)
            if tp and os.path.isfile(tp):
                full_p = os.path.join(os.path.dirname(tp), "transcript_full.jsonl")
                return tp, full_p if os.path.isfile(full_p) else ""
        except Exception:
            pass
        return "", ""

    def _resolve_transcript_paths_batch(self, cids: list[str]) -> dict[str, tuple[str, str]]:
        out: dict[str, tuple[str, str]] = {}
        valid_cids = [
            str(cid)
            for cid in cids
            if cid and "/" not in cid and "\\" not in cid and ".." not in cid
        ]
        if not valid_cids:
            return out
        bases = self._candidate_base_dirs()
        missing: list[str] = []
        for cid in dict.fromkeys(valid_cids):
            found: tuple[str, str] | None = None
            for base in bases:
                logs_dir = os.path.join(base, "brain", cid, ".system_generated", "logs")
                tp = os.path.join(logs_dir, "transcript.jsonl")
                if os.path.isfile(tp):
                    full_p = os.path.join(logs_dir, "transcript_full.jsonl")
                    found = (tp, full_p if os.path.isfile(full_p) else "")
                    break
            if found is not None:
                out[cid] = found
            else:
                missing.append(cid)

        if missing:
            try:
                db_paths = self.collector.review_store.get_transcript_paths(missing)
                for cid, tp in db_paths.items():
                    if tp and os.path.isfile(tp):
                        full_p = os.path.join(os.path.dirname(tp), "transcript_full.jsonl")
                        out[cid] = (tp, full_p if os.path.isfile(full_p) else "")
            except Exception:
                pass
        return out

    def _compose_session_item(
        self,
        *,
        primary_id: str,
        conv_id: str,
        rev: dict[str, Any] | None,
        handle: dict[str, Any] | None,
        now_sec: int,
        include_git: bool,
        reg_k2id: dict[str, int],
        cid_to_key: dict[str, str],
        pending_by_cid: dict[str, dict[str, Any]],
        pending_by_root: dict[str, dict[str, Any]],
        transcript_paths_map: dict[str, tuple[str, str]] | None = None,
        git_by_cwd: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        rev_obj = rev or {}
        h_obj = handle or {}
        cwd = str(rev_obj.get("cwd") or h_obj.get("cwd") or "")
        cwd_short = str(
            rev_obj.get("cwd_short")
            or h_obj.get("project")
            or (os.path.basename(cwd.rstrip("/")) if cwd else "")
            or "未绑定工作区"
        )
        pa = (
            rev_obj.get("pending_approval")
            or (pending_by_cid.get(conv_id) if conv_id else None)
            or (pending_by_root.get(conv_id) if conv_id else None)
        )
        screen_st = str(h_obj.get("screen_status") or "")
        rev_status = str(rev_obj.get("status") or "")
        is_open = bool(handle is not None or rev_obj.get("is_terminal_open"))

        if pa is not None or screen_st == "waiting_approval":
            mob_status = "waiting_approval"
            if pa is None and handle is not None:
                pa = {
                    "conv_id": conv_id or primary_id,
                    "root_id": conv_id or primary_id,
                    "tool_name": h_obj.get("approval_hint") or "Terminal Confirmation",
                    "step_idx": 0,
                    "surfaced_at": now_sec,
                    "source": "terminal_screen",
                }
        elif screen_st == "running" or (rev_status == "Running" and is_open):
            mob_status = "running"
        elif rev_status == "Error":
            mob_status = "error"
        elif is_open:
            mob_status = "idle"
        else:
            mob_status = "exited"

        summary_obj = rev_obj.get("session_summary") or {}
        if include_git and is_open and cwd:
            if git_by_cwd is not None and cwd in git_by_cwd:
                git_info = dict(git_by_cwd[cwd])
            else:
                git_info = self.terminal_bridge.get_git_summary(cwd)
        else:
            git_info = {
                "is_git": False,
                "branch": "",
                "dirty_files": 0,
                "staged_files": 0,
                "untracked_files": 0,
            }
        if conv_id:
            if transcript_paths_map is not None:
                tp_path, _ = transcript_paths_map.get(conv_id, ("", ""))
            else:
                tp_path, _ = self._resolve_transcript_paths(conv_id)
        else:
            tp_path = ""

        title = str(
            rev_obj.get("title")
            or h_obj.get("iterm_name")
            or h_obj.get("project")
            or (conv_id[:8] if conv_id else primary_id[:12])
        )
        can_interact = bool(h_obj.get("can_interact"))
        short_num = h_obj.get("terminal_short_id")
        if short_num is None and h_obj.get("session_key"):
            short_num = reg_k2id.get(str(h_obj["session_key"]))

        return {
            "id": primary_id,
            "session_id": primary_id,
            "conversation_id": conv_id,
            "short_id": (conv_id[:8] if conv_id else primary_id[:10]),
            "terminal_short_id": short_num,
            "session_key": str(h_obj.get("session_key") or cid_to_key.get(conv_id, "") or ""),
            "title": redact_secret_text(title),
            "cwd": cwd,
            "cwd_short": cwd_short,
            "status": mob_status,
            "archive_status": rev_status or ("Running" if mob_status == "running" else "Completed"),
            "is_live": is_open,
            "can_interact": can_interact,
            "can_approve": can_interact and mob_status == "waiting_approval",
            "has_transcript": bool(tp_path),
            "is_subagent": bool(rev_obj.get("is_subagent", False)),
            "agent_name": str(rev_obj.get("agent_name") or ""),
            "provider": str(rev_obj.get("provider") or "subscription"),
            "primary_model": str(rev_obj.get("primary_model") or ""),
            "models": rev_obj.get("models") or [],
            "turn_count": int(rev_obj.get("turn_count") or 0),
            "started_at": int(rev_obj.get("started_at") or 0),
            "last_active_at": int(rev_obj.get("last_active_at") or (now_sec if handle else 0)),
            "tokens": {
                "in": int(rev_obj.get("in_tokens") or 0),
                "cache": int(rev_obj.get("cache_tokens") or 0),
                "out": int(rev_obj.get("out_tokens") or 0),
                "gross": int(rev_obj.get("gross_tokens") or 0),
            },
            "latest_intent": str(summary_obj.get("latest_intent") or summary_obj.get("goal") or ""),
            "latest_outcome": str(summary_obj.get("latest_outcome") or summary_obj.get("last_outcome") or ""),
            "tags": summary_obj.get("tags") or [],
            "pending_approval": pa,
            "terminal": {
                "pid": int(h_obj.get("pid") or 0),
                "tty": str(h_obj.get("tty") or ""),
                "etime": str(h_obj.get("etime") or ""),
                "iterm_session_id": str(h_obj.get("iterm_session_id") or ""),
                "tmux_pane": str(h_obj.get("tmux_pane") or ""),
                "tmux_target": str(h_obj.get("tmux_target") or ""),
                "is_focused_iterm": bool(h_obj.get("is_focused_iterm", False)),
                "screen_status": screen_st or ("idle" if can_interact else "offline"),
                "screen_snippet": str(h_obj.get("screen_snippet") or ""),
                "tail_hash": str(h_obj.get("tail_hash") or ""),
            },
            "git": git_info,
        }

    def _build_session_views(
        self,
        *,
        limit: int = 100,
        active_only: bool = False,
        include_subagents: bool = False,
        query: str = "",
        fetch_tails: bool = True,
        include_git: bool = True,
        force_sync: bool = True,
        min_sync_age_sec: float = 3.0,
    ) -> list[dict[str, Any]]:
        now_sec = int(time.time())
        rev_data = self.collector.collect_reviews(
            range_key="all",
            include_subagents=include_subagents,
            include_turns=False,
            limit=max(100, min(limit * 2, 300)),
            force_sync=force_sync,
            min_sync_age_sec=min_sync_age_sec,
            now_epoch=now_sec,
        )
        review_sessions = rev_data.get("sessions") or []
        pending_list = list(rev_data.get("pending_approvals") or getattr(self.collector, "_last_pending_approvals", []))
        live_handles = self.terminal_bridge.discover_live_sessions(
            fetch_tails=fetch_tails,
            max_lines=45,
        )
        reg_k2id, cid_to_key = self.terminal_bridge._read_feishu_registry()
        key_to_cid_reg = {v: k for k, v in cid_to_key.items() if k and v}

        pending_by_cid: dict[str, dict[str, Any]] = {}
        pending_by_root: dict[str, dict[str, Any]] = {}
        for pa in pending_list:
            if pa.get("conv_id"):
                pending_by_cid.setdefault(str(pa["conv_id"]), pa)
            if pa.get("root_id"):
                pending_by_root.setdefault(str(pa["root_id"]), pa)

        # Pair live handles with conversation UUIDs
        handle_by_cid: dict[str, dict[str, Any]] = {}
        unpaired_handles: list[dict[str, Any]] = []

        for h in live_handles:
            skey = str(h.get("session_key") or "")
            cid = str(h.get("conversation_id") or "")
            if not cid and skey in key_to_cid_reg:
                cid = key_to_cid_reg[skey]
            if cid and cid not in handle_by_cid:
                h_copy = dict(h)
                h_copy["conversation_id"] = cid
                handle_by_cid[cid] = h_copy
            else:
                unpaired_handles.append(h)

        # CWD fallback pairing only for uniquely open root sessions without a handle yet
        if unpaired_handles:
            open_by_cwd: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for s in review_sessions:
                sid = str(s.get("session_id") or "")
                if s.get("is_terminal_open") and not s.get("is_subagent") and sid not in handle_by_cid:
                    scwd = str(s.get("cwd") or "").rstrip("/")
                    if scwd:
                        open_by_cwd[scwd].append(s)

            still_unpaired: list[dict[str, Any]] = []
            for h in unpaired_handles:
                hcwd = str(h.get("cwd") or "").rstrip("/")
                cands = open_by_cwd.get(hcwd) or []
                if len(cands) == 1:
                    cand_sid = str(cands[0]["session_id"])
                    h_copy = dict(h)
                    h_copy["conversation_id"] = cand_sid
                    handle_by_cid[cand_sid] = h_copy
                else:
                    still_unpaired.append(h)
            unpaired_handles = still_unpaired

        all_batch_cids = [
            str(rev.get("session_id") or "")
            for rev in review_sessions
            if rev.get("session_id")
        ] + [cid for cid in handle_by_cid.keys() if cid]
        transcript_paths_map = self._resolve_transcript_paths_batch(all_batch_cids)

        rev_cids = {
            str(rev.get("session_id") or "")
            for rev in review_sessions
            if rev.get("session_id")
        }
        extra_rev_by_cid: dict[str, dict[str, Any] | None] = {}
        for cid in handle_by_cid:
            if cid not in rev_cids:
                extra_rev_by_cid[cid] = self.collector.get_review_session(cid, force_sync=False)

        git_by_cwd: dict[str, dict[str, Any]] | None = None
        if include_git:
            unique_open_cwds: list[str] = []
            seen_cwds: set[str] = set()
            for rev in review_sessions:
                sid = str(rev.get("session_id") or "")
                h = handle_by_cid.get(sid)
                if h is not None or rev.get("is_terminal_open"):
                    c = str(rev.get("cwd") or (h or {}).get("cwd") or "")
                    if c and c not in seen_cwds:
                        seen_cwds.add(c)
                        unique_open_cwds.append(c)
            for cid, h in handle_by_cid.items():
                if cid in rev_cids:
                    continue
                rev_single = extra_rev_by_cid.get(cid)
                c = str((rev_single or {}).get("cwd") or h.get("cwd") or "")
                if c and c not in seen_cwds:
                    seen_cwds.add(c)
                    unique_open_cwds.append(c)
            for h in unpaired_handles:
                c = str(h.get("cwd") or "")
                if c and c not in seen_cwds:
                    seen_cwds.add(c)
                    unique_open_cwds.append(c)
            if len(unique_open_cwds) == 1:
                c0 = unique_open_cwds[0]
                git_by_cwd = {c0: self.terminal_bridge.get_git_summary(c0)}
            elif len(unique_open_cwds) > 1:
                git_by_cwd = {}
                with ThreadPoolExecutor(
                    max_workers=min(6, len(unique_open_cwds)),
                    thread_name_prefix="agy-git",
                ) as pool:
                    fut_map = {
                        pool.submit(self.terminal_bridge.get_git_summary, c): c
                        for c in unique_open_cwds
                    }
                    for fut, c in fut_map.items():
                        try:
                            git_by_cwd[c] = fut.result()
                        except Exception:
                            git_by_cwd[c] = {
                                "is_git": False,
                                "branch": "",
                                "dirty_files": 0,
                                "staged_files": 0,
                                "untracked_files": 0,
                            }

        unified: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def _make_item(
            *,
            primary_id: str,
            conv_id: str,
            rev: dict[str, Any] | None,
            handle: dict[str, Any] | None,
        ) -> dict[str, Any]:
            return self._compose_session_item(
                primary_id=primary_id,
                conv_id=conv_id,
                rev=rev,
                handle=handle,
                now_sec=now_sec,
                include_git=include_git,
                reg_k2id=reg_k2id,
                cid_to_key=cid_to_key,
                pending_by_cid=pending_by_cid,
                pending_by_root=pending_by_root,
                transcript_paths_map=transcript_paths_map,
                git_by_cwd=git_by_cwd,
            )

        for rev in review_sessions:
            sid = str(rev.get("session_id") or "")
            if not sid or sid in seen_ids:
                continue
            seen_ids.add(sid)
            unified.append(
                _make_item(
                    primary_id=sid,
                    conv_id=sid,
                    rev=rev,
                    handle=handle_by_cid.get(sid),
                )
            )

        # Handles attached to CIDs not returned in rev_data yet
        for cid, h in handle_by_cid.items():
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            rev_single = extra_rev_by_cid.get(cid)
            unified.append(
                _make_item(
                    primary_id=cid,
                    conv_id=cid,
                    rev=rev_single,
                    handle=h,
                )
            )

        # Pure brand-new live terminals with no CID yet
        for h in unpaired_handles:
            skey = str(h.get("session_key") or f"tty:{h.get('tty') or h.get('pid')}")
            if skey in seen_ids:
                continue
            seen_ids.add(skey)
            unified.append(
                _make_item(
                    primary_id=skey,
                    conv_id="",
                    rev=None,
                    handle=h,
                )
            )

        if active_only:
            unified = [
                u
                for u in unified
                if u["is_live"] or u["status"] in ("running", "waiting_approval")
            ]

        q_lo = (query or "").strip().lower()
        if q_lo:
            unified = [
                u
                for u in unified
                if q_lo in (u["title"] or "").lower()
                or q_lo in (u["cwd"] or "").lower()
                or q_lo in (u["session_id"] or "").lower()
                or q_lo in (u["latest_intent"] or "").lower()
                or q_lo in (u["latest_outcome"] or "").lower()
            ]

        rank_map = {
            "waiting_approval": 0,
            "running": 1,
            "idle": 2,
            "error": 3,
            "exited": 4,
        }
        unified.sort(
            key=lambda u: (
                rank_map.get(u["status"], 9),
                0 if u["can_interact"] else 1,
                -int(u["last_active_at"] or 0),
            )
        )
        return unified[: max(1, min(int(limit), 300))]

    def _fast_resolve_target(self, raw: str) -> dict[str, Any] | None:
        """O(1) single-target lookup by UUID or live session_key without 250-session view rebuild."""
        now_sec = int(time.time())
        rev_single = self.collector.get_review_session(raw, force_sync=False)
        live_handles = self.terminal_bridge.discover_live_sessions(
            fetch_tails=False,
            max_lines=45,
        )
        reg_k2id, cid_to_key = self.terminal_bridge._read_feishu_registry()
        key_to_cid_reg = {v: k for k, v in cid_to_key.items() if k and v}

        matched_handle: dict[str, Any] | None = None
        conv_id = ""
        primary_id = ""

        if rev_single is not None:
            conv_id = str(rev_single.get("session_id") or raw)
            primary_id = conv_id
            for h in live_handles:
                skey = str(h.get("session_key") or "")
                h_cid = str(h.get("conversation_id") or "") or key_to_cid_reg.get(skey, "")
                if h_cid == conv_id:
                    matched_handle = dict(h)
                    matched_handle["conversation_id"] = conv_id
                    break
            # Fall back to full CWD disambiguation when an open root session lacks direct CID pairing
            if matched_handle is None and rev_single.get("is_terminal_open") and not rev_single.get("is_subagent"):
                scwd = str(rev_single.get("cwd") or "").rstrip("/")
                if scwd:
                    same_cwd_unpaired = [
                        h
                        for h in live_handles
                        if str(h.get("cwd") or "").rstrip("/") == scwd
                        and not (str(h.get("conversation_id") or "") or key_to_cid_reg.get(str(h.get("session_key") or ""), ""))
                    ]
                    if same_cwd_unpaired:
                        return None
        else:
            for h in live_handles:
                skey = str(h.get("session_key") or f"tty:{h.get('tty') or h.get('pid')}")
                h_cid = str(h.get("conversation_id") or "") or key_to_cid_reg.get(skey, "")
                if raw in (skey, h_cid, str(h.get("iterm_session_id") or ""), str(h.get("tmux_pane") or "")):
                    matched_handle = dict(h)
                    conv_id = h_cid
                    primary_id = h_cid or skey
                    if conv_id:
                        rev_single = self.collector.get_review_session(conv_id, force_sync=False)
                        matched_handle["conversation_id"] = conv_id
                    break
            if matched_handle is None:
                return None

        pending_lock = getattr(self.collector, "_pending_lock", None)
        if pending_lock is not None:
            with pending_lock:
                pending_list = list(getattr(self.collector, "_last_pending_approvals", []))
        else:
            pending_list = list(getattr(self.collector, "_last_pending_approvals", []))
        pending_by_cid: dict[str, dict[str, Any]] = {}
        pending_by_root: dict[str, dict[str, Any]] = {}
        for pa in pending_list:
            if pa.get("conv_id"):
                pending_by_cid.setdefault(str(pa["conv_id"]), pa)
            if pa.get("root_id"):
                pending_by_root.setdefault(str(pa["root_id"]), pa)

        return self._compose_session_item(
            primary_id=primary_id,
            conv_id=conv_id,
            rev=rev_single,
            handle=matched_handle,
            now_sec=now_sec,
            include_git=False,
            reg_k2id=reg_k2id,
            cid_to_key=cid_to_key,
            pending_by_cid=pending_by_cid,
            pending_by_root=pending_by_root,
        )

    def _resolve_target(
        self,
        identifier: str,
        *,
        fetch_tails: bool = True,
        include_git: bool = False,
    ) -> dict[str, Any] | None:
        raw = (identifier or "").strip()
        if not raw:
            return None

        # Strip optional leading # for numeric short IDs (#3 -> 3)
        short_num: int | None = None
        if raw.startswith("#") and raw[1:].isdigit():
            short_num = int(raw[1:])
        elif raw.isdigit():
            short_num = int(raw)

        if not fetch_tails and not include_git and short_num is None:
            fast_item = self._fast_resolve_target(raw)
            if fast_item is not None:
                self._put_cached_target(
                    [raw, fast_item["id"], fast_item["conversation_id"], fast_item["session_key"]],
                    fast_item,
                )
                return fast_item

        items = self._build_session_views(
            limit=250,
            active_only=False,
            include_subagents=True,
            fetch_tails=fetch_tails,
            include_git=include_git,
            force_sync=False,
        )

        found_item: dict[str, Any] | None = None
        for item in items:
            if raw in (item["id"], item["session_id"], item["conversation_id"], item["session_key"]):
                found_item = item
                break
            if short_num is not None and item.get("terminal_short_id") == short_num:
                found_item = item
                break

        if found_item is None and len(raw) >= 6:
            matches = [
                it
                for it in items
                if (it["conversation_id"] or "").startswith(raw) or it["id"].startswith(raw)
            ]
            if len(matches) == 1:
                found_item = matches[0]
            elif len(matches) > 1:
                matches.sort(key=lambda x: (1 if x["is_live"] else 0, x["last_active_at"]), reverse=True)
                found_item = matches[0]

        if found_item is not None:
            self._put_cached_target(
                [raw, found_item["id"], found_item["conversation_id"], found_item["session_key"]],
                found_item,
            )
            return found_item

        # Direct brain transcript fallback if ID exists on disk but wasn't synced yet
        tp, _ = self._resolve_transcript_paths(raw)
        if tp:
            return {
                "id": raw,
                "session_id": raw,
                "conversation_id": raw,
                "short_id": raw[:8],
                "terminal_short_id": None,
                "session_key": "",
                "title": raw[:8],
                "cwd": "",
                "cwd_short": "未绑定工作区",
                "status": "exited",
                "archive_status": "Completed",
                "is_live": False,
                "can_interact": False,
                "can_approve": False,
                "has_transcript": True,
                "is_subagent": False,
                "agent_name": "",
                "provider": "subscription",
                "primary_model": "",
                "models": [],
                "turn_count": 0,
                "started_at": 0,
                "last_active_at": 0,
                "tokens": {"in": 0, "cache": 0, "out": 0, "gross": 0},
                "latest_intent": "",
                "latest_outcome": "",
                "tags": [],
                "pending_approval": None,
                "terminal": {},
                "git": {"is_git": False},
            }
        return None

    @staticmethod
    def _terminal_handle_from_item(item: dict[str, Any]) -> dict[str, Any]:
        term = item.get("terminal") or {}
        return {
            "id": item.get("id") or "",
            "session_key": item.get("session_key") or "",
            "iterm_session_id": term.get("iterm_session_id") or "",
            "tmux_pane": term.get("tmux_pane") or "",
            "tty": term.get("tty") or "",
            "cwd": item.get("cwd") or "",
        }

    def get_sessions(
        self,
        *,
        active_only: bool = False,
        limit: int = 80,
        include_subagents: bool = False,
        query: str = "",
    ) -> dict[str, Any]:
        items = self._build_session_views(
            limit=limit,
            active_only=active_only,
            include_subagents=include_subagents,
            query=query,
            fetch_tails=True,
            force_sync=True,
            min_sync_age_sec=8.0,
        )
        counts = {
            "total": len(items),
            "live": sum(1 for s in items if s["is_live"]),
            "waiting_approval": sum(1 for s in items if s["status"] == "waiting_approval"),
            "running": sum(1 for s in items if s["status"] == "running"),
            "idle": sum(1 for s in items if s["status"] == "idle"),
            "error": sum(1 for s in items if s["status"] == "error"),
        }
        return {
            "ok": True,
            "generated_at": int(time.time()),
            "counts": counts,
            "sessions": items,
        }

    def get_session_detail(self, session_id: str) -> dict[str, Any] | None:
        item = self._resolve_target(session_id, fetch_tails=False, include_git=False)
        if item is None:
            return None
        out = dict(item)
        out["terminal"] = dict(item.get("terminal") or {})
        conv_id = str(out.get("conversation_id") or "")
        cwd = str(out.get("cwd") or "")
        if out.get("is_live") and cwd:
            out["git"] = self.terminal_bridge.get_git_summary(cwd)

        tail_text = ""
        if out.get("can_interact"):
            ok_t, raw_tail = self.terminal_bridge.fetch_tail(
                self._terminal_handle_from_item(out),
                max_lines=45,
            )
            if ok_t:
                tail_text = raw_tail
                if raw_tail:
                    screen_st, snip, ahint = classify_terminal_screen(
                        raw_tail,
                        out.get("pending_approval"),
                    )
                    out["terminal"]["screen_status"] = screen_st
                    out["terminal"]["screen_snippet"] = snip
                    out["terminal"]["tail_hash"] = tail_digest(raw_tail)
                    if screen_st == "waiting_approval":
                        out["status"] = "waiting_approval"
                        out["can_approve"] = bool(out.get("can_interact"))
                        if out.get("pending_approval") is None:
                            out["pending_approval"] = {
                                "conv_id": conv_id or out["id"],
                                "root_id": conv_id or out["id"],
                                "tool_name": ahint or "Terminal Confirmation",
                                "step_idx": 0,
                                "surfaced_at": int(time.time()),
                                "source": "terminal_screen",
                            }
                    elif screen_st == "running" and out.get("status") != "waiting_approval":
                        out["status"] = "running"

        tp_path, full_path = self._resolve_transcript_paths(conv_id) if conv_id else ("", "")
        latest_turn = None
        total_turns = int(out.get("turn_count") or 0)
        if tp_path:
            parsed = parse_mobile_transcript_turns(
                tp_path,
                full_path,
                workspace_cwd=cwd,
                is_session_running=(out.get("status") in ("running", "waiting_approval")),
                from_turn=0,
                limit=1,
                order="desc",
                include_thinking=True,
                include_steps=True,
            )
            total_turns = parsed["total_turns"]
            if parsed["turns"]:
                latest_turn = parsed["turns"][0]
                if out.get("pending_approval") and latest_turn is not None:
                    latest_turn["pending_approval"] = out["pending_approval"]

        out["turn_count"] = max(total_turns, int(out.get("turn_count") or 0))
        out["latest_turn"] = latest_turn
        out["terminal_tail"] = tail_text
        return {"ok": True, "session": out}

    def get_session_turns(
        self,
        session_id: str,
        *,
        from_turn: int = 0,
        limit: int = 30,
        order: str = "asc",
        include_thinking: bool = False,
        include_steps: bool = True,
    ) -> dict[str, Any] | None:
        item = self._resolve_target(session_id, fetch_tails=False)
        if item is None:
            return None
        conv_id = str(item.get("conversation_id") or "")
        tp_path, full_path = self._resolve_transcript_paths(conv_id) if conv_id else ("", "")
        if not tp_path:
            return {
                "ok": True,
                "session_id": item["id"],
                "conversation_id": conv_id,
                "status": item["status"],
                "total_turns": 0,
                "from_turn": from_turn,
                "limit": limit,
                "order": "desc" if (order or "").lower() == "desc" else "asc",
                "has_more": False,
                "turns": [],
            }

        parsed = parse_mobile_transcript_turns(
            tp_path,
            full_path,
            workspace_cwd=str(item.get("cwd") or ""),
            is_session_running=(item.get("status") in ("running", "waiting_approval")),
            from_turn=from_turn,
            limit=limit,
            order=order,
            include_thinking=include_thinking,
            include_steps=include_steps,
        )
        turns = parsed["turns"]
        pa = item.get("pending_approval")
        if pa and turns:
            step_idx = int(pa.get("step_idx") or 0)
            matched = False
            for t in turns:
                s0 = int(t.get("start_step_index") or 0)
                s1 = int(t.get("end_step_index") or 0)
                if (s0 or s1) and s0 <= step_idx <= s1:
                    t["pending_approval"] = pa
                    matched = True
            if not matched:
                if turns[-1]["turn_index"] == parsed["total_turns"]:
                    turns[-1]["pending_approval"] = pa
                elif turns[0]["turn_index"] == parsed["total_turns"]:
                    turns[0]["pending_approval"] = pa

        return {
            "ok": True,
            "session_id": item["id"],
            "conversation_id": conv_id,
            "status": item["status"],
            "total_turns": parsed["total_turns"],
            "from_turn": from_turn,
            "limit": limit,
            "order": "desc" if (order or "").lower() == "desc" else "asc",
            "has_more": parsed["has_more"],
            "turns": turns,
        }

    def get_terminal_snapshot(
        self,
        session_id: str,
        *,
        max_lines: int = 80,
    ) -> dict[str, Any]:
        from_cache = False
        item = self._get_cached_target(session_id)
        if item is not None:
            from_cache = True
        else:
            item = self._resolve_target(session_id, fetch_tails=False, include_git=False)
        if item is None:
            return {"ok": False, "status_code": 404, "error": "session_not_found"}
        if not item.get("can_interact") and from_cache:
            self._invalidate_handle_cache(session_id)
            from_cache = False
            item = self._resolve_target(session_id, fetch_tails=False, include_git=False)
            if item is None:
                return {"ok": False, "status_code": 404, "error": "session_not_found"}
        if not item.get("can_interact"):
            return {
                "ok": False,
                "status_code": 409,
                "error": "terminal_not_live",
                "message": "该会话当前未关联运行中的 iTerm2 或 tmux 终端",
            }
        handle = self._terminal_handle_from_item(item)
        ok_t, tail_txt = self.terminal_bridge.fetch_tail(handle, max_lines=max_lines)
        if not ok_t and from_cache:
            self._invalidate_handle_cache(session_id)
            item = self._resolve_target(session_id, fetch_tails=False, include_git=False)
            if item is None:
                return {"ok": False, "status_code": 404, "error": "session_not_found"}
            if not item.get("can_interact"):
                return {
                    "ok": False,
                    "status_code": 409,
                    "error": "terminal_not_live",
                    "message": "该会话当前未关联运行中的 iTerm2 或 tmux 终端",
                }
            new_handle = self._terminal_handle_from_item(item)
            if new_handle != handle:
                ok_t, tail_txt = self.terminal_bridge.fetch_tail(new_handle, max_lines=max_lines)
        if not ok_t:
            self._invalidate_handle_cache(session_id)
            return {
                "ok": False,
                "status_code": 502,
                "error": "terminal_capture_failed",
                "message": tail_txt,
            }
        screen_st, snippet, ahint = classify_terminal_screen(tail_txt, item.get("pending_approval"))
        kind, has_opt2 = detect_approval_prompt_kind(tail_txt)
        return {
            "ok": True,
            "session_id": item["id"],
            "session_key": item["session_key"],
            "screen_status": screen_st,
            "screen_snippet": snippet,
            "approval_hint": ahint,
            "approval_kind": kind,
            "has_allow_always_option": has_opt2,
            "tail": tail_txt,
            "tail_hash": tail_digest(tail_txt),
            "updated_at": int(time.time()),
        }

    def get_git_diff(
        self,
        session_id: str,
        *,
        file_path: str = "",
        staged: bool = False,
    ) -> dict[str, Any]:
        item = self._resolve_target(session_id, fetch_tails=False)
        if item is None:
            return {"ok": False, "status_code": 404, "error": "session_not_found"}
        cwd = str(item.get("cwd") or "").strip()
        if not cwd:
            return {
                "ok": False,
                "status_code": 400,
                "error": "missing_workspace_cwd",
                "message": "该会话没有绑定的本地工作区路径",
            }
        res = self.terminal_bridge.get_git_diff(cwd, file_path=file_path, staged=staged)
        if not res.get("ok"):
            err = str(res.get("error") or "git_error")
            code = 400 if err in ("invalid_cwd", "not_git_repo") else 500
            return {**res, "status_code": code, "session_id": item["id"]}
        return {**res, "status_code": 200, "session_id": item["id"]}

    def send_message(
        self,
        session_id: str,
        *,
        text: str,
        plan_first: bool = False,
    ) -> dict[str, Any]:
        item = self._resolve_target(session_id, fetch_tails=False)
        if item is None:
            return {"ok": False, "status_code": 404, "error": "session_not_found"}
        if not item.get("can_interact"):
            return {
                "ok": False,
                "status_code": 409,
                "error": "terminal_not_live",
                "message": "会话未运行于可注入的 iTerm2 或 tmux 终端中，无法发送指令",
            }
        handle = self._terminal_handle_from_item(item)
        ok, detail, sent_payload = self.terminal_bridge.send_text(
            handle,
            text,
            plan_first=plan_first,
        )
        if not ok:
            self._invalidate_handle_cache(item["id"])
            return {
                "ok": False,
                "status_code": 400 if "空" in detail else 502,
                "error": "send_failed",
                "message": detail,
                "session_id": item["id"],
            }
        self.poke(item["id"])
        return {
            "ok": True,
            "status_code": 200,
            "session_id": item["id"],
            "session_key": item["session_key"],
            "transport": detail,
            "sent_text": redact_secret_text(sent_payload),
            "sent_at": int(time.time()),
        }

    def approve(
        self,
        session_id: str,
        *,
        decision: str = "allow",
        force_y: bool = False,
        force_n: bool = False,
    ) -> dict[str, Any]:
        item = self._resolve_target(session_id, fetch_tails=False)
        if item is None:
            return {"ok": False, "status_code": 404, "error": "session_not_found"}
        if not item.get("can_interact"):
            return {
                "ok": False,
                "status_code": 409,
                "error": "terminal_not_live",
                "message": "会话未运行于可控制的 iTerm2 或 tmux 终端中",
            }
        handle = self._terminal_handle_from_item(item)
        ok, detail = self.terminal_bridge.send_approval(
            handle,
            decision=decision,
            force_y=force_y,
            force_n=force_n,
        )
        if not ok:
            self._invalidate_handle_cache(item["id"])
            return {
                "ok": False,
                "status_code": 400 if "无效" in detail else 502,
                "error": "approval_failed",
                "message": detail,
                "session_id": item["id"],
            }
        self.poke(item["id"])
        return {
            "ok": True,
            "status_code": 200,
            "session_id": item["id"],
            "decision": (decision or "allow").strip().lower(),
            "transport": detail,
            "acted_at": int(time.time()),
        }

    def interrupt(
        self,
        session_id: str,
        *,
        signal_name: str = "esc",
    ) -> dict[str, Any]:
        item = self._resolve_target(session_id, fetch_tails=False)
        if item is None:
            return {"ok": False, "status_code": 404, "error": "session_not_found"}
        if not item.get("can_interact"):
            return {
                "ok": False,
                "status_code": 409,
                "error": "terminal_not_live",
                "message": "会话未运行于可控制的 iTerm2 或 tmux 终端中",
            }
        handle = self._terminal_handle_from_item(item)
        ok, detail = self.terminal_bridge.send_interrupt(handle, signal_name=signal_name)
        if not ok:
            self._invalidate_handle_cache(item["id"])
            return {
                "ok": False,
                "status_code": 400 if "无效" in detail else 502,
                "error": "interrupt_failed",
                "message": detail,
                "session_id": item["id"],
            }
        self.poke(item["id"])
        return {
            "ok": True,
            "status_code": 200,
            "session_id": item["id"],
            "signal": signal_name,
            "transport": detail,
            "acted_at": int(time.time()),
        }

    # ------------------------------------------------------------------
    # Phase 2: Fleet overview, compact payloads, controls & WS fleet.*
    # ------------------------------------------------------------------

    @staticmethod
    def _compact_pending_approvals(raw_pending: Any, *, limit: int = 50) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pa in (raw_pending or [])[:limit]:
            if not isinstance(pa, dict):
                continue
            out.append(
                _redact_mobile_value(
                    {
                        "key": str(pa.get("key") or ""),
                        "conv_id": str(pa.get("conv_id") or ""),
                        "root_id": str(pa.get("root_id") or ""),
                        "short_id": str(pa.get("short_id") or ""),
                        "is_subagent": bool(pa.get("is_subagent", False)),
                        "agent_name": str(pa.get("agent_name") or ""),
                        "title": str(pa.get("title") or ""),
                        "cwd": str(pa.get("cwd") or ""),
                        "workspace_short": str(pa.get("workspace_short") or ""),
                        "provider": str(pa.get("provider") or "subscription"),
                        "surface": str(pa.get("surface") or "cli"),
                        "tool_name": str(pa.get("tool_name") or "Tool"),
                        "step_idx": int(pa.get("step_idx") or 0),
                        "surfaced_at": int(pa.get("surfaced_at") or 0),
                        "wait_sec": int(pa.get("wait_sec") or 0),
                        "is_terminal_open": bool(pa.get("is_terminal_open", False)),
                    }
                )
            )
        return out

    @staticmethod
    def _compact_remote_control(rc_raw: dict[str, Any] | None) -> dict[str, Any]:
        rc = rc_raw if isinstance(rc_raw, dict) else {}
        return _redact_mobile_value(
            {
                "installed": bool(rc.get("installed", False)),
                "status": str(rc.get("status") or ("running" if rc.get("running") else "stopped")),
                "running": bool(rc.get("running", False)),
                "state_label": str(rc.get("state_label") or ""),
                "cloud_connected": rc.get("cloud_connected"),
                "cloud_state": str(rc.get("cloud_state") or ""),
                "cloud_reason": str(rc.get("cloud_reason") or ""),
                "last_disconnect_at": str(rc.get("last_disconnect_at") or ""),
                "outbound_conns": rc.get("outbound_conns"),
                "listen_ports": list(rc.get("listen_ports") or []),
                "pid": rc.get("pid"),
                "uptime_sec": int(rc.get("uptime_sec") or 0),
                "rss_mib": rc.get("rss_mib"),
                "launchd_loaded": bool(rc.get("launchd_loaded", False)),
                "instance_name": str(rc.get("instance_name") or ""),
                "portal_url": str(rc.get("portal_url") or ""),
                "checked_at": int(rc.get("checked_at") or 0),
                "error": str(rc.get("error") or ""),
                "auto_reconnect": dict(rc.get("auto_reconnect") or {}),
            }
        )

    @staticmethod
    def _compact_feishu_bridge(fb_raw: dict[str, Any] | None) -> dict[str, Any]:
        fb = fb_raw if isinstance(fb_raw, dict) else {}
        return _redact_mobile_value(
            {
                "installed": bool(fb.get("installed", False)),
                "status": str(fb.get("status") or ("running" if fb.get("running") else "stopped")),
                "running": bool(fb.get("running", False)),
                "state_label": str(fb.get("state_label") or ""),
                "pid": fb.get("pid"),
                "uptime_sec": int(fb.get("uptime_sec") or 0),
                "rss_mib": fb.get("rss_mib"),
                "launchd_loaded": bool(fb.get("launchd_loaded", False)),
                "ws_connected": fb.get("ws_connected"),
                "ws_endpoint": str(fb.get("ws_endpoint") or ""),
                "conn_id": str(fb.get("conn_id") or ""),
                "ws_connected_at": str(fb.get("ws_connected_at") or ""),
                "stay_awake": bool(fb.get("stay_awake", False)),
                "caffeinate_pid": fb.get("caffeinate_pid"),
                "config": dict(fb.get("config") or {}),
                "sessions": dict(fb.get("sessions") or {}),
                "checked_at": int(fb.get("checked_at") or 0),
                "error": str(fb.get("error") or ""),
            }
        )

    @staticmethod
    def _compact_colab_payload(
        colab_raw: dict[str, Any] | None,
        *,
        jobs_limit: int = 20,
    ) -> dict[str, Any]:
        c = colab_raw if isinstance(colab_raw, dict) else {}
        ccu_raw = c.get("ccu") if isinstance(c.get("ccu"), dict) else {}
        ccu_out = {
            k: v
            for k, v in ccu_raw.items()
            if k not in ("timeline", "by_thread")
        }
        def _is_task_warn(task: dict[str, Any]) -> bool:
            return task.get("sync") in ("error", "retry") or task.get("phase") in ("failed", "stale", "lost")

        def _compact_gpu_tasks(raw_tasks: Any, limit: int = 32) -> tuple[list[dict[str, Any]], int, bool, int]:
            valid = [dict(t) for t in (raw_tasks or []) if isinstance(t, dict)]
            total = len(valid)
            warn_cnt = sum(1 for t in valid if _is_task_warn(t))
            if total <= limit:
                return valid, total, False, warn_cnt
            chosen_idx: list[int] = [0]
            for idx_t in range(1, total):
                if len(chosen_idx) >= limit:
                    break
                if _is_task_warn(valid[idx_t]):
                    chosen_idx.append(idx_t)
            if len(chosen_idx) < limit:
                chosen_set = set(chosen_idx)
                for idx_t in range(1, total):
                    if len(chosen_idx) >= limit:
                        break
                    if idx_t not in chosen_set:
                        chosen_idx.append(idx_t)
            chosen_idx.sort()
            return [valid[i] for i in chosen_idx], total, True, warn_cnt

        vms_out: list[dict[str, Any]] = []
        for v in c.get("active_vms") or []:
            if not isinstance(v, dict):
                continue
            v_tasks, v_tasks_total, v_tasks_trunc, v_tasks_warn = _compact_gpu_tasks(v.get("tasks"), 32)
            vms_out.append(
                {
                    "name": v.get("name") or "",
                    "is_orphan": bool(v.get("is_orphan", False)),
                    "endpoint": v.get("endpoint") or "",
                    "accelerator": v.get("accelerator") or "",
                    "variant": v.get("variant") or "",
                    "shape": v.get("shape") or "",
                    "region": v.get("region") or "",
                    "kernel_state": v.get("kernel_state") or "",
                    "kernel_connections": int(v.get("kernel_connections") or 0),
                    "keepalive_count": int(v.get("keepalive_count") or 0),
                    "colab_run_phase": v.get("colab_run_phase") or "",
                    "bootstrapping": bool(v.get("bootstrapping", False)),
                    "warm_hold": bool(v.get("warm_hold", False)),
                    "warm_hold_error": v.get("warm_hold_error") or "",
                    "reused_warm": bool(v.get("reused_warm", False)),
                    "uptime_sec": int(v.get("uptime_sec") or 0),
                    "est_ccu_per_hr": float(v.get("est_ccu_per_hr") or 0.0),
                    "est_ccu_burned": float(v.get("est_ccu_burned") or 0.0),
                    "gpu_name": v.get("gpu_name") or "",
                    "gpu_util_pct": v.get("gpu_util_pct"),
                    "vram_used_mib": v.get("vram_used_mib"),
                    "vram_total_mib": v.get("vram_total_mib"),
                    "temp_c": v.get("temp_c"),
                    "power_w": v.get("power_w"),
                    "drive_mounted": v.get("drive_mounted"),
                    "stage": v.get("stage") or "",
                    "thread_id": v.get("thread_id") or "",
                    "thread_title": v.get("thread_title") or "",
                    "thread_provider": v.get("thread_provider") or "",
                    "colab_run": v.get("colab_run"),
                    "tasks": v_tasks,
                    "tasks_total_count": v_tasks_total,
                    "tasks_truncated": v_tasks_trunc,
                    "tasks_warn_count": v_tasks_warn,
                    "stages": v.get("stages") or [],
                }
            )
        jobs_raw = list(c.get("agent_jobs") or [])
        jobs_lim = max(1, min(int(jobs_limit), 100))
        jobs_out: list[dict[str, Any]] = []
        for j in jobs_raw[:jobs_lim]:
            if not isinstance(j, dict):
                continue
            j_copy = dict(j)
            j_copy.pop("tail_lines", None)
            j_copy.pop("cmd", None)
            if "tasks" in j_copy:
                j_tasks, j_tasks_total, j_tasks_trunc, j_tasks_warn = _compact_gpu_tasks(j_copy.get("tasks"), 32)
                j_copy["tasks"] = j_tasks
                j_copy["tasks_total_count"] = j_tasks_total
                j_copy["tasks_truncated"] = j_tasks_trunc
                j_copy["tasks_warn_count"] = j_tasks_warn
            jobs_out.append(j_copy)
        return _redact_mobile_value(
            {
                "installed": bool(c.get("installed", False)),
                "cloud_available": bool(c.get("cloud_available", False)),
                "fetching": bool(c.get("fetching", False)),
                "fetched_at": c.get("fetched_at"),
                "error": str(c.get("error") or ""),
                "us_tunnel_online": bool(c.get("us_tunnel_online", False)),
                "ccu": ccu_out,
                "fleet": dict(c.get("fleet") or {}),
                "active_vms": vms_out,
                "agent_jobs": jobs_out,
                "agent_jobs_total_count": int(c.get("agent_jobs_total_count") or len(jobs_raw)),
                "history_total_count": int(c.get("history_total_count") or 0),
            }
        )

    @staticmethod
    def _compact_quota_payload(quota_raw: dict[str, Any] | None) -> dict[str, Any]:
        q = quota_raw if isinstance(quota_raw, dict) else {}
        groups_out: list[dict[str, Any]] = []
        for g in q.get("groups") or []:
            if not isinstance(g, dict):
                continue
            buckets_out: list[dict[str, Any]] = []
            for b in g.get("buckets") or []:
                if not isinstance(b, dict):
                    continue
                est_raw = b.get("estimate")
                est_out = None
                if isinstance(est_raw, dict):
                    est_out = {
                        "pool": est_raw.get("pool"),
                        "window": est_raw.get("window"),
                        "status": est_raw.get("status"),
                        "used_fraction": est_raw.get("used_fraction"),
                        "remaining_fraction": est_raw.get("remaining_fraction"),
                        "reset_epoch": est_raw.get("reset_epoch"),
                        "used": est_raw.get("used"),
                        "total": est_raw.get("total"),
                        "remaining": est_raw.get("remaining"),
                    }
                buckets_out.append(
                    {
                        "window": b.get("window") or "",
                        "remaining_fraction": b.get("remaining_fraction"),
                        "reset_time": b.get("reset_time") or "",
                        "estimate": est_out,
                    }
                )
            groups_out.append(
                {
                    "name": g.get("name") or "",
                    "pool": g.get("pool") or "",
                    "buckets": buckets_out,
                }
            )
        return _redact_mobile_value(
            {
                "available": bool(q.get("available", False)),
                "fetched_at": q.get("fetched_at"),
                "fetching": bool(q.get("fetching", False)),
                "error": str(q.get("error") or ""),
                "groups": groups_out,
                "capacity_summary": dict(q.get("capacity_summary") or {}),
            }
        )

    @staticmethod
    def _compact_external_session(t: dict[str, Any], *, provider: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": str(t.get("id") or ""),
            "short_id": str(t.get("short_id") or ""),
            "title": str(t.get("title") or ""),
            "workspace_short": str(t.get("workspace_short") or ""),
            "workspace_path": str(t.get("workspace_path") or ""),
            "is_active": bool(t.get("is_active", False)),
            "first_active_epoch": int(t.get("first_active_epoch") or 0),
            "last_active_epoch": int(t.get("last_active_epoch") or 0),
            "current_context_tokens": int(t.get("current_context_tokens") or 0),
            "peak_context_tokens": int(t.get("peak_context_tokens") or 0),
            "burn_rate_per_min": float(t.get("burn_rate_per_min") or 0.0),
            "subagent_count": int(t.get("subagent_count") or 0),
            "cache_hit_rate": float(t.get("cache_hit_rate") or 0.0),
            "win": dict(t.get("win") or {}),
            "all": dict(t.get("all") or {}),
            "models": list((t.get("models") or [])[:4]),
        }
        if provider == "codex":
            out["model_provider"] = str(t.get("model_provider") or "")
            out["archived"] = bool(t.get("archived", False))
            out["resume_cmd"] = str(t.get("resume_cmd") or "")
        else:
            out["provider"] = str(t.get("provider") or "deepseek-account")
        return _redact_mobile_value(out)

    def get_overview(
        self,
        *,
        window: str = "5h",
        stats_payload: dict[str, Any] | None = None,
        jobs_limit: int = 20,
        external_limit: int = 20,
    ) -> dict[str, Any]:
        win_key = window if window in ("1h", "5h", "24h", "7d", "all") else "5h"
        ext_lim = max(1, min(int(external_limit), 100))
        stats = (
            stats_payload
            if stats_payload is not None
            else self.collector.collect(window=win_key, refresh_quota=False, blocking_quota=False)
        )
        summary = dict(stats.get("summary") or {})
        vertex = stats.get("vertex") or {}
        aistudio = stats.get("aistudio") or {}
        codex = stats.get("codex") or {}
        deepseek = stats.get("deepseek") or {}
        cdx_threads = [t for t in (codex.get("threads") or []) if isinstance(t, dict)]
        dsh_threads = [t for t in (deepseek.get("threads") or []) if isinstance(t, dict)]

        sub_summary = {
            k: summary.get(k)
            for k in (
                "root_thread_count",
                "active_terminal_count",
                "total_subagent_runs",
                "active_context_sum",
                "max_active_context",
                "in_tokens",
                "cache_tokens",
                "out_tokens",
                "gross_tokens",
                "billable_tokens",
                "weighted_tokens",
                "est_cost_usd",
                "all_est_cost_usd",
                "calls",
                "all_calls",
                "cache_hit_rate",
                "usd_to_hkd",
            )
            if k in summary
        }

        projects_out: list[dict[str, Any]] = []
        for p in (stats.get("projects") or [])[:30]:
            if not isinstance(p, dict):
                continue
            projects_out.append(
                _redact_mobile_value(
                    {
                        "key": p.get("workspace_key") or p.get("key") or "",
                        "name": p.get("workspace_short") or p.get("name") or "",
                        "path": p.get("workspace_path") or p.get("path") or "",
                        "providers": list(p.get("providers") or []),
                        "is_active": bool(p.get("is_active", False)),
                        "colab_active_gpus": int(p.get("colab_active_gpus") or 0),
                        "colab_win_ccu": float(p.get("colab_win_ccu") or 0.0),
                        "combined_weighted": float(p.get("combined_weighted") or 0.0),
                        "combined_calls": int(p.get("combined_calls") or 0),
                        "token_share": float(p.get("token_share") or 0.0),
                        "ccu_share": float(p.get("ccu_share") or 0.0),
                        "sub_cost_usd": float(p.get("sub_cost_usd") or 0.0),
                        "vtx_cost_usd": float(p.get("vtx_cost_usd") or 0.0),
                        "ais_cost_usd": float(p.get("ais_cost_usd") or 0.0),
                        "cdx_cost_usd": float(p.get("cdx_cost_usd") or 0.0),
                        "dsh_cost_usd": float(p.get("dsh_cost_usd") or 0.0),
                        "dsh_cost_cny": float(p.get("dsh_cost_cny") or 0.0),
                        "last_active_epoch": int(p.get("last_active_epoch") or 0),
                    }
                )
            )

        return {
            "ok": True,
            "protocol_version": 1,
            "capabilities": list(MOBILE_CAPABILITIES),
            "generated_at": int(stats.get("generated_at") or time.time()),
            "window": str(stats.get("window") or win_key),
            "summary": _redact_mobile_value(summary),
            "pending_approvals": self._compact_pending_approvals(stats.get("pending_approvals")),
            "away_mode": _redact_mobile_value(dict(stats.get("away_mode") or {})),
            "remote_control": self._compact_remote_control(stats.get("remote_control")),
            "feishu_bridge": self._compact_feishu_bridge(stats.get("feishu_bridge")),
            "colab": self._compact_colab_payload(stats.get("colab"), jobs_limit=jobs_limit),
            "quota": self._compact_quota_payload(stats.get("quota")),
            "channels": {
                "subscription": _redact_mobile_value(sub_summary),
                "vertex": {"summary": _redact_mobile_value(dict(vertex.get("summary") or {}))},
                "aistudio": {
                    "summary": _redact_mobile_value(dict(aistudio.get("summary") or {})),
                    "config": {
                        "status": str(((aistudio.get("config") or {}).get("status")) or "standby"),
                    },
                },
                "codex": {
                    "available": bool(codex.get("available", False)),
                    "model_provider": redact_all_text(str(codex.get("model_provider") or "")),
                    "default_model": redact_all_text(str(codex.get("default_model") or "")),
                    "ps_running_processes": int(codex.get("ps_running_processes") or 0),
                    "quota": _redact_mobile_value(dict(codex.get("quota") or {})),
                    "summary": _redact_mobile_value(dict(codex.get("summary") or {})),
                    "sessions": [
                        self._compact_external_session(t, provider="codex")
                        for t in cdx_threads[:ext_lim]
                    ],
                    "sessions_total_count": len(cdx_threads),
                },
                "deepseek": {
                    "available": bool(deepseek.get("available", False)),
                    "is_peak_now": bool(deepseek.get("is_peak_now", False)),
                    "summary": _redact_mobile_value(dict(deepseek.get("summary") or {})),
                    "sessions": [
                        self._compact_external_session(t, provider="deepseek")
                        for t in dsh_threads[:ext_lim]
                    ],
                    "sessions_total_count": len(dsh_threads),
                },
            },
            "projects": projects_out,
        }

    def build_fleet_delta(
        self,
        *,
        overview: dict[str, Any] | None = None,
        use_cached_colab: bool = False,
        jobs_limit: int = 20,
    ) -> tuple[str, dict[str, Any]]:
        now_sec = int(time.time())
        if overview is not None:
            payload = {
                "generated_at": int(overview.get("generated_at") or now_sec),
                "away_mode": overview.get("away_mode") or {},
                "remote_control": overview.get("remote_control") or {},
                "feishu_bridge": overview.get("feishu_bridge") or {},
                "pending_approvals": overview.get("pending_approvals") or [],
                "colab": overview.get("colab") or {},
            }
        else:
            pending_lock = getattr(self.collector, "_pending_lock", None)
            if pending_lock is not None:
                with pending_lock:
                    raw_pending = list(getattr(self.collector, "_last_pending_approvals", []))
            else:
                raw_pending = list(getattr(self.collector, "_last_pending_approvals", []))
            rc_raw = self.collector.get_remote_control_status(force_refresh=False)
            fb_raw = self.collector.get_feishu_bridge_status(force_refresh=False)
            if hasattr(self.collector, "away_mode_manager"):
                away_raw = self.collector.away_mode_manager.get_snapshot(
                    rc_info=rc_raw,
                    fb_info=fb_raw,
                    pending_count=len(raw_pending),
                    now_sec=now_sec,
                )
            else:
                away_raw = self.collector.get_away_mode_status(force_refresh=False)

            colab_raw: dict[str, Any] | None = None
            cm = getattr(self.collector, "colab_monitor", None)
            if cm is not None:
                if use_cached_colab and hasattr(cm, "get_cached_snapshot"):
                    colab_raw = cm.get_cached_snapshot()
                if colab_raw is None and hasattr(cm, "collect"):
                    try:
                        colab_raw = cm.collect(
                            threads=[],
                            find_root_fn=None,
                            window_seconds=5 * 3600,
                            now_sec=now_sec,
                            refresh_cloud=False,
                            blocking_cloud=False,
                        )
                    except Exception:
                        colab_raw = None

            payload = {
                "generated_at": now_sec,
                "away_mode": _redact_mobile_value(dict(away_raw or {})),
                "remote_control": self._compact_remote_control(rc_raw),
                "feishu_bridge": self._compact_feishu_bridge(fb_raw),
                "pending_approvals": self._compact_pending_approvals(raw_pending),
                "colab": self._compact_colab_payload(colab_raw, jobs_limit=jobs_limit),
            }

        sig_obj = _strip_volatile_fleet_fields(payload)
        sig = json.dumps(sig_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return sig, payload

    def broadcast_fleet_update(
        self,
        *,
        force: bool = False,
        use_cached_colab: bool = False,
    ) -> bool:
        if not any(c.fleet_stream for c in self.ws_hub.snapshot_clients()):
            return False
        sig, fleet_payload = self.build_fleet_delta(use_cached_colab=use_cached_colab)
        with self._fleet_lock:
            changed = (sig != self._last_fleet_sig)
            if not changed and not force:
                return False
            self._last_fleet_sig = sig
        self.ws_hub.broadcast_json(
            {
                "type": "fleet.update",
                "ts": time.time(),
                **fleet_payload,
            },
            predicate=lambda cli: cli.fleet_stream,
        )
        return True

    def add_control_change_hook(self, fn: Any) -> None:
        if not callable(fn):
            return
        with self._fleet_lock:
            self._control_change_hooks.append(fn)

    def execute_fleet_action(
        self,
        *,
        target: str,
        action: str = "",
        params: dict[str, Any] | None = None,
        notify_hooks: bool = True,
    ) -> dict[str, Any]:
        tgt = (target or "").strip().lower().replace("-", "_")
        act = (action or "").strip().lower()
        p = params if isinstance(params, dict) else {}

        res: dict[str, Any]
        status_code = 200

        if tgt == "away_mode":
            cfg_keys = (
                "strong_approval_notify",
                "approval_repeat_sec",
                "approval_max_repeats",
                "auto_heal_remote",
                "auto_heal_feishu",
            )
            if not act and any(k in p for k in cfg_keys):
                act = "config"
            if act in ("config", "set_config"):
                res = self.collector.update_away_mode_config(p)
                status_code = 200 if res.get("ok", True) else 400
            elif act in ("enter", "exit", "toggle", "check"):
                suppress_notify = bool(p.get("suppress_feishu_notify", False))
                res = self.collector.toggle_away_mode(
                    act,
                    suppress_feishu_notify=suppress_notify,
                )
                status_code = 200 if res.get("ok") else 400
            else:
                return {
                    "ok": False,
                    "status_code": 400,
                    "error": "invalid_action",
                    "target": tgt,
                    "action": act,
                    "message": "away_mode action must be one of enter, exit, toggle, check, config",
                }

        elif tgt == "remote_control":
            if not act and (
                "auto_reconnect_enabled" in p
                or "feishu_notify_enabled" in p
                or "reset_breaker" in p
            ):
                act = "set_auto_reconnect"
            valid_rc = (
                "start",
                "stop",
                "connect",
                "disconnect",
                "restart",
                "reconnect",
                "set_auto_reconnect",
                "config",
                "reset_breaker",
            )
            if act not in valid_rc:
                return {
                    "ok": False,
                    "status_code": 400,
                    "error": "invalid_action",
                    "target": tgt,
                    "action": act,
                    "message": "remote_control action must be one of connect, disconnect, start, stop, restart, reconnect, set_auto_reconnect, reset_breaker",
                }
            if act in ("set_auto_reconnect", "config"):
                ar_val = p.get("auto_reconnect_enabled")
                fn_val = p.get("feishu_notify_enabled")
                res = self.collector.update_remote_control_config(
                    auto_reconnect_enabled=bool(ar_val) if ar_val is not None else None,
                    feishu_notify_enabled=bool(fn_val) if fn_val is not None else None,
                    reset_breaker=bool(p.get("reset_breaker", False)),
                )
                status_code = 200 if res.get("ok", True) else 400
            elif act == "reset_breaker":
                reconnect_now = bool(p.get("reconnect", True))
                has_session = "session" in p
                inst_name = str(p.get("name") or "").strip()
                has_name = bool(inst_name)
                res = self.collector.reset_remote_control_breaker(
                    reconnect_now=reconnect_now,
                    session=bool(p.get("session", False)) if has_session else None,
                    name=inst_name if has_name else None,
                )
                if res.get("ok"):
                    status_code = 200
                elif res.get("error") in ("invalid_action", "invalid_name"):
                    status_code = 400
                else:
                    status_code = 500
            else:
                session_flag = bool(p.get("session", False))
                inst_name = str(p.get("name") or "").strip()
                if act == "connect":
                    has_session = "session" in p
                    has_name = bool(inst_name)
                    res = self.collector.connect_remote_control(
                        session=session_flag if has_session else None,
                        name=inst_name if has_name else None,
                    )
                elif act in ("restart", "reconnect"):
                    res = self.collector.reconnect_remote_control(session=session_flag, name=inst_name)
                elif act == "disconnect":
                    res = self.collector.toggle_remote_control("stop", session=False, name="")
                else:
                    res = self.collector.toggle_remote_control(act, session=session_flag, name=inst_name)
                if res.get("ok"):
                    status_code = 200
                elif res.get("error") in ("invalid_action", "invalid_name"):
                    status_code = 400
                else:
                    status_code = 500

        elif tgt == "feishu_bridge":
            if act not in ("start", "stop", "restart", "stayawake_on", "stayawake_off"):
                return {
                    "ok": False,
                    "status_code": 400,
                    "error": "invalid_action",
                    "target": tgt,
                    "action": act,
                    "message": "feishu_bridge action must be one of start, stop, restart, stayawake_on, stayawake_off",
                }
            res = self.collector.toggle_feishu_bridge(act)
            if res.get("ok"):
                status_code = 200
            elif res.get("error") == "invalid_action":
                status_code = 400
            else:
                status_code = 500
        else:
            return {
                "ok": False,
                "status_code": 400,
                "error": "invalid_target",
                "target": tgt,
                "action": act,
                "message": "target must be one of away_mode, remote_control, feishu_bridge",
            }

        out = dict(res or {})
        if isinstance(out.get("remote_control"), dict):
            out["remote_control"] = self._compact_remote_control(out["remote_control"])
        if isinstance(out.get("feishu_bridge"), dict):
            out["feishu_bridge"] = self._compact_feishu_bridge(out["feishu_bridge"])
        out = _redact_mobile_value(out)
        out["target"] = tgt
        out["action"] = act
        out["acted_at"] = int(time.time())
        out["status_code"] = status_code
        if out.get("ok"):
            self.broadcast_fleet_update(force=True, use_cached_colab=True)
            if notify_hooks:
                with self._fleet_lock:
                    hooks = list(self._control_change_hooks)
                for hk in hooks:
                    try:
                        hk(tgt, act)
                    except Exception:
                        pass
        return out

    # ------------------------------------------------------------------
    # WebSocket lifecycle & kqueue real-time transcript streaming
    # ------------------------------------------------------------------

    def handle_ws_connect(self, client: MobileWebSocketClient) -> None:
        self.start()
        client.send_json(
            {
                "type": "hello",
                "protocol_version": 1,
                "capabilities": list(MOBILE_CAPABILITIES),
                "server_time": int(time.time()),
                "subscribed_session_id": client.subscribed_session_id,
                "terminal_stream": client.terminal_stream,
                "fleet_stream": client.fleet_stream,
            }
        )
        try:
            snap = self._build_session_views(limit=80, fetch_tails=False, force_sync=False)
            client.send_json(
                {
                    "type": "sessions.snapshot",
                    "ts": int(time.time()),
                    "sessions": snap,
                }
            )
        except Exception:
            pass
        if client.fleet_stream:
            try:
                sig, fleet_payload = self.build_fleet_delta(use_cached_colab=False)
                with self._fleet_lock:
                    if sig:
                        self._last_fleet_sig = sig
                client.send_json(
                    {
                        "type": "fleet.snapshot",
                        "ts": time.time(),
                        **fleet_payload,
                    }
                )
            except Exception:
                pass
        self.poke()

    def handle_ws_message(self, client: MobileWebSocketClient, msg: dict[str, Any]) -> None:
        mtype = str(msg.get("type") or "").strip().lower()
        req_id = str(msg.get("request_id") or "")

        if mtype == "ping":
            client.send_json({"type": "pong", "ts": msg.get("ts"), "server_ts": time.time()})
            return

        if mtype == "subscribe":
            raw_sid = str(msg.get("session_id") or "*").strip() or "*"
            term_stream = bool(msg.get("terminal_stream", False))
            resolved_sid = "*"
            detail_snap = None
            if raw_sid != "*":
                item = self._resolve_target(raw_sid, fetch_tails=False)
                if item is None:
                    client.send_json(
                        {
                            "type": "error",
                            "request_id": req_id,
                            "error": "session_not_found",
                            "session_id": raw_sid,
                        }
                    )
                    return
                resolved_sid = str(item["id"])
                conv_id = str(item.get("conversation_id") or "")
                tp_path, full_path = self._resolve_transcript_paths(conv_id) if conv_id else ("", "")
                if tp_path:
                    parsed = parse_mobile_transcript_turns(
                        tp_path,
                        full_path,
                        workspace_cwd=str(item.get("cwd") or ""),
                        is_session_running=(item.get("status") in ("running", "waiting_approval")),
                        from_turn=0,
                        limit=1,
                        order="desc",
                        include_thinking=bool(msg.get("include_thinking", False)),
                        include_steps=True,
                    )
                    if parsed["turns"]:
                        detail_snap = parsed["turns"][0]

            client.subscribed_session_id = resolved_sid
            client.terminal_stream = term_stream
            client.last_terminal_hash = ""
            if resolved_sid != "*":
                self._ensure_watch_baseline(resolved_sid, cwd=str(item.get("cwd") or ""))
            client.send_json(
                {
                    "type": "subscribed",
                    "request_id": req_id,
                    "session_id": resolved_sid,
                    "terminal_stream": term_stream,
                    "ts": time.time(),
                }
            )
            if detail_snap is not None:
                client.send_json(
                    {
                        "type": "turn.snapshot",
                        "session_id": resolved_sid,
                        "turn": detail_snap,
                        "ts": time.time(),
                    }
                )
            self.poke(resolved_sid if resolved_sid != "*" else "")
            return

        if mtype == "unsubscribe":
            client.subscribed_session_id = "*"
            client.terminal_stream = False
            client.last_terminal_hash = ""
            client.send_json({"type": "subscribed", "request_id": req_id, "session_id": "*", "terminal_stream": False})
            return

        if mtype == "send":
            sid = str(msg.get("session_id") or client.subscribed_session_id or "").strip()
            res = self.send_message(
                sid,
                text=str(msg.get("text") or ""),
                plan_first=bool(msg.get("plan_first", False)),
            )
            client.send_json({"type": "action.result", "action": "send", "request_id": req_id, **res})
            return

        if mtype == "approve":
            sid = str(msg.get("session_id") or client.subscribed_session_id or "").strip()
            res = self.approve(
                sid,
                decision=str(msg.get("decision") or "allow"),
                force_y=bool(msg.get("force_y", False)),
                force_n=bool(msg.get("force_n", False)),
            )
            client.send_json({"type": "action.result", "action": "approve", "request_id": req_id, **res})
            return

        if mtype == "interrupt":
            sid = str(msg.get("session_id") or client.subscribed_session_id or "").strip()
            res = self.interrupt(sid, signal_name=str(msg.get("signal") or "esc"))
            client.send_json({"type": "action.result", "action": "interrupt", "request_id": req_id, **res})
            return

        if mtype == "fleet.subscribe":
            raw_win = str(msg.get("window") or "5h").strip().lower()
            client.fleet_window = raw_win if raw_win in ("1h", "5h", "24h", "7d", "all") else "5h"
            client.fleet_stream = True
            client.send_json(
                {
                    "type": "fleet.subscribed",
                    "request_id": req_id,
                    "fleet_stream": True,
                    "window": client.fleet_window,
                    "ts": time.time(),
                }
            )
            try:
                sig, fleet_payload = self.build_fleet_delta(use_cached_colab=False)
                with self._fleet_lock:
                    if sig:
                        self._last_fleet_sig = sig
                client.send_json(
                    {
                        "type": "fleet.snapshot",
                        "request_id": req_id,
                        "ts": time.time(),
                        **fleet_payload,
                    }
                )
            except Exception:
                pass
            self.poke()
            return

        if mtype == "fleet.unsubscribe":
            client.fleet_stream = False
            client.send_json(
                {
                    "type": "fleet.subscribed",
                    "request_id": req_id,
                    "fleet_stream": False,
                    "ts": time.time(),
                }
            )
            return

        if mtype == "fleet.action":
            tgt = str(msg.get("target") or "").strip()
            act = str(msg.get("action") or "").strip()
            raw_params = msg.get("params")
            if isinstance(raw_params, dict):
                act_params = raw_params
            else:
                act_params = {
                    k: v
                    for k, v in msg.items()
                    if k not in ("type", "request_id", "target", "action")
                }
            res = self.execute_fleet_action(
                target=tgt,
                action=act,
                params=act_params,
            )
            res_out = dict(res)
            res_out.pop("status_code", None)
            fleet_action_val = res_out.pop("action", act)
            client.send_json(
                {
                    "type": "action.result",
                    "request_id": req_id,
                    **res_out,
                    "action": "fleet.action",
                    "fleet_action": fleet_action_val,
                }
            )
            return

        client.send_json({"type": "error", "request_id": req_id, "error": f"unknown_type:{mtype}"})

    def _close_all_watched(self) -> None:
        with self._lock:
            items = list(self._watched.values())
            self._watched.clear()
        for w in items:
            if w.fd >= 0:
                try:
                    os.close(w.fd)
                except OSError:
                    pass
                w.fd = -1

    def _drain_wake_pipe(self) -> None:
        if self._wake_r < 0:
            return
        try:
            while os.read(self._wake_r, 1024):
                pass
        except BlockingIOError:
            pass
        except OSError:
            pass

    def _ensure_watch_baseline(self, sid: str, *, cwd: str = "") -> None:
        """Record baseline EOF offset synchronously so no lines written after subscribe are missed."""
        with self._lock:
            if sid in self._watched:
                return
        tp_path, full_path = self._resolve_transcript_paths(sid)
        if not tp_path:
            return
        try:
            st = os.stat(tp_path)
            with open(tp_path, "rb") as f:
                data = f.read()
        except OSError:
            return
        with self._lock:
            if sid not in self._watched:
                off, baseline_lines = _split_complete_jsonl_bytes(data)
                self._watched[sid] = _WatchedTranscript(
                    session_id=sid,
                    tp_path=tp_path,
                    full_path=full_path,
                    cwd=cwd,
                    ino=int(st.st_ino),
                    offset=off,
                    line_count=len(baseline_lines),
                    fd=-1,
                )

    def _refresh_watched_set(self, kq: Any) -> None:
        """Ensure kqueue monitors every subscribed session AND active brain transcripts."""
        clients = self.ws_hub.snapshot_clients()
        desired_sids: set[str] = set()
        for cli in clients:
            if cli.subscribed_session_id and cli.subscribed_session_id != "*":
                desired_sids.add(cli.subscribed_session_id)

        # Also watch open locks in cli_dir so session.upsert / '*' clients get instant deltas
        try:
            open_cids = self.collector._active_locks(self.collector.cli_dir)
            desired_sids.update(open_cids)
        except Exception:
            pass

        # Prune stale watches not in desired_sids (keep cap reasonable for fd limits)
        pruned: list[_WatchedTranscript] = []
        with self._lock:
            for sid in list(self._watched.keys()):
                if sid not in desired_sids and len(self._watched) > 24:
                    pruned.append(self._watched.pop(sid))
            existing_map = dict(self._watched)
        for w in pruned:
            if w.fd >= 0:
                try:
                    os.close(w.fd)
                except OSError:
                    pass

        vnode_flags = 0
        ev_flags = 0
        if kq is not None:
            vnode_flags = (
                select.KQ_NOTE_WRITE
                | select.KQ_NOTE_EXTEND
                | select.KQ_NOTE_RENAME
                | select.KQ_NOTE_DELETE
                | select.KQ_NOTE_ATTRIB
            )
            ev_flags = select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR

        for sid in desired_sids:
            tp_path, full_path = self._resolve_transcript_paths(sid)
            if not tp_path:
                continue
            existing = existing_map.get(sid)
            try:
                st = os.stat(tp_path)
            except OSError:
                continue

            if kq is not None and existing is not None and existing.ino == int(st.st_ino) and existing.fd < 0:
                try:
                    fd = os.open(tp_path, _O_KQ_FLAGS)
                except OSError:
                    fd = -1
                if fd >= 0:
                    try:
                        kev = select.kevent(
                            fd,
                            filter=select.KQ_FILTER_VNODE,
                            flags=ev_flags,
                            fflags=vnode_flags,
                        )
                        kq.control([kev], 0, 0)
                    except OSError:
                        pass
                existing.fd = fd
                if full_path and not existing.full_path:
                    existing.full_path = full_path
                if st.st_size != existing.offset:
                    self._emit_delta_for_watched(existing)
                continue

            need_open = (
                existing is None
                or (kq is not None and existing.fd < 0)
                or existing.ino != int(st.st_ino)
            )
            if not need_open:
                continue

            if existing is not None and existing.fd >= 0:
                try:
                    os.close(existing.fd)
                except OSError:
                    pass

            # Count complete lines up to current LF so initial tail baseline starts cleanly without drift
            line_cnt = 0
            try:
                with open(tp_path, "rb") as f:
                    data = f.read()
                offset, init_lines = _split_complete_jsonl_bytes(data)
                line_cnt = len(init_lines)
            except OSError:
                offset = int(st.st_size)

            fd = -1
            if kq is not None:
                try:
                    fd = os.open(tp_path, _O_KQ_FLAGS)
                except OSError:
                    fd = -1

            if fd >= 0 and kq is not None:
                try:
                    kev = select.kevent(
                        fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=ev_flags,
                        fflags=vnode_flags,
                    )
                    kq.control([kev], 0, 0)
                except OSError:
                    pass

            cwd = existing.cwd if (existing is not None and existing.cwd) else ""
            if not cwd:
                try:
                    rev_s = self.collector.get_review_session(sid, force_sync=False)
                    if rev_s:
                        cwd = str(rev_s.get("cwd") or "")
                except Exception:
                    pass

            new_watch = _WatchedTranscript(
                session_id=sid,
                tp_path=tp_path,
                full_path=full_path,
                cwd=cwd,
                ino=int(st.st_ino),
                offset=offset,
                line_count=line_cnt,
                fd=fd,
            )
            with self._lock:
                self._watched[sid] = new_watch
                existing_map[sid] = new_watch

    def _emit_delta_for_watched(self, w: _WatchedTranscript) -> None:
        try:
            st = os.stat(w.tp_path)
        except OSError:
            return

        ino_changed = st.st_ino != w.ino
        rewritten = ino_changed or st.st_size < w.offset
        if rewritten:
            if ino_changed and w.fd >= 0:
                try:
                    os.close(w.fd)
                except OSError:
                    pass
                w.fd = -1
            w.ino = int(st.st_ino)
            w.offset = 0
            w.line_count = 0
            if not w.full_path:
                cand_full = os.path.join(os.path.dirname(w.tp_path), "transcript_full.jsonl")
                if os.path.isfile(cand_full):
                    w.full_path = cand_full

        if st.st_size == w.offset and not rewritten:
            return

        try:
            with open(w.tp_path, "rb") as f:
                f.seek(w.offset)
                chunk = f.read()
        except OSError:
            return

        if not chunk:
            return

        consumed_len, new_lines = _split_complete_jsonl_bytes(chunk)
        if consumed_len == 0:
            return

        w.offset += consumed_len
        start_line_idx = w.line_count
        w.line_count += len(new_lines)

        parsed_rows: list[tuple[int, dict[str, Any]]] = []
        need_hydrate: set[int] = set()
        for rel_i, raw_ln in enumerate(new_lines):
            abs_idx = start_line_idx + rel_i
            s = raw_ln.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            trunc = obj.get("truncated_fields") or []
            if isinstance(trunc, list) and trunc:
                need_hydrate.add(abs_idx)
            parsed_rows.append((abs_idx, obj))

        if not parsed_rows and not rewritten:
            return

        full_map: dict[int, dict[str, Any]] = {}
        if need_hydrate:
            if not w.full_path:
                cand_full = os.path.join(os.path.dirname(w.tp_path), "transcript_full.jsonl")
                if os.path.isfile(cand_full):
                    w.full_path = cand_full
            if w.full_path:
                full_map = _hydrate_lines_from_full(w.full_path, need_hydrate)

        delta_events: list[dict[str, Any]] = []
        for abs_idx, ev in parsed_rows:
            merged = dict(ev)
            full_ev = full_map.get(abs_idx)
            if full_ev is not None:
                for k in ("content", "tool_calls", "thinking", "error"):
                    if k in full_ev and full_ev[k] is not None:
                        merged[k] = full_ev[k]
            etype = str(merged.get("type") or "")
            status_raw = str(merged.get("status") or "").upper()
            step_idx = int(merged.get("step_index") or 0)
            tcs = merged.get("tool_calls") or []
            norm_tcs = [_summarize_tool_call(tc, w.cwd) for tc in tcs if isinstance(tc, dict)] if isinstance(tcs, list) else []
            delta_item: dict[str, Any] = {
                "line_index": abs_idx,
                "type": etype,
                "status": status_raw,
                "step_index": step_idx,
                "model": str(merged.get("model") or ""),
                "created_at": _parse_iso_epoch(str(merged.get("created_at") or "")) or int(time.time()),
                "tool_calls": norm_tcs,
                "error": redact_secret_text(str(merged.get("error") or "")),
            }
            if etype == "USER_INPUT":
                delta_item["user_prompt"] = extract_full_user_prompt(str(merged.get("content") or ""))
            else:
                raw_txt = redact_secret_text(_TRUNCATED_MARKER_RE.sub("", str(merged.get("content") or ""))).strip()
                delta_item["text"] = _clip_text(raw_txt, 8000)
                if merged.get("thinking"):
                    raw_th = redact_secret_text(_TRUNCATED_MARKER_RE.sub("", str(merged.get("thinking") or ""))).strip()
                    delta_item["thinking_preview"] = _clip_text(raw_th, 1200)
            delta_events.append(delta_item)

        def _pred(cli: MobileWebSocketClient) -> bool:
            return cli.subscribed_session_id in ("*", w.session_id)

        if delta_events:
            self.ws_hub.broadcast_json(
                {
                    "type": "transcript.delta",
                    "session_id": w.session_id,
                    "rewritten": rewritten,
                    "events": delta_events,
                    "ts": time.time(),
                },
                predicate=_pred,
            )

        # Also emit updated latest turn snapshot so client UI reconciles complete turn seamlessly
        parsed_tail = parse_mobile_transcript_turns(
            w.tp_path,
            w.full_path,
            workspace_cwd=w.cwd,
            is_session_running=True,
            from_turn=0,
            limit=1,
            order="desc",
            include_thinking=False,
            include_steps=True,
        )
        if parsed_tail["turns"]:
            self.ws_hub.broadcast_json(
                {
                    "type": "turn.snapshot",
                    "session_id": w.session_id,
                    "total_turns": parsed_tail["total_turns"],
                    "turn": parsed_tail["turns"][0],
                    "rewritten": rewritten,
                    "ts": time.time(),
                },
                predicate=_pred,
            )

    def _poll_approvals_and_terminals(self) -> None:
        now = time.monotonic()
        # 1. Poll pending approvals & session status transitions
        if (now - self._last_pending_poll_at) >= 1.2:
            self._last_pending_poll_at = now
            try:
                pending_list = self.collector.poll_pending_approvals()
            except Exception:
                pending_list = []

            cur_pending_map = {str(p.get("key") or ""): p for p in pending_list if p.get("key")}
            for k, p in cur_pending_map.items():
                if k not in self._last_pending_keys:
                    sid = str(p.get("conv_id") or p.get("root_id") or "")
                    self.ws_hub.broadcast_json(
                        {
                            "type": "approval.required",
                            "session_id": sid,
                            "approval": p,
                            "ts": time.time(),
                        }
                    )
            for k in list(self._last_pending_keys.keys()):
                if k not in cur_pending_map:
                    sid = k.split(":", 1)[0]
                    self.ws_hub.broadcast_json(
                        {
                            "type": "approval.resolved",
                            "session_id": sid,
                            "approval_key": k,
                            "ts": time.time(),
                        }
                    )
            self._last_pending_keys = {k: str(v.get("conv_id") or "") for k, v in cur_pending_map.items()}

        # 2. Stream terminal tail diffs for clients with terminal_stream=True
        if (now - self._last_terminal_poll_at) >= 0.65:
            self._last_terminal_poll_at = now
            stream_clients = [
                c
                for c in self.ws_hub.snapshot_clients()
                if c.terminal_stream and c.subscribed_session_id and c.subscribed_session_id != "*"
            ]
            by_sid: dict[str, list[MobileWebSocketClient]] = defaultdict(list)
            for c in stream_clients:
                by_sid[c.subscribed_session_id].append(c)

            for sid, clis in by_sid.items():
                snap = self.get_terminal_snapshot(sid, max_lines=60)
                if not snap.get("ok"):
                    continue
                thash = str(snap.get("tail_hash") or "")
                for c in clis:
                    if thash and thash == c.last_terminal_hash:
                        continue
                    c.last_terminal_hash = thash
                    c.send_json(
                        {
                            "type": "terminal.tail",
                            "session_id": sid,
                            "screen_status": snap["screen_status"],
                            "screen_snippet": snap["screen_snippet"],
                            "approval_hint": snap["approval_hint"],
                            "approval_kind": snap["approval_kind"],
                            "tail": snap["tail"],
                            "tail_hash": thash,
                            "ts": time.time(),
                        }
                    )

        # 3. Periodically push lightweight session.upsert diffs on status changes
        if (now - self._last_sessions_check_at) >= 2.5:
            self._last_sessions_check_at = now
            try:
                items = self._build_session_views(limit=60, fetch_tails=False, force_sync=False)
                seen_sids: set[str] = set()
                for item in items:
                    sid = item["id"]
                    seen_sids.add(sid)
                    sig = f"{item['status']}|{item['turn_count']}|{item['is_live']}"
                    if self._last_status_by_sid.get(sid) != sig:
                        self._last_status_by_sid[sid] = sig
                        self.ws_hub.broadcast_json(
                            {
                                "type": "session.upsert",
                                "session": item,
                                "ts": time.time(),
                            }
                        )
                if len(self._last_status_by_sid) > 256:
                    for old_sid in list(self._last_status_by_sid.keys()):
                        if old_sid not in seen_sids and len(self._last_status_by_sid) > 128:
                            self._last_status_by_sid.pop(old_sid, None)
            except Exception:
                pass

        # 4. Periodically push fleet.update diffs for clients subscribed to fleet_stream
        if (now - self._last_fleet_poll_at) >= 3.0:
            self._last_fleet_poll_at = now
            try:
                self.broadcast_fleet_update(force=False, use_cached_colab=False)
            except Exception:
                pass

    def _poll_loop(self) -> None:
        """Dedicated background poller for approvals, terminal diffs & session upserts (decoupled from kqueue)."""
        while not self._stop_event.is_set():
            if self.ws_hub.count() == 0:
                with self._wake_cond:
                    if not self._stop_event.is_set() and self.ws_hub.count() == 0:
                        self._wake_cond.wait(timeout=2.0)
                continue
            try:
                self._poll_approvals_and_terminals()
            except Exception:
                pass
            if self._stop_event.wait(0.25):
                break

    def _stream_loop(self) -> None:
        kq = None
        if hasattr(select, "kqueue"):
            try:
                kq = select.kqueue()
                if self._wake_r >= 0:
                    kq.control(
                        [
                            select.kevent(
                                self._wake_r,
                                filter=select.KQ_FILTER_READ,
                                flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE,
                            )
                        ],
                        0,
                        0,
                    )
            except OSError:
                kq = None

        try:
            while not self._stop_event.is_set():
                if self.ws_hub.count() == 0:
                    with self._wake_cond:
                        if not self._stop_event.is_set() and self.ws_hub.count() == 0:
                            self._wake_cond.wait(timeout=2.0)
                    self._drain_wake_pipe()
                    continue

                self._refresh_watched_set(kq)

                # Process any forced pokes from Stop hooks / API injections immediately
                poked_sids: list[str] = []
                with self._lock:
                    if self._pending_hook_pokes:
                        poked_sids = list(dict.fromkeys(self._pending_hook_pokes))
                        self._pending_hook_pokes.clear()
                    watched_snapshot = dict(self._watched)
                for psid in poked_sids:
                    w = watched_snapshot.get(psid)
                    if w is not None:
                        self._emit_delta_for_watched(w)

                events = []
                if kq is not None:
                    try:
                        events = kq.control(None, 32, self.kqueue_fallback_sec)
                    except InterruptedError:
                        events = []
                    except OSError:
                        time.sleep(self.kqueue_fallback_sec)
                else:
                    time.sleep(self.kqueue_fallback_sec)

                self._drain_wake_pipe()

                triggered_fds: set[int] = set()
                for ev in events:
                    ident = int(getattr(ev, "ident", -1))
                    if ident >= 0 and ident != self._wake_r:
                        triggered_fds.add(ident)

                with self._lock:
                    watched_list = list(self._watched.values())
                for w in watched_list:
                    if w.fd in triggered_fds:
                        self._emit_delta_for_watched(w)
                    else:
                        # Cheap stat fallback in case rename/recreate happened cleanly between cycles
                        try:
                            st = os.stat(w.tp_path)
                            if st.st_size != w.offset or st.st_ino != w.ino:
                                self._emit_delta_for_watched(w)
                        except OSError:
                            pass
        finally:
            if kq is not None:
                try:
                    kq.close()
                except OSError:
                    pass
            self._close_all_watched()
