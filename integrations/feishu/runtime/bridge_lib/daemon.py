"""Feishu / Lark WebSocket long-connection daemon, command router, Stop queue & Watchdog."""

from __future__ import annotations

import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import select
import shlex
import signal
import socket
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from .env_config import (
    CONFIG_PATH,
    LOGS_DIR,
    QUEUE_DIR,
    RUN_DIR,
    WAKE_SOCK_PATH,
    BridgeConfig,
    apply_proxy_bypass,
    domain_for_brand,
    ensure_directories,
    generate_pairing_code,
)

# Enforce proxy bypass BEFORE importing lark_oapi / requests / websockets
apply_proxy_bypass()

import lark_oapi as lark  # noqa: E402
from lark_oapi.api.im.v1 import (  # noqa: E402
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    PatchMessageRequest,
    PatchMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (  # noqa: E402
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

try:  # noqa: E402
    from lark_oapi.api.application.v6.model.p2_application_bot_menu_v6 import (
        P2ApplicationBotMenuV6,
    )
except Exception:  # pragma: no cover
    P2ApplicationBotMenuV6 = Any  # type: ignore[assignment,misc]

from .feishu_cards import (  # noqa: E402
    build_approval_alert_card,
    build_away_summary_card,
    build_cockpit_card,
    build_help_card,
    build_stop_done_card,
    build_system_notice_card,
)
from .ops_ctl import (  # noqa: E402
    _dashboard_base,
    _http_json,
    away_mode_command,
    connect_remote_control,
    force_restart_remote_control,
    get_remote_control_status,
    stop_remote_control,
)
from .session_manager import (  # noqa: E402
    SessionManager,
    _classify_screen_state,
    _probe_transcript_activity,
    _scan_cli_log_confirmations,
)
from .terminal_ctl import (  # noqa: E402
    clean_terminal_tail,
    launch_new_iterm_agy,
    redact_secrets,
    register_secret_literal,
    send_approve,
    send_interrupt,
    send_reject,
    send_text_and_enter,
)
from .transcript_view import (  # noqa: E402
    extract_agent_progress_snapshot,
    get_latest_turn_brief,
    load_conversation_view,
    resolve_transcript_paths,
)

_LOG = logging.getLogger("agy-feishu")

_AT_TAG_RE = re.compile(r"<at\b[^>]*>.*?</at>", re.IGNORECASE | re.DOTALL)
_PAIR_CMD_RE = re.compile(r"^/pair\s+#?([0-9]{4,12})\s*$", re.IGNORECASE)
_ID_ARG_RE = re.compile(r"^#?(\d+)(?:\s+(.*))?$", re.DOTALL)


def _setup_logging() -> None:
    root = logging.getLogger("agy-feishu")
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("[agy-feishu] [%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    ensure_directories()
    fh = RotatingFileHandler(
        os.path.join(LOGS_DIR, "bridge.log"),
        maxBytes=8 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # Also mirror Lark SDK logs into bridge.log so `connected to wss://` is visible in both stdout and bridge.log
    lark_logger = logging.getLogger("Lark")
    if fh not in lark_logger.handlers:
        lark_logger.addHandler(fh)


class DedupeCache:
    """Thread-safe bounded TTL deduplication cache preventing 3s retry duplicate executions."""

    def __init__(self, max_entries: int = 4096, ttl_sec: float = 3600.0) -> None:
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, float]" = OrderedDict()
        self._max = max_entries
        self._ttl = ttl_sec

    def seen_or_add(self, keys: List[str]) -> bool:
        """Return True if ANY non-empty key was recently seen; otherwise record all keys and return False."""
        clean = [k for k in keys if k]
        if not clean:
            return False
        now = time.monotonic()
        with self._lock:
            # Prune expired head entries lazily
            while self._entries:
                _, oldest_ts = next(iter(self._entries.items()))
                if (now - oldest_ts) > self._ttl or len(self._entries) > self._max:
                    self._entries.popitem(last=False)
                else:
                    break
            for k in clean:
                ts = self._entries.get(k)
                if ts is not None and (now - ts) <= self._ttl:
                    return True
            for k in clean:
                self._entries[k] = now
                self._entries.move_to_end(k)
        return False


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _extract_message_text(message_type: str, content_raw: str) -> str:
    if not content_raw:
        return ""
    try:
        obj = json.loads(content_raw)
    except Exception:
        return ""

    if not isinstance(obj, dict):
        return ""

    raw_txt = ""
    if message_type == "text":
        raw_txt = str(obj.get("text") or "")
    elif message_type == "post":
        # Flatten rich-text lines if user sends a post message
        parts: List[str] = []
        content_blocks = obj.get("content")
        if isinstance(content_blocks, dict):
            # Wrapped language key (e.g. zh_cn)
            for lang_val in content_blocks.values():
                if isinstance(lang_val, dict) and isinstance(lang_val.get("content"), list):
                    content_blocks = lang_val.get("content")
                    break
        if isinstance(content_blocks, list):
            for para in content_blocks:
                if not isinstance(para, list):
                    continue
                line_chunks: List[str] = []
                for elem in para:
                    if isinstance(elem, dict) and elem.get("tag") in ("text", "a"):
                        line_chunks.append(str(elem.get("text") or ""))
                if line_chunks:
                    parts.append("".join(line_chunks))
        raw_txt = "\n".join(parts)

    stripped = _AT_TAG_RE.sub(" ", raw_txt)
    return stripped.strip()


def _parse_id_and_rest(arg_str: str) -> Tuple[Optional[int], str]:
    s = (arg_str or "").strip()
    if not s:
        return None, ""
    m = _ID_ARG_RE.match(s)
    if not m:
        return None, s
    return int(m.group(1)), (m.group(2) or "").strip()


def _parse_ctx_args(arg_str: str) -> Tuple[Optional[int], Optional[int]]:
    """Parse optional `#id` and `T<turn>` tokens from /peek, /ctx, /history, 看."""
    s = (arg_str or "").strip()
    if not s:
        return None, None
    sid: Optional[int] = None
    turn_no: Optional[int] = None
    for tok in s.split():
        m_turn = re.match(r"^#?[Tt](\d{1,5})$", tok)
        if m_turn and turn_no is None:
            turn_no = int(m_turn.group(1))
            continue
        m_sid = re.match(r"^#?(\d{1,4})$", tok)
        if m_sid:
            val = int(m_sid.group(1))
            if sid is None:
                sid = val
            elif turn_no is None:
                turn_no = val
    return sid, turn_no


def _parse_new_args(arg_str: str) -> Tuple[str, str]:
    """Parse `/new <dir_path> <initial_prompt>` supporting quoted paths or bare paths."""
    s = (arg_str or "").strip()
    if not s:
        return "", ""
    if s[0] in ('"', "'"):
        quote = s[0]
        end = s.find(quote, 1)
        if end > 1:
            return s[1:end].strip(), s[end + 1 :].strip()
    parts = s.split(None, 1)
    path_part = parts[0].strip()
    prompt_part = parts[1].strip() if len(parts) > 1 else ""
    return path_part, prompt_part


_CN_NUM_MAP: Dict[str, int] = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "十": 10}


def _parse_periodic_interval_sec(raw_arg: str) -> Optional[int]:
    """Parse periodic report interval like '60s', '2m', '2分钟', '两分钟', clamped to [30, 1800]."""
    s = (raw_arg or "").strip().lower()
    if not s:
        return None
    m_min = re.match(r"^(\d{1,3})\s*(?:m|min|mins|minute|minutes|分|分钟)$", s)
    if m_min:
        return max(30, min(1800, int(m_min.group(1)) * 60))
    m_sec = re.match(r"^(\d{1,4})\s*(?:s|sec|secs|second|seconds|秒|秒钟)$", s)
    if m_sec:
        return max(30, min(1800, int(m_sec.group(1))))
    m_cn = re.match(r"^([一二两三四五十])\s*(?:分|分钟)$", s)
    if m_cn and m_cn.group(1) in _CN_NUM_MAP:
        return max(30, min(1800, _CN_NUM_MAP[m_cn.group(1)] * 60))
    m_cn_s = re.match(r"^(\d{1,4})$", s)
    if m_cn_s:
        val = int(m_cn_s.group(1))
        if val <= 30:
            return max(30, min(1800, val * 60))
        return max(30, min(1800, val))
    return None


def _fmt_periodic_label(sec: int) -> str:
    s = max(0, int(sec or 0))
    if s <= 0:
        return "关闭"
    if s < 60:
        return f"每 {s} 秒"
    mins, rem = divmod(s, 60)
    if rem == 0:
        return f"每 {mins} 分钟"
    return f"每 {mins} 分 {rem} 秒"


class FeishuBridgeApp:
    """Main orchestrator combining Lark WS client, REST replies, Stop hook queue & Watchdog."""

    def __init__(self, config_path: str = CONFIG_PATH) -> None:
        self._config_path = config_path
        self._cfg_lock = threading.Lock()
        self.config = BridgeConfig.load(config_path)
        register_secret_literal(self.config.app_secret)
        self.sessions = SessionManager(stable_sec=self.config.watchdog_stable_sec)
        self._dedupe = DedupeCache()
        self._executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="feishu-worker")
        self._stop_dedupe: Dict[Tuple[str, int], float] = {}
        self._notify_dedupe: Dict[Tuple[str, str], float] = {}
        self._approval_push_lock = threading.Lock()
        self._recent_approval_push: Dict[int, float] = {}
        self._pair_failures: Dict[str, Tuple[int, float]] = {}
        self._watch_enabled: bool = True
        self._periodic_broadcast_sec: int = 0
        self._last_periodic_broadcast_at: float = 0.0
        self._live_global_lock = threading.Lock()
        self._live_scan_in_flight: bool = False
        self._live_global_digest: Optional[Any] = None
        self._live_global_last_scan_at: float = 0.0
        self._live_global_last_patch_at: float = 0.0
        self._live_prev_statuses: Dict[str, str] = {}
        self._live_just_finished: Dict[str, float] = {}
        self._focus_lock = threading.Lock()
        self._focus_tracker: Optional[Dict[str, Any]] = None
        self._cockpit_lock = threading.Lock()
        self._cockpit_state: Optional[Dict[str, Any]] = None
        self._messages_since_cockpit: int = 0
        self._away_lock = threading.Lock()
        self._away_batch: List[Dict[str, Any]] = []
        self._away_batch_seen: Dict[Tuple[str, str, int], float] = {}
        self._away_enabled_at: float = 0.0
        self._prev_agent_states: Dict[str, str] = {}
        if os.path.abspath(config_path) == os.path.abspath(CONFIG_PATH):
            self._away_state_path = os.path.join(RUN_DIR, "away_state.json")
        else:
            cfg_dir = os.path.dirname(os.path.abspath(config_path))
            self._away_state_path = os.path.join(cfg_dir, "away_state.json")
        self._away_mode_active: bool = self._load_away_mode_active()
        if self._away_mode_active:
            self._away_enabled_at = time.time()
        self._ops_cache_lock = threading.Lock()
        self._ops_cache: Dict[str, Any] = {
            "away_mode": {"enabled": self._away_mode_active, "active_duration_sec": 0},
            "remote_control": {},
            "away_res": None,
            "rc_res": None,
            "fetched_at": 0.0,
        }
        self._stop_event = threading.Event()
        self._api_client: Optional[lark.Client] = None

    def _load_away_mode_active(self) -> bool:
        try:
            with open(self._away_state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return bool(isinstance(data, dict) and data.get("enabled"))
        except Exception:
            return False

    def _set_away_mode_active(self, active: bool) -> None:
        was_active = getattr(self, "_away_mode_active", False)
        self._away_mode_active = bool(active)
        if active and not was_active:
            self._away_enabled_at = time.time()
        if not active:
            self._away_enabled_at = 0.0
            with self._approval_push_lock:
                self._recent_approval_push.clear()
            with self._away_lock:
                self._away_batch.clear()
                self._away_batch_seen.clear()
        try:
            parent = os.path.dirname(self._away_state_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = f"{self._away_state_path}.tmp.{os.getpid()}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"enabled": self._away_mode_active, "updated_at": int(time.time())}, f)
            os.replace(tmp, self._away_state_path)
        except OSError:
            pass

    @staticmethod
    def _session_track_key(rep: Dict[str, Any]) -> str:
        cid = str(rep.get("conversation_id") or "").strip()
        if cid:
            return f"cid:{cid}"
        skey = str(rep.get("session_key") or "").strip()
        if skey:
            return skey
        return f"sid:{rep.get('short_id')}"

    def _attach_live_finish_flags(self, reports: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Attach in-memory 45s `live_just_finished` flag for Global Live view only."""
        now_mono = time.monotonic()
        with self._live_global_lock:
            just_fin_snapshot = {
                k: ts for k, ts in self._live_just_finished.items() if (now_mono - ts) < 45.0
            }
        out: List[Dict[str, Any]] = []
        for raw in reports:
            item = dict(raw)
            rkey = self._session_track_key(item)
            st = str(item.get("status") or "idle")
            item["live_just_finished"] = (
                rkey in just_fin_snapshot and st not in ("running", "waiting_approval")
            )
            out.append(item)
        return out

    def _build_api_client(self) -> lark.Client:
        return (
            lark.Client.builder()
            .app_id(self.config.app_id)
            .app_secret(self.config.app_secret)
            .domain(self.config.domain)
            .log_level(lark.LogLevel.INFO)
            .build()
        )

    def _get_focus_id(self, open_id: str) -> Optional[int]:
        with self._cfg_lock:
            if open_id and open_id in self.config.focus_by_user:
                return self.config.focus_by_user[open_id]
            return self.config.focus_session_id

    def _set_focus_id(self, open_id: str, sid: int) -> None:
        with self._cfg_lock:
            self.config.focus_session_id = int(sid)
            if open_id:
                self.config.focus_by_user[open_id] = int(sid)
            self.config.save(self._config_path)

    def _is_authorized(self, open_id: str) -> bool:
        if not open_id:
            return False
        with self._cfg_lock:
            return open_id in self.config.allowed_open_ids

    def _get_owner_chat_id(self) -> str:
        with self._cfg_lock:
            return self.config.owner_chat_id

    def _bump_non_cockpit_message(self) -> None:
        with self._cockpit_lock:
            self._messages_since_cockpit += 1

    def _reply_message_raw(
        self,
        message_id: str,
        msg_type: str,
        content_dict: Dict[str, Any],
        fallback_chat_id: str = "",
    ) -> Tuple[bool, str]:
        if self._api_client is None:
            return False, ""
        payload = json.dumps(content_dict, ensure_ascii=False)
        if message_id:
            try:
                req = (
                    ReplyMessageRequest.builder()
                    .message_id(message_id)
                    .request_body(
                        ReplyMessageRequestBody.builder()
                        .msg_type(msg_type)
                        .content(payload)
                        .build()
                    )
                    .build()
                )
                resp = self._api_client.im.v1.message.reply(req)
                if resp.success():
                    msg_id = str(getattr(getattr(resp, "data", None), "message_id", "") or "")
                    return True, msg_id
                _LOG.warning("reply_message failed code=%s msg=%s", resp.code, resp.msg)
            except Exception as exc:
                _LOG.warning("reply_message exception: %s", exc)
        if fallback_chat_id:
            return self._send_to_chat_with_id(fallback_chat_id, msg_type, content_dict)
        return False, ""

    def _reply_message(
        self,
        message_id: str,
        msg_type: str,
        content_dict: Dict[str, Any],
        fallback_chat_id: str = "",
    ) -> bool:
        ok, _ = self._reply_message_raw(message_id, msg_type, content_dict, fallback_chat_id=fallback_chat_id)
        return ok

    def _reply_message_with_id(
        self,
        message_id: str,
        msg_type: str,
        content_dict: Dict[str, Any],
        fallback_chat_id: str = "",
    ) -> Tuple[bool, str]:
        if "_reply_message" in self.__dict__ or self._api_client is None:
            ok = bool(self._reply_message(message_id, msg_type, content_dict, fallback_chat_id=fallback_chat_id))
            return ok, ""
        return self._reply_message_raw(message_id, msg_type, content_dict, fallback_chat_id=fallback_chat_id)

    def _patch_card(self, message_id: str, card_dict: Dict[str, Any]) -> bool:
        if self._api_client is None or not message_id:
            return False
        try:
            req = (
                PatchMessageRequest.builder()
                .message_id(message_id)
                .request_body(
                    PatchMessageRequestBody.builder()
                    .content(json.dumps(card_dict, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            resp = self._api_client.im.v1.message.patch(req)
            if resp.success():
                return True
            _LOG.warning("patch_card failed code=%s msg=%s", resp.code, resp.msg)
        except Exception as exc:
            _LOG.warning("patch_card exception: %s", exc)
        return False

    def _send_to_chat_raw(self, chat_id: str, msg_type: str, content_dict: Dict[str, Any]) -> Tuple[bool, str]:
        if self._api_client is None or not chat_id:
            return False, ""
        try:
            req = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type(msg_type)
                    .content(json.dumps(content_dict, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            resp = self._api_client.im.v1.message.create(req)
            if resp.success():
                msg_id = str(getattr(getattr(resp, "data", None), "message_id", "") or "")
                return True, msg_id
            _LOG.warning("send_to_chat failed code=%s msg=%s", resp.code, resp.msg)
        except Exception as exc:
            _LOG.warning("send_to_chat exception: %s", exc)
        return False, ""

    def _send_to_chat(self, chat_id: str, msg_type: str, content_dict: Dict[str, Any]) -> bool:
        ok, _ = self._send_to_chat_raw(chat_id, msg_type, content_dict)
        return ok

    def _send_to_chat_with_id(self, chat_id: str, msg_type: str, content_dict: Dict[str, Any]) -> Tuple[bool, str]:
        if "_send_to_chat" in self.__dict__ or self._api_client is None:
            ok = bool(self._send_to_chat(chat_id, msg_type, content_dict))
            return ok, ""
        return self._send_to_chat_raw(chat_id, msg_type, content_dict)

    def _send_to_open_id_with_id(self, open_id: str, msg_type: str, content_dict: Dict[str, Any]) -> Tuple[bool, str]:
        if self._api_client is None or not open_id:
            return False, ""
        try:
            req = (
                CreateMessageRequest.builder()
                .receive_id_type("open_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(open_id)
                    .msg_type(msg_type)
                    .content(json.dumps(content_dict, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            resp = self._api_client.im.v1.message.create(req)
            if resp.success():
                msg_id = str(getattr(getattr(resp, "data", None), "message_id", "") or "")
                return True, msg_id
            _LOG.warning("send_to_open_id failed code=%s msg=%s", resp.code, resp.msg)
        except Exception as exc:
            _LOG.warning("send_to_open_id exception: %s", exc)
        return False, ""

    def _send_to_owner(self, msg_type: str, content_dict: Dict[str, Any]) -> bool:
        chat_id = self._get_owner_chat_id()
        if chat_id and self._send_to_chat(chat_id, msg_type, content_dict):
            self._bump_non_cockpit_message()
            return True
        if self._api_client is None:
            return False
        with self._cfg_lock:
            open_ids = list(self.config.allowed_open_ids)
        if not open_ids:
            return False
        try:
            req = (
                CreateMessageRequest.builder()
                .receive_id_type("open_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(open_ids[0])
                    .msg_type(msg_type)
                    .content(json.dumps(content_dict, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            resp = self._api_client.im.v1.message.create(req)
            if resp.success():
                self._bump_non_cockpit_message()
                return True
            _LOG.warning("send_to_owner(open_id) failed code=%s msg=%s", resp.code, resp.msg)
        except Exception as exc:
            _LOG.warning("send_to_owner(open_id) exception: %s", exc)
        return False

    def _reply_text(self, message_id: str, text: str, chat_id: str = "") -> None:
        self._bump_non_cockpit_message()
        self._reply_message(message_id, "text", {"text": text}, fallback_chat_id=chat_id)

    def _reply_card(self, message_id: str, card: Dict[str, Any], chat_id: str = "") -> None:
        self._bump_non_cockpit_message()
        self._reply_message(message_id, "interactive", card, fallback_chat_id=chat_id)

    # ---------------- Event callbacks (MUST return in < 3s!) ----------------

    def on_message_receive(self, data: P2ImMessageReceiveV1) -> None:
        header = getattr(data, "header", None)
        event = getattr(data, "event", None)
        if event is None or event.message is None or event.sender is None:
            return

        event_id = str(getattr(header, "event_id", "") or "")
        message_id = str(getattr(event.message, "message_id", "") or "")
        if self._dedupe.seen_or_add([f"ev:{event_id}" if event_id else "", f"msg:{message_id}" if message_id else ""]):
            _LOG.info("Skipping duplicate message event_id=%s message_id=%s", event_id, message_id)
            return

        sender_type = str(getattr(event.sender, "sender_type", "") or "user")
        if sender_type == "app":
            return

        sid_obj = getattr(event.sender, "sender_id", None)
        open_id = str(getattr(sid_obj, "open_id", "") or "").strip()
        chat_id = str(getattr(event.message, "chat_id", "") or "").strip()
        msg_type = str(getattr(event.message, "message_type", "") or "text").strip()
        content_raw = str(getattr(event.message, "content", "") or "")

        text = _extract_message_text(msg_type, content_raw)
        _LOG.info(
            "Received Feishu message event_id=%s msg_type=%s text_len=%d",
            event_id or "-",
            msg_type,
            len(text or ""),
        )
        self._executor.submit(
            self._handle_message_async,
            open_id,
            chat_id,
            message_id,
            msg_type,
            text,
        )

    def on_card_action(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        header = getattr(data, "header", None)
        event = getattr(data, "event", None)
        if event is None:
            return P2CardActionTriggerResponse({})

        event_id = str(getattr(header, "event_id", "") or "")
        if event_id and self._dedupe.seen_or_add([f"card_ev:{event_id}"]):
            return P2CardActionTriggerResponse({"toast": {"type": "info", "content": "已收到操作，请稍候"}})

        op = getattr(event, "operator", None)
        open_id = str(getattr(op, "open_id", "") or "").strip()
        if not self._is_authorized(open_id):
            return P2CardActionTriggerResponse(
                {"toast": {"type": "error", "content": "未配对或无操作权限，请先在聊天发送 /pair <配对码>"}}
            )

        action = getattr(event, "action", None)
        val = getattr(action, "value", None)
        if isinstance(val, str):
            try:
                val = json.loads(val)
            except Exception:
                val = {}
        opt = str(getattr(action, "option", "") or "").strip()
        if val is None:
            val = {}
        if not isinstance(val, dict) or (not val and not opt):
            return P2CardActionTriggerResponse({"toast": {"type": "error", "content": "无效卡片参数"}})
        payload = dict(val)
        if opt:
            payload["option"] = opt

        ctx = getattr(event, "context", None)
        open_msg_id = str(getattr(ctx, "open_message_id", "") or "").strip()
        open_chat_id = str(getattr(ctx, "open_chat_id", "") or "").strip()

        _LOG.info(
            "Received Feishu card action event_id=%s cmd=%s tab=%s sid=%s",
            event_id or "-",
            payload.get("cmd") or "-",
            payload.get("tab") or "-",
            payload.get("sid") if payload.get("sid") is not None else "-",
        )
        self._executor.submit(
            self._handle_card_action_async,
            open_id,
            open_chat_id,
            open_msg_id,
            payload,
        )
        return P2CardActionTriggerResponse({"toast": {"type": "info", "content": "指令处理中..."}})

    def on_bot_menu(self, data: P2ApplicationBotMenuV6) -> None:
        header = _get_field(data, "header")
        event = _get_field(data, "event")
        event_id = str(_get_field(header, "event_id") or "")
        if event is None:
            _LOG.warning("Received Feishu bot menu callback with empty event event_id=%s", event_id or "-")
            return

        op = _get_field(event, "operator")
        op_id_obj = _get_field(op, "operator_id")
        open_id = str(_get_field(op_id_obj, "open_id") or _get_field(op, "open_id") or "").strip()
        event_key = str(_get_field(event, "event_key") or "").strip()
        open_id_tag = f"{open_id[:10]}..." if len(open_id) > 10 else (open_id or "-")
        _LOG.info(
            "Received Feishu bot menu event_id=%s event_key=%r open_id=%s",
            event_id or "-",
            event_key,
            open_id_tag,
        )

        if event_id and self._dedupe.seen_or_add([f"menu_ev:{event_id}"]):
            _LOG.info("Skipping duplicate bot menu event_id=%s", event_id)
            return

        if not self._is_authorized(open_id):
            _LOG.warning("Rejected unauthorized bot menu click from open_id=%s", open_id_tag)
            return

        self._executor.submit(self._handle_bot_menu_async, open_id, event_key)

    # ---------------- Background workers ----------------

    def _record_ops_cache(
        self,
        *,
        away_res: Optional[Dict[str, Any]] = None,
        rc_res: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._ops_cache_lock:
            now_mono = time.monotonic()
            if isinstance(away_res, dict):
                self._ops_cache["away_res"] = away_res
                if isinstance(away_res.get("away_mode"), dict):
                    self._ops_cache["away_mode"] = away_res["away_mode"]
                if isinstance(away_res.get("remote_control"), dict) and away_res["remote_control"]:
                    self._ops_cache["remote_control"] = away_res["remote_control"]
                self._ops_cache["fetched_at"] = now_mono
            if isinstance(rc_res, dict):
                self._ops_cache["rc_res"] = rc_res
                if isinstance(rc_res.get("remote_control"), dict):
                    self._ops_cache["remote_control"] = rc_res["remote_control"]
                self._ops_cache["fetched_at"] = now_mono

    def _get_global_ops_snapshot(self, *, refresh: bool = False) -> Dict[str, Any]:
        with self._ops_cache_lock:
            cache = dict(self._ops_cache)
        now_mono = time.monotonic()
        stale = (now_mono - float(cache.get("fetched_at") or 0.0)) > 12.0
        is_live_cfg = os.path.abspath(self._config_path) == os.path.abspath(CONFIG_PATH)
        if refresh or (stale and is_live_cfg):
            try:
                ok_aw, _, aw_data, _ = _http_json(
                    f"{_dashboard_base()}/api/away-mode?refresh=0",
                    method="GET",
                    timeout=0.6,
                )
                if ok_aw and isinstance(aw_data, dict):
                    self._record_ops_cache(away_res=aw_data)
                ok_rc, _, rc_data, _ = _http_json(
                    f"{_dashboard_base()}/api/remote-control?refresh={'1' if refresh else '0'}",
                    method="GET",
                    timeout=0.6,
                )
                if ok_rc and isinstance(rc_data, dict):
                    self._record_ops_cache(rc_res=rc_data)
                with self._ops_cache_lock:
                    cache = dict(self._ops_cache)
            except Exception:
                pass

        away_obj = dict(cache.get("away_mode") or {})
        away_obj["enabled"] = bool(self._away_mode_active)
        if self._away_mode_active:
            mem_dur = int(max(0, time.time() - self._away_enabled_at)) if self._away_enabled_at else 0
            if int(away_obj.get("active_duration_sec") or 0) <= 0 and mem_dur > 0:
                away_obj["active_duration_sec"] = mem_dur
        else:
            away_obj["active_duration_sec"] = 0
        cache["away_mode"] = away_obj
        return cache

    def _set_cockpit_state(self, message_id: str, meta: Dict[str, Any]) -> None:
        if not message_id:
            return
        with self._cockpit_lock:
            self._cockpit_state = {
                "message_id": message_id,
                "tab": str(meta.get("tab") or "live"),
                "sid": meta.get("sid"),
                "turn": meta.get("turn"),
                "page_start": meta.get("page_start"),
                "updated_at": time.monotonic(),
            }
            self._messages_since_cockpit = 0

    def _emit_cockpit_bottom(
        self,
        *,
        chat_id: str,
        reply_message_id: str = "",
        card: Dict[str, Any],
        meta: Dict[str, Any],
        open_id_fallback: str = "",
    ) -> Tuple[bool, str]:
        target_chat = chat_id or self._get_owner_chat_id()
        if reply_message_id:
            ok, msg_id = self._reply_message_with_id(
                reply_message_id,
                "interactive",
                card,
                fallback_chat_id=target_chat,
            )
        elif target_chat:
            ok, msg_id = self._send_to_chat_with_id(target_chat, "interactive", card)
            if not ok and open_id_fallback:
                ok, msg_id = self._send_to_open_id_with_id(open_id_fallback, "interactive", card)
        elif open_id_fallback:
            ok, msg_id = self._send_to_open_id_with_id(open_id_fallback, "interactive", card)
        else:
            ok, msg_id = False, ""
        if not ok:
            _LOG.warning(
                "Failed to emit cockpit card tab=%s sid=%s has_chat=%s has_open_id=%s",
                meta.get("tab"),
                meta.get("sid"),
                bool(target_chat),
                bool(open_id_fallback),
            )
        if ok and msg_id:
            self._set_cockpit_state(msg_id, meta)
        elif ok:
            with self._cockpit_lock:
                self._messages_since_cockpit = 0
        return ok, msg_id

    def _patch_cockpit_in_place(
        self,
        message_id: str,
        *,
        chat_id: str = "",
        card: Dict[str, Any],
        meta: Dict[str, Any],
        open_id_fallback: str = "",
    ) -> Tuple[bool, str]:
        if message_id and self._patch_card(message_id, card):
            self._set_cockpit_state(message_id, meta)
            return True, message_id
        return self._emit_cockpit_bottom(
            chat_id=chat_id,
            card=card,
            meta=meta,
            open_id_fallback=open_id_fallback,
        )

    def _resolve_target_session(
        self,
        sid: Optional[int],
        open_id: str,
        *,
        allow_focus_fallback: bool = True,
        refresh_live: bool = False,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        target_id = sid
        if target_id is None and allow_focus_fallback:
            target_id = self._get_focus_id(open_id)
        if target_id is None:
            return None, "未指定会话编号且当前无焦点会话，请先 `/list` 查看或 `/use <#id>` 绑定焦点会话。"

        sess = self.sessions.get_session_by_id(target_id, refresh=True)
        if sess is None:
            return None, f"会话 `#{target_id}` 当前不在线或已退出，请发送 `/list` 查看活跃会话。"
        if refresh_live and sess.get("short_id") is not None:
            live = self.sessions.refresh_session_live(int(sess["short_id"]))
            if isinstance(live, dict):
                sess = live
        return sess, ""

    def _collect_reports(self, sessions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        reports: List[Dict[str, Any]] = []
        for sess in sessions:
            st = str(sess.get("status") or "idle")
            cid = str(sess.get("conversation_id") or "").strip()
            prog: Dict[str, Any] = {}
            if cid:
                try:
                    prog = extract_agent_progress_snapshot(
                        cid,
                        is_running=(st == "running"),
                        is_waiting=(st == "waiting_approval"),
                    )
                except Exception:
                    prog = {}
            reports.append(
                {
                    "short_id": sess["short_id"],
                    "session_key": sess.get("session_key"),
                    "project": sess.get("project"),
                    "cwd": sess.get("cwd"),
                    "status": st,
                    "title": sess.get("title"),
                    "conversation_id": cid,
                    "approval_hint": sess.get("approval_hint"),
                    "screen_snippet": sess.get("screen_snippet"),
                    "last_summary": sess.get("last_summary"),
                    "turn_count": prog.get("turn_count") or 0,
                    "turn_no": prog.get("turn_no") or 0,
                    "turn_status": prog.get("turn_status") or "",
                    "tool_count": prog.get("tool_count") or 0,
                    "intent": prog.get("intent") or sess.get("title") or "",
                    "latest_step": prog.get("latest_step") or "",
                    "edited_files": prog.get("edited_files") or [],
                    "outcome": prog.get("outcome") or "",
                    "brief_summary": prog.get("brief_summary") or "",
                    "thinking_preview": prog.get("thinking_preview") or "",
                    "error_text": prog.get("error_text") or "",
                }
            )
        return reports

    def _build_cockpit_card_for_state(
        self,
        open_id: str,
        *,
        tab: str = "live",
        sid: Optional[int] = None,
        selected_session: Optional[Dict[str, Any]] = None,
        sessions: Optional[List[Dict[str, Any]]] = None,
        refresh_all_sessions: bool = False,
        refresh_ops: bool = False,
        feedback: str = "",
        prompt_text: str = "",
        elapsed_sec: int = 0,
        is_final: bool = False,
        is_error: bool = False,
        reason: str = "",
        tail_text: Optional[str] = None,
        focus_progress: Optional[Dict[str, Any]] = None,
        stop_info: Optional[Dict[str, Any]] = None,
        target_turn: Optional[int] = None,
        page_start: Optional[int] = None,
        reports: Optional[List[Dict[str, Any]]] = None,
        ops_away_res: Optional[Dict[str, Any]] = None,
        ops_rc_res: Optional[Dict[str, Any]] = None,
        fetch_tail: bool = True,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        active_tab = (tab or "live").lower()
        if active_tab not in ("live", "global", "focus", "ctx", "raw", "ops"):
            active_tab = "live"

        focus_id = self._get_focus_id(open_id)
        is_live_cfg = os.path.abspath(self._config_path) == os.path.abspath(CONFIG_PATH)

        if sessions is not None:
            sess_list = [dict(s) for s in sessions]
        elif active_tab in ("global", "live") or refresh_all_sessions:
            sess_list = [dict(s) for s in self.sessions.get_active_sessions()]
        else:
            sess_list = [dict(s) for s in self.sessions.list_cached_active_sessions()]
            if not sess_list and selected_session is None and is_live_cfg:
                sess_list = [dict(s) for s in self.sessions.get_active_sessions()]

        sel: Optional[Dict[str, Any]] = dict(selected_session) if isinstance(selected_session, dict) else None
        if sel is None and sid is not None:
            found = next((s for s in sess_list if int(s["short_id"]) == int(sid)), None)
            if found is not None:
                sel = dict(found)
            else:
                got = self.sessions.get_session_by_id(sid, refresh=False)
                if isinstance(got, dict):
                    sel = dict(got)
        if sel is None and focus_id is not None:
            found_f = next((s for s in sess_list if int(s["short_id"]) == int(focus_id)), None)
            if found_f is not None:
                sel = dict(found_f)
            else:
                got_f = self.sessions.get_session_by_id(focus_id, refresh=False)
                if isinstance(got_f, dict):
                    sel = dict(got_f)
        if sel is None and sess_list:
            sel = dict(sess_list[0])

        if sel is not None and sel.get("short_id") is not None:
            sel_sid = int(sel["short_id"])
            replaced = False
            for idx, item in enumerate(sess_list):
                if int(item["short_id"]) == sel_sid:
                    sess_list[idx] = dict(sel)
                    replaced = True
                    break
            if not replaced:
                sess_list.append(dict(sel))
                sess_list.sort(key=lambda x: int(x["short_id"]))
        else:
            sel_sid = None

        ops_snap = self._get_global_ops_snapshot(refresh=refresh_ops)
        eff_away_res = ops_away_res if ops_away_res is not None else ops_snap.get("away_res")
        eff_rc_res = ops_rc_res if ops_rc_res is not None else ops_snap.get("rc_res")

        prog_val: Optional[Dict[str, Any]] = dict(focus_progress) if isinstance(focus_progress, dict) else None
        conv_view: Optional[Dict[str, Any]] = None
        rep_list: Optional[List[Dict[str, Any]]] = reports
        resolved_tail = tail_text

        cid = ""
        if sel is not None:
            cid = str(sel.get("conversation_id") or (stop_info.get("conversation_id") if stop_info else "") or "").strip()
            st = str(sel.get("status") or ("idle" if is_final else "idle"))
        else:
            st = "idle"

        if active_tab == "focus":
            if sel is not None:
                if prog_val is None and cid:
                    try:
                        prog_val = extract_agent_progress_snapshot(
                            cid,
                            is_running=(not is_final and st == "running"),
                            is_waiting=(not is_final and st == "waiting_approval"),
                            reply_limit=1650,
                        )
                    except Exception:
                        prog_val = {}
                if stop_info:
                    prog_val = dict(prog_val or {})
                    if not prog_val.get("user_prompt") and stop_info.get("intent"):
                        prog_val["user_prompt"] = str(stop_info["intent"])
                    if not prog_val.get("reply_full") and stop_info.get("outcome"):
                        prog_val["reply_full"] = str(stop_info["outcome"])
                    if not prog_val.get("steps") and stop_info.get("actions_summary"):
                        prog_val["steps"] = [{"kind": "tool", "text": str(stop_info["actions_summary"])}]
                if resolved_tail is None and fetch_tail:
                    ok_t, raw_t = self.sessions.fetch_live_tail(sel, max_lines=24)
                    resolved_tail = clean_terminal_tail(raw_t, max_lines=14) if (ok_t and raw_t) else ""

        elif active_tab == "ctx":
            if sel is not None and cid:
                is_active_work = st in ("running", "waiting_approval")
                try:
                    conv_view = load_conversation_view(
                        cid,
                        is_session_running=is_active_work,
                        target_turn=target_turn,
                        page_start=page_start,
                    )
                except Exception:
                    conv_view = None
            if resolved_tail is None and fetch_tail and sel is not None:
                total_n = int(conv_view.get("turn_count") or 0) if conv_view else 0
                sel_turn_obj = conv_view.get("selected_turn") if conv_view else None
                sel_no = int(sel_turn_obj["turn_no"]) if isinstance(sel_turn_obj, dict) else 0
                if total_n == 0 or sel_no == total_n:
                    ok_t, raw_t = self.sessions.fetch_live_tail(sel, max_lines=20)
                    resolved_tail = clean_terminal_tail(raw_t, max_lines=14) if (ok_t and raw_t) else ""

        elif active_tab == "raw":
            if resolved_tail is None and sel is not None:
                ok_t, raw_t = self.sessions.fetch_live_tail(sel, max_lines=45)
                if ok_t and raw_t:
                    resolved_tail = clean_terminal_tail(raw_t, max_lines=38)
                elif raw_t:
                    resolved_tail = f"(抓取失败: {raw_t})"
                else:
                    resolved_tail = "无法抓取会话终端输出"

        if active_tab in ("global", "live"):
            if rep_list is None:
                rep_list = self._collect_reports(sess_list)
            if active_tab == "live":
                rep_list = self._attach_live_finish_flags(rep_list)

        card = build_cockpit_card(
            tab=active_tab,
            sessions=sess_list,
            focus_id=focus_id,
            selected_session=sel,
            global_ops=ops_snap,
            watch_enabled=self._watch_enabled,
            periodic_sec=self._periodic_broadcast_sec,
            feedback=feedback,
            focus_progress=prog_val,
            prompt_text=prompt_text,
            elapsed_sec=elapsed_sec,
            is_final=is_final,
            is_error=is_error,
            reason=reason,
            tail_text=resolved_tail or "",
            conv_view=conv_view,
            reports=rep_list,
            ops_away_res=eff_away_res,
            ops_rc_res=eff_rc_res,
        )
        meta = {
            "tab": active_tab,
            "sid": sel_sid,
            "turn": target_turn,
            "page_start": page_start,
        }
        return card, meta

    def _run_remote_ops(
        self,
        subcmd: str,
        *,
        open_id: str = "",
        target_tab: str = "ops",
        selected_sid: Optional[int] = None,
        reply_message_id: str = "",
        chat_id: str = "",
        patch_message_id: str = "",
    ) -> None:
        sub = (subcmd or "").strip().lower()
        want_connect = sub in ("connect", "on", "start", "open", "enable", "连接", "开启", "打开", "启动", "启用")
        want_stop = sub in ("stop", "off", "close", "disconnect", "disable", "断开", "关闭", "停止", "停用", "下线")
        force_restart = sub in ("restart", "reconnect", "force", "reset", "重启", "重连", "强力重连", "强制", "重置")

        live_card_id = patch_message_id

        def _emit_prep(prep_feedback: str) -> None:
            nonlocal live_card_id
            prep_card, prep_meta = self._build_cockpit_card_for_state(
                open_id,
                tab=target_tab,
                sid=selected_sid,
                feedback=prep_feedback,
                fetch_tail=False,
            )
            if live_card_id:
                self._patch_cockpit_in_place(live_card_id, chat_id=chat_id, card=prep_card, meta=prep_meta)
            elif reply_message_id:
                _, new_id = self._emit_cockpit_bottom(
                    chat_id=chat_id,
                    reply_message_id=reply_message_id,
                    card=prep_card,
                    meta=prep_meta,
                )
                if new_id:
                    live_card_id = new_id

        if force_restart:
            _emit_prep("🔄 正在强制重连 `agy remote-control`（重置熔断并重启云端隧道）…")
            res = force_restart_remote_control(wait_sec=12.0)
        elif want_connect:
            _emit_prep("🔗 正在按需启动 `agy remote-control`（等待云端隧道握手）…")
            res = connect_remote_control(wait_sec=12.0)
        elif want_stop:
            res = stop_remote_control()
        else:
            res = get_remote_control_status(refresh=True)

        self._record_ops_cache(rc_res=res)
        rc_obj = res.get("remote_control") if isinstance(res.get("remote_control"), dict) else {}
        fb = str(res.get("message") or "").strip()
        if rc_obj.get("running") and rc_obj.get("cloud_connected") is True:
            portal = str(rc_obj.get("portal_url") or "https://antigravity.google.com/remote")
            if not fb:
                fb = "🟢 Remote 已连接"
            if "http" not in fb:
                fb = f"{fb} · [打开网页端 ↗]({portal})"
        elif not fb:
            if force_restart or want_connect or want_stop:
                fb = "✅ Remote 隧道状态已更新" if res.get("ok") else "⚠️ Remote 操作异常"
            elif rc_obj.get("status") == "degraded" or rc_obj.get("cloud_connected") is False:
                fb = "🟠 当前 Remote 隧道异常断连，可点击「🔄 重连 Remote」恢复"
            elif rc_obj.get("running"):
                fb = "🔵 当前 Remote 正在握手连接，可点击「🔌 断开 Remote」关闭"
            else:
                fb = "⚪ Remote 当前处于按需待命状态（闲置零后台轮询），需要时点「🔗 连接 Remote」即可"

        card, meta = self._build_cockpit_card_for_state(
            open_id,
            tab=target_tab,
            sid=selected_sid,
            ops_rc_res=res,
            feedback=fb,
            fetch_tail=(target_tab in ("focus", "ctx", "raw")),
        )
        if live_card_id:
            self._patch_cockpit_in_place(
                live_card_id,
                chat_id=chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        elif reply_message_id:
            self._emit_cockpit_bottom(
                chat_id=chat_id,
                reply_message_id=reply_message_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        else:
            self._emit_cockpit_bottom(
                chat_id=chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )

    def _run_away_ops(
        self,
        action: str,
        *,
        open_id: str = "",
        target_tab: str = "ops",
        selected_sid: Optional[int] = None,
        reply_message_id: str = "",
        chat_id: str = "",
        patch_message_id: str = "",
    ) -> None:
        res = away_mode_command(action, away_state_path=self._away_state_path)
        away_obj = res.get("away_mode") or {}
        if "enabled" in away_obj:
            self._set_away_mode_active(bool(away_obj.get("enabled")))
        self._record_ops_cache(away_res=res)
        fb = str(res.get("message") or ("✅ 离开模式状态已更新" if res.get("ok") else "⚠️ 离开模式操作异常"))
        card, meta = self._build_cockpit_card_for_state(
            open_id,
            tab=target_tab,
            sid=selected_sid,
            ops_away_res=res,
            feedback=fb,
            fetch_tail=(target_tab in ("focus", "ctx", "raw")),
        )
        if patch_message_id:
            self._patch_cockpit_in_place(
                patch_message_id,
                chat_id=chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        elif reply_message_id:
            self._emit_cockpit_bottom(
                chat_id=chat_id,
                reply_message_id=reply_message_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        else:
            self._emit_cockpit_bottom(
                chat_id=chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )

    def _handle_message_async(
        self,
        open_id: str,
        chat_id: str,
        message_id: str,
        msg_type: str,
        text: str,
    ) -> None:
        try:
            # 1. Check /pair first (works even before open_id is whitelisted)
            m_pair = _PAIR_CMD_RE.match(text or "")
            if m_pair:
                submitted = m_pair.group(1).strip()
                actor_key = open_id or chat_id or "anonymous"
                now_mono = time.monotonic()
                rate_limited = False
                with self._cfg_lock:
                    fail_cnt, first_fail_at = self._pair_failures.get(actor_key, (0, now_mono))
                    if (now_mono - first_fail_at) > 300.0:
                        fail_cnt = 0
                        first_fail_at = now_mono
                    if fail_cnt >= 5:
                        rate_limited = True
                        paired_ok = False
                    else:
                        expected = self.config.pairing_code
                        if expected and hmac.compare_digest(submitted, expected):
                            if open_id and open_id not in self.config.allowed_open_ids:
                                self.config.allowed_open_ids.append(open_id)
                            if chat_id:
                                self.config.owner_chat_id = chat_id
                            # Immediately rotate one-time pairing code so it cannot be replayed
                            self.config.pairing_code = generate_pairing_code()
                            self._pair_failures.clear()
                            self.config.save(self._config_path)
                            paired_ok = True
                        else:
                            self._pair_failures[actor_key] = (fail_cnt + 1, first_fail_at)
                            paired_ok = False
                masked_oid = f"{open_id[:6]}…{open_id[-4:]}" if len(open_id) > 10 else (open_id[:4] + "…" if open_id else "unknown")
                if rate_limited:
                    _LOG.warning("Rate-limited repeated failed pairing attempt from open_id=%s", masked_oid)
                    self._reply_text(
                        message_id,
                        "⛔ 配对失败次数过多，已临时锁定 5 分钟。请稍后在本机运行 `~/.gemini/feishu_bridge/agy-feishu pair-code` 查看最新配对码再试。",
                        chat_id=chat_id,
                    )
                    return
                if paired_ok:
                    _LOG.info("Paired new owner open_id=%s (one-time pairing code rotated)", masked_oid)
                    self._reply_text(
                        message_id,
                        f"✅ 配对成功！已将您的账号 ({open_id[:10]}…) 加入控制白名单，并已自动轮换一次性配对码。\n正在为您扫描本机活跃会话…",
                        chat_id=chat_id,
                    )
                    card, meta = self._build_cockpit_card_for_state(
                        open_id,
                        tab="global",
                        refresh_all_sessions=True,
                        refresh_ops=True,
                        feedback="✅ 配对成功，以下为本机 AGY 全局驾驶舱（可直接切换任意标签或设为焦点）：",
                    )
                    self._emit_cockpit_bottom(chat_id=chat_id, card=card, meta=meta)
                else:
                    _LOG.warning("Failed pairing attempt from open_id=%s", masked_oid)
                    self._reply_text(
                        message_id,
                        "❌ 配对码错误，请在本机终端运行 `~/.gemini/feishu_bridge/agy-feishu pair-code` 查看最新 6 位配对码。",
                        chat_id=chat_id,
                    )
                return

            # 2. Enforce open_id whitelist
            if not self._is_authorized(open_id):
                self._reply_text(
                    message_id,
                    "🔒 当前账号未绑定授权。请在本机启动后查看 6 位配对码，并向我发送 `/pair <6位配对码>` 完成绑定。",
                    chat_id=chat_id,
                )
                return

            # Remember owner's latest active chat_id for Watchdog / Stop hook pushes
            if chat_id:
                with self._cfg_lock:
                    if self.config.owner_chat_id != chat_id:
                        self.config.owner_chat_id = chat_id
                        self.config.save(self._config_path)

            if not text:
                if msg_type not in ("text", "post"):
                    self._reply_text(message_id, f"⚠️ 暂仅支持文本指令（收到 {msg_type} 消息）。发送 /help 查看菜单。", chat_id=chat_id)
                return

            self._dispatch_command_text(open_id, chat_id, message_id, text)
        except Exception as exc:
            _LOG.exception("Error handling message %s: %s", message_id, exc)
            self._reply_text(message_id, f"❌ 处理请求时发生异常: {exc}", chat_id=chat_id)

    def _dispatch_command_text(self, open_id: str, chat_id: str, message_id: str, raw_text: str) -> None:
        txt = raw_text.strip()
        low = txt.lower()

        # Global fleet briefing / list -> Unified Cockpit card (`global` tab) unconditionally listing every CLI
        if low in (
            "/report all",
            "/report full",
            "/list all",
            "全部汇报",
            "全量汇报",
            "全部进展",
            "展开全部",
            "/list",
            "/ls",
            "ls",
            "状态",
            "列表",
            "/status",
            "status",
            "/report",
            "report",
            "/brief",
            "brief",
            "汇报",
            "汇报状态",
            "汇报进展",
            "汇报进度",
            "汇报状况",
            "进展汇报",
            "进度汇报",
            "状况汇报",
            "状态汇报",
            "汇总状态",
            "总体进度",
            "总览",
            "progress",
        ):
            self._build_and_send_status_report(open_id, chat_id=chat_id, reply_message_id=message_id)
            return

        # Global Live Multi-Agent Monitoring & Periodic Push commands
        m_live = re.match(r"^/(?:live|realtime|rt)(?:\s+(.*))?$", txt, re.IGNORECASE)
        m_periodic_cn = re.match(
            r"^(?:开启|打开|关闭|停止|取消)?定时汇报(?:\s+(.*))?$|^每([一二两三四五十\d]+\s*(?:分|分钟|秒|秒钟|m|s))汇报$",
            txt,
            re.IGNORECASE,
        )
        is_live_alias = low in ("实时", "全局实时", "实时监控", "看实时", "监控", "全局监控", "开启全局实时", "关闭全局实时", "realtime", "live")
        if m_live or m_periodic_cn or is_live_alias:
            fb_live = ""
            if is_live_alias:
                if "开启" in txt:
                    self._watch_enabled = True
                    fb_live = "📡 全局秒级实时监控已**开启**（所有运行中/待审批 AGY CLI 将每~2.5秒自动原位刷新）。"
                elif "关闭" in txt:
                    self._watch_enabled = False
                    self._stop_focus_tracker()
                    fb_live = "⏸️ 全局秒级实时已**关闭**（点「🔄 立即刷新」仍可随时更新，或开启定时汇报）。"
            elif m_periodic_cn:
                dur_str = (m_periodic_cn.group(2) or m_periodic_cn.group(1) or "").strip()
                if any(w in txt for w in ("关闭", "停止", "取消")):
                    self._periodic_broadcast_sec = 0
                    fb_live = "🔕 已关闭全局定时汇报（全部空闲时本就自动静默）。"
                else:
                    sec_val = _parse_periodic_interval_sec(dur_str) or 120
                    self._periodic_broadcast_sec = sec_val
                    self._last_periodic_broadcast_at = time.monotonic()
                    fb_live = (
                        f"🔔 已开启全局定时汇报（**{_fmt_periodic_label(sec_val)}**推送运行中/待审批实例进展；"
                        "全部空闲时自动静默，不刷屏）。"
                    )
            elif m_live:
                arg_l = (m_live.group(1) or "").strip()
                arg_low = arg_l.lower()
                if arg_low in ("on", "开启"):
                    self._watch_enabled = True
                    fb_live = "📡 全局秒级实时监控已**开启**（所有运行中/待审批 AGY 将每~2.5秒在卡片原位刷新）。"
                elif arg_low in ("off", "关闭"):
                    self._watch_enabled = False
                    self._stop_focus_tracker()
                    fb_live = "⏸️ 全局秒级实时监控已**关闭**（不会每秒刷屏；点「🔄 立即刷新」可手动拉取）。"
                elif arg_low in ("periodic off", "timer off", "定时关闭"):
                    self._periodic_broadcast_sec = 0
                    fb_live = "🔕 已关闭全局定时汇报。"
                elif arg_low in ("status", "状态"):
                    st_lbl = "开启" if self._watch_enabled else "关闭"
                    per_s = _fmt_periodic_label(self._periodic_broadcast_sec)
                    fb_live = f"📡 全局实时:**{st_lbl}** · 定时推报:**{per_s}**（支持 `/live 2m`、`/live off`）。"
                elif arg_l:
                    sec_val = _parse_periodic_interval_sec(arg_l)
                    if sec_val is not None:
                        self._periodic_broadcast_sec = sec_val
                        self._last_periodic_broadcast_at = time.monotonic()
                        fb_live = (
                            f"🔔 已设置全局定时汇报为 **{_fmt_periodic_label(sec_val)}**"
                            "（仅在有运行中/待审批实例时自动推送新卡，全部空闲时静默）。"
                        )

            self._build_and_send_global_live(
                open_id,
                chat_id=chat_id,
                reply_message_id=message_id,
                feedback=fb_live,
            )
            return

        m_watch = re.match(r"^/(?:watch|stream)(?:\s+(.*))?$", txt, re.IGNORECASE)
        if m_watch or txt in ("开启实时流", "关闭实时流", "实时流开启", "实时流关闭"):
            raw_arg_w = (m_watch.group(1) or "").strip() if m_watch else ("off" if "关" in txt else "on")
            arg_w = raw_arg_w.lower()
            sec_w = _parse_periodic_interval_sec(raw_arg_w) if raw_arg_w else None
            if sec_w is not None:
                self._periodic_broadcast_sec = sec_w
                self._last_periodic_broadcast_at = time.monotonic()
                self._build_and_send_global_live(
                    open_id,
                    chat_id=chat_id,
                    reply_message_id=message_id,
                    feedback=f"🔔 已开启全局定时进展汇报：**{_fmt_periodic_label(sec_w)}**（仅在有运行中/待审批实例时推送）。",
                )
                return
            if arg_w in ("off", "关闭"):
                self._watch_enabled = False
                self._stop_focus_tracker()
                fb = "⏸️ 自动实时流已**关闭**（停止每2秒自动刷屏，点「🔄 刷新」仍可手动更新；点下方按钮或发 `/watch on` 可重新开启）。"
            elif arg_w in ("status", "状态"):
                st_lbl = "开启" if self._watch_enabled else "关闭"
                fb = f"📡 当前自动实时流状态：**{st_lbl}** · 定时推报：**{_fmt_periodic_label(self._periodic_broadcast_sec)}**（发 `/watch on|off` 或 `/live 2m` 调整）。"
            else:
                self._watch_enabled = True
                fb = "📡 自动实时流已**开启**：运行中或待审批会话将每~2秒自动在当前卡片原位刷新进度与最终结果。"
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="focus",
                feedback=fb,
                fetch_tail=True,
            )
            emitted_ok, card_msg_id = self._emit_cockpit_bottom(
                chat_id=chat_id,
                reply_message_id=message_id,
                card=card,
                meta=meta,
            )
            if emitted_ok and self._watch_enabled and card_msg_id and meta.get("sid") is not None:
                fsess = self.sessions.get_session_by_id(int(meta["sid"]), refresh=False)
                if fsess and fsess.get("status") in ("running", "waiting_approval"):
                    self._ensure_focus_tracker(
                        fsess,
                        open_id=open_id,
                        chat_id=chat_id or self._get_owner_chat_id(),
                        card_msg_id=card_msg_id,
                        attached_running=True,
                    )
            return

        if low in ("/help", "help", "帮助", "菜单", "?", "？"):
            fid = self._get_focus_id(open_id)
            fsess = self.sessions.get_session_by_id(fid, refresh=False) if fid is not None else None
            rc_snap = self._get_global_ops_snapshot(refresh=False).get("remote_control")
            self._reply_card(message_id, build_help_card(fsess, remote_control=rc_snap), chat_id=chat_id)
            return

        # Focus / Next CLI / Ops Cockpit quick commands (supports both typed text & Bot Menu `发送文字消息`)
        if low in ("/focus", "focus", "焦点", "当前焦点", "焦点状态", "看焦点"):
            fid = self._get_focus_id(open_id)
            sess: Optional[Dict[str, Any]] = None
            fb = ""
            if fid is not None:
                sess, err = self._resolve_target_session(fid, open_id, allow_focus_fallback=False, refresh_live=True)
                if sess is None and err:
                    fb = f"⚠️ {err}"
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="focus",
                sid=fid,
                selected_session=sess,
                refresh_all_sessions=True,
                feedback=fb,
            )
            emitted_ok, card_msg_id = self._emit_cockpit_bottom(
                chat_id=chat_id,
                reply_message_id=message_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
            if emitted_ok and self._watch_enabled and card_msg_id and meta.get("sid") is not None:
                track_sess = sess or self.sessions.get_session_by_id(int(meta["sid"]), refresh=False)
                if track_sess and track_sess.get("status") in ("running", "waiting_approval"):
                    self._ensure_focus_tracker(
                        track_sess,
                        open_id=open_id,
                        chat_id=chat_id or self._get_owner_chat_id() or open_id,
                        card_msg_id=card_msg_id,
                        attached_running=True,
                    )
            return

        if low in ("/next", "next", "下一个", "下一个 cli", "下一个cli", "切换下一个", "切下一个"):
            cur_sid = self._get_focus_id(open_id)
            sess_list = self.sessions.get_active_sessions()
            ordered = sorted(sess_list, key=lambda s: int(s["short_id"]))
            if not ordered:
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="global",
                    sessions=[],
                    reports=[],
                    feedback="⚠️ 当前没有可切换的活跃 AGY 会话",
                )
                self._emit_cockpit_bottom(chat_id=chat_id, reply_message_id=message_id, card=card, meta=meta, open_id_fallback=open_id)
                return
            next_sess = next((s for s in ordered if cur_sid is not None and int(s["short_id"]) > int(cur_sid)), None) or ordered[0]
            self._switch_cockpit_to_session(
                open_id,
                chat_id,
                "",
                int(next_sess["short_id"]),
                "focus",
                feedback_prefix="⏭️ 已切换并聚焦下一个 CLI",
                patch_self=False,
                sessions_snapshot=ordered,
            )
            return

        if low in ("/ops", "ops", "/panel", "panel", "运维", "运维面板", "控制面板", "远程运维"):
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="ops",
                refresh_all_sessions=True,
                refresh_ops=True,
                fetch_tail=False,
            )
            self._emit_cockpit_bottom(chat_id=chat_id, reply_message_id=message_id, card=card, meta=meta, open_id_fallback=open_id)
            return

        # /remote or /rc (and safe Chinese voice aliases for On-Demand connect / disconnect)
        m_remote = re.match(r"^/(?:remote|rc)(?:\s+(.*))?$", txt, re.IGNORECASE)
        if m_remote:
            sub = (m_remote.group(1) or "").strip()
            self._run_remote_ops(sub, open_id=open_id, reply_message_id=message_id, chat_id=chat_id)
            return
        if re.match(r"^(?:开启|打开|启用|启动|连接)\s*(?:agy\s*)?remote(?:\s*control)?$", txt, re.IGNORECASE):
            self._run_remote_ops("connect", open_id=open_id, reply_message_id=message_id, chat_id=chat_id)
            return
        if re.match(r"^(?:关闭|断开|停止|停用)\s*(?:agy\s*)?remote(?:\s*control)?$", txt, re.IGNORECASE):
            self._run_remote_ops("stop", open_id=open_id, reply_message_id=message_id, chat_id=chat_id)
            return
        if (
            re.match(r"^(?:强制)?(?:重启|刷新|重连|恢复)\s*(?:agy\s*)?remote(?:\s*control)?$", txt, re.IGNORECASE)
            or re.match(r"^(?:agy\s*)?remote(?:\s*control)?\s*(?:断了|断连|断联|连不上|离线|挂了)$", txt, re.IGNORECASE)
        ):
            self._run_remote_ops("restart", open_id=open_id, reply_message_id=message_id, chat_id=chat_id)
            return
        if re.match(r"^(?:查看|检查)?\s*(?:agy\s*)?remote(?:\s*control)?\s*(?:状态|检查)?$", txt, re.IGNORECASE):
            self._run_remote_ops("status", open_id=open_id, reply_message_id=message_id, chat_id=chat_id)
            return

        # /away, /离开, /回来 (and safe Chinese Away Mode phrases)
        m_away = re.match(r"^/(away|离开|回来)(?:\s+(.*))?$", txt, re.IGNORECASE)
        if m_away:
            cmd_kw = m_away.group(1).lower()
            arg = (m_away.group(2) or "").strip().lower()
            if cmd_kw == "回来":
                act = "exit"
            elif arg in ("off", "disable", "exit", "stop", "关闭", "退出", "回来"):
                act = "exit"
            elif arg in ("status", "状态", "info"):
                act = "status"
            elif arg in ("check", "verify", "检查", "巡检"):
                act = "check"
            else:
                act = "enter"
            self._run_away_ops(act, open_id=open_id, reply_message_id=message_id, chat_id=chat_id)
            return
        if re.match(r"^(?:开启|打开|启用|启动)\s*离开模式$", txt) or re.match(r"^离开模式\s*(?:开启|打开)?$", txt):
            self._run_away_ops("enter", open_id=open_id, reply_message_id=message_id, chat_id=chat_id)
            return
        if re.match(r"^(?:关闭|退出|结束|停止)\s*离开模式$", txt) or txt in ("我回来了", "已回到电脑旁"):
            self._run_away_ops("exit", open_id=open_id, reply_message_id=message_id, chat_id=chat_id)
            return
        if re.match(r"^(?:查看|检查)?\s*离开模式\s*(?:状态|检查|巡检)$", txt) or txt == "检查离开模式":
            self._run_away_ops("check", open_id=open_id, reply_message_id=message_id, chat_id=chat_id)
            return

        # /raw <#id> or 终端 <#id> -> Unified Cockpit on `raw` tab directly below user message
        m_raw = re.match(r"^(?:/raw|终端)\s*#?(\d+)?\s*$", txt, re.IGNORECASE)
        if m_raw:
            sid = int(m_raw.group(1)) if m_raw.group(1) else None
            sess, err = self._resolve_target_session(sid, open_id, refresh_live=True)
            if sess is None:
                self._reply_text(message_id, f"⚠️ {err}", chat_id=chat_id)
                return
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="raw",
                sid=int(sess["short_id"]),
                selected_session=sess,
                feedback=f"🖥️ 已抓取 `#{sess['short_id']} [{sess.get('project')}]` 实时终端画面",
            )
            self._emit_cockpit_bottom(chat_id=chat_id, reply_message_id=message_id, card=card, meta=meta)
            return

        # /t<turn> quick turn jump on current focus session
        m_turn_only = re.match(r"^/t(\d{1,5})\s*$", txt, re.IGNORECASE)
        if m_turn_only:
            turn_n = int(m_turn_only.group(1))
            sess, err = self._resolve_target_session(None, open_id, refresh_live=True)
            if sess is None:
                self._reply_text(message_id, f"⚠️ {err}", chat_id=chat_id)
                return
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="ctx",
                sid=int(sess["short_id"]),
                selected_session=sess,
                target_turn=turn_n,
                feedback=f"💬 已跳转至 `#{sess['short_id']}` 第 `T{turn_n}` 轮对话",
            )
            self._emit_cockpit_bottom(chat_id=chat_id, reply_message_id=message_id, card=card, meta=meta)
            return

        # /peek, /ctx, /history, /hist, /map or 看 <#id> [T#] / 上下文 / 历史
        m_ctx = re.match(r"^/(?:peek|ctx|history|hist|map)(?:\s+(.*))?$", txt, re.IGNORECASE)
        m_cn_ctx = (
            None
            if m_ctx
            else re.match(r"^(?:看|上下文|历史)\s*((?:#?\d+(?:\s+#?[Tt]?\d+)?|#?[Tt]\d+))?\s*$", txt)
        )
        if m_ctx or m_cn_ctx:
            raw_arg = (m_ctx.group(1) if m_ctx else m_cn_ctx.group(1)) or ""
            sid, turn_no = _parse_ctx_args(raw_arg)
            sess, err = self._resolve_target_session(sid, open_id, refresh_live=True)
            if sess is None:
                self._reply_text(message_id, f"⚠️ {err}", chat_id=chat_id)
                return
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="ctx",
                sid=int(sess["short_id"]),
                selected_session=sess,
                target_turn=turn_no,
            )
            self._emit_cockpit_bottom(chat_id=chat_id, reply_message_id=message_id, card=card, meta=meta)
            return

        # /use <#id> or 切换 #1 / 用 #1 -> set Focus AND immediately emit Cockpit `focus` card below!
        m_use = re.match(r"^(?:/use|切换|用)\s+#?(\d+)\s*$", txt, re.IGNORECASE)
        if m_use or re.match(r"^(?:切换|用)\s*#?(\d+)\s*$", txt):
            m_u = m_use or re.match(r"^(?:切换|用)\s*#?(\d+)\s*$", txt)
            assert m_u is not None
            sid = int(m_u.group(1))
            sess, err = self._resolve_target_session(sid, open_id, allow_focus_fallback=False, refresh_live=True)
            if sess is None:
                self._reply_text(message_id, f"⚠️ {err}", chat_id=chat_id)
                return
            self._set_focus_id(open_id, sid)
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="focus",
                sid=sid,
                selected_session=sess,
                feedback=f"🎯 已将默认焦点切换为 **#{sid} [{sess.get('project')}]**（现在直接发普通文字即可下发给它执行）",
            )
            emitted_ok, card_msg_id = self._emit_cockpit_bottom(
                chat_id=chat_id,
                reply_message_id=message_id,
                card=card,
                meta=meta,
            )
            if emitted_ok and self._watch_enabled and card_msg_id and sess.get("status") in ("running", "waiting_approval"):
                self._ensure_focus_tracker(
                    sess,
                    open_id=open_id,
                    chat_id=chat_id or self._get_owner_chat_id(),
                    card_msg_id=card_msg_id,
                    attached_running=True,
                )
            return

        # /send <#id> <prompt> -> inject AND emit ONE bottom Cockpit card (attached to Focus stream if watching focus)
        m_send = re.match(r"^/send(?:\s+(.*))?$", txt, re.IGNORECASE | re.DOTALL)
        if m_send:
            arg = (m_send.group(1) or "").strip()
            sid, cmd_text = _parse_id_and_rest(arg)
            if sid is None or not cmd_text:
                self._reply_text(message_id, "用法: `/send <#id> <指令内容>`（例如 `/send #1 运行 pytest`）", chat_id=chat_id)
                return
            sess, err = self._resolve_target_session(sid, open_id, allow_focus_fallback=False)
            if sess is None:
                self._reply_text(message_id, f"⚠️ {err}", chat_id=chat_id)
                return
            ok, msg = send_text_and_enter(sess, cmd_text)
            if ok:
                sid_num = int(sess["short_id"])
                self.sessions.mark_dispatched(sid_num)
                live_sess = dict(sess)
                live_sess["status"] = "running"
                preview = cmd_text[:80] + ("…" if len(cmd_text) > 80 else "")
                fb = f"✅ 已下发至 `#{sid_num} [{sess.get('project')}]`：{preview}"
                chat_target = chat_id or self._get_owner_chat_id()
                cid_s = str(live_sess.get("conversation_id") or "").strip()
                prog: Dict[str, Any] = {}
                if cid_s:
                    try:
                        prog = extract_agent_progress_snapshot(cid_s, is_running=True, reply_limit=1650)
                    except Exception:
                        prog = {}
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="focus",
                    sid=sid_num,
                    selected_session=live_sess,
                    feedback=fb,
                    prompt_text=cmd_text,
                    elapsed_sec=0,
                    is_final=False,
                    focus_progress=prog,
                    fetch_tail=False,
                )
                emitted_ok, card_msg_id = self._emit_cockpit_bottom(
                    chat_id=chat_target,
                    reply_message_id=message_id,
                    card=card,
                    meta=meta,
                )
                fid = self._get_focus_id(open_id)
                if emitted_ok and self._watch_enabled and fid is not None and sid_num == int(fid):
                    self._start_focus_stream(
                        live_sess,
                        cmd_text,
                        chat_target,
                        open_id=open_id,
                        card_msg_id=card_msg_id,
                        focus_progress=prog,
                    )
            else:
                self._reply_text(message_id, f"❌ 注入失败 (#{sess['short_id']}): {msg}", chat_id=chat_id)
            return

        # /ok <#id> (or /yes)
        m_ok = re.match(r"^/(ok|yes)(?:\s+(.*))?$", txt, re.IGNORECASE)
        if m_ok:
            subcmd = m_ok.group(1).lower()
            sid, rest = _parse_id_and_rest(m_ok.group(2) or "")
            sess, err = self._resolve_target_session(sid, open_id)
            if sess is None:
                self._reply_text(message_id, f"⚠️ {err}", chat_id=chat_id)
                return
            force_y = (subcmd == "yes") or ("y" in rest.lower())
            ok, detail = send_approve(sess, force_y=force_y)
            if ok:
                sid_num = int(sess["short_id"])
                self.sessions.mark_dispatched(sid_num)
                time.sleep(0.12)
                live_s = self.sessions.refresh_session_live(sid_num)
                if isinstance(live_s, dict):
                    sess = live_s
                elif sess.get("status") == "waiting_approval":
                    sess = dict(sess)
                    sess["status"] = "running"
                fb = f"✅ 已向 `#{sid_num} [{sess.get('project')}]` 发送批准指令 ({detail})"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="focus",
                    sid=sid_num,
                    selected_session=sess,
                    feedback=fb,
                )
                chat_target = chat_id or self._get_owner_chat_id()
                emitted_ok, card_msg_id = self._emit_cockpit_bottom(
                    chat_id=chat_target,
                    reply_message_id=message_id,
                    card=card,
                    meta=meta,
                )
                fid = self._get_focus_id(open_id)
                if emitted_ok and self._watch_enabled and fid is not None and sid_num == int(fid) and card_msg_id:
                    self._start_focus_stream(
                        sess,
                        "",
                        chat_target,
                        open_id=open_id,
                        card_msg_id=card_msg_id,
                        attached_running=True,
                    )
            else:
                self._reply_text(message_id, f"❌ 批准发送失败 (#{sess['short_id']}): {detail}", chat_id=chat_id)
            return

        # /no <#id>
        m_no = re.match(r"^/no(?:\s+(.*))?$", txt, re.IGNORECASE)
        if m_no:
            sid, rest = _parse_id_and_rest(m_no.group(1) or "")
            sess, err = self._resolve_target_session(sid, open_id)
            if sess is None:
                self._reply_text(message_id, f"⚠️ {err}", chat_id=chat_id)
                return
            ok, detail = send_reject(sess, force_n=("n" in rest.lower()))
            if ok:
                sid_num = int(sess["short_id"])
                time.sleep(0.08)
                live_s = self.sessions.refresh_session_live(sid_num)
                if isinstance(live_s, dict):
                    sess = live_s
                fb = f"🚫 已向 `#{sid_num} [{sess.get('project')}]` 发送拒绝信号 ({detail})"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="focus",
                    sid=sid_num,
                    selected_session=sess,
                    feedback=fb,
                )
                self._emit_cockpit_bottom(chat_id=chat_id, reply_message_id=message_id, card=card, meta=meta)
            else:
                self._reply_text(message_id, f"❌ 拒绝发送失败 (#{sess['short_id']}): {detail}", chat_id=chat_id)
            return

        # /stop <#id> or /ctrlc <#id>
        m_stop = re.match(r"^/(stop|ctrlc)(?:\s+(.*))?$", txt, re.IGNORECASE)
        if m_stop:
            subcmd = m_stop.group(1).lower()
            sid, rest = _parse_id_and_rest(m_stop.group(2) or "")
            sess, err = self._resolve_target_session(sid, open_id)
            if sess is None:
                self._reply_text(message_id, f"⚠️ {err}", chat_id=chat_id)
                return
            use_ctrlc = (subcmd == "ctrlc") or any(w in rest.lower() for w in ("ctrlc", "ctrl-c", "force", "c"))
            ok, detail = send_interrupt(sess, ctrl_c=use_ctrlc)
            if ok:
                sid_num = int(sess["short_id"])
                time.sleep(0.08)
                live_s = self.sessions.refresh_session_live(sid_num)
                if isinstance(live_s, dict):
                    sess = live_s
                fb = f"🛑 已向 `#{sid_num} [{sess.get('project')}]` 发送中断信号 ({detail})"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="focus",
                    sid=sid_num,
                    selected_session=sess,
                    feedback=fb,
                )
                self._emit_cockpit_bottom(chat_id=chat_id, reply_message_id=message_id, card=card, meta=meta)
            else:
                self._reply_text(message_id, f"❌ 中断发送失败 (#{sess['short_id']}): {detail}", chat_id=chat_id)
            return

        # /new <dir_path> <initial_prompt>
        m_new = re.match(r"^/new(?:\s+(.*))?$", txt, re.IGNORECASE | re.DOTALL)
        if m_new:
            dir_arg, prompt_arg = _parse_new_args(m_new.group(1) or "")
            if not dir_arg:
                self._reply_text(message_id, "用法: `/new <目录路径> <初始指令>`\n示例: `/new ~/Work/agy-dashboard 检查最新测试`", chat_id=chat_id)
                return
            prep_card, prep_meta = self._build_cockpit_card_for_state(
                open_id,
                tab="ops",
                feedback=f"🚀 正在 iTerm2 中打开新标签页并启动 `agy` (`{dir_arg}`)…",
                fetch_tail=False,
            )
            _, init_msg_id = self._emit_cockpit_bottom(
                chat_id=chat_id,
                reply_message_id=message_id,
                card=prep_card,
                meta=prep_meta,
            )
            ok, info, detail = launch_new_iterm_agy(dir_arg, prompt_arg)
            if not info:
                self._reply_text(message_id, f"❌ 启动失败: {detail}", chat_id=chat_id)
                return
            reg = self.sessions.register_or_lookup_launched(info)
            new_sid = int(reg["short_id"])
            self._set_focus_id(open_id, new_sid)
            prefix = "✅" if ok else "⚠️"
            done_card, done_meta = self._build_cockpit_card_for_state(
                open_id,
                tab="focus",
                sid=new_sid,
                selected_session=reg,
                feedback=f"{prefix} 新会话 **#{new_sid} [{reg.get('project')}]**: {detail} · 已自动设为当前焦点",
                prompt_text=prompt_arg,
            )
            if init_msg_id:
                self._patch_cockpit_in_place(init_msg_id, chat_id=chat_id, card=done_card, meta=done_meta)
            else:
                self._emit_cockpit_bottom(chat_id=chat_id, reply_message_id=message_id, card=done_card, meta=done_meta)
            return

        # Unknown slash command safeguard (prevent accidental injection into agy)
        if txt.startswith("/"):
            first_tok = txt.split(None, 1)[0]
            self._reply_text(message_id, f"❓ 未识别的命令 `{first_tok}`。发送 `/help` 查看支持命令，或使用 `/send <#id> {txt}` 显式透传斜杠命令。", chat_id=chat_id)
            return

        # Plain text without `/` -> inject into focused session AND emit ONE Living Cockpit Card directly below!
        sess, err = self._resolve_target_session(None, open_id, allow_focus_fallback=True)
        if sess is None:
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="global",
                refresh_all_sessions=True,
                feedback=f"⚠️ {err} 请点下方「🎯 设为焦点」选择目标后再发指令。",
            )
            self._emit_cockpit_bottom(chat_id=chat_id, reply_message_id=message_id, card=card, meta=meta)
            return

        ok, detail = send_text_and_enter(sess, txt)
        if ok:
            sid_num = int(sess["short_id"])
            self.sessions.mark_dispatched(sid_num)
            live_sess = dict(sess)
            live_sess["status"] = "running"
            preview = txt[:80] + ("…" if len(txt) > 80 else "")
            fb = f"✅ 已下发至 `#{sid_num} [{sess.get('project')}]`：{preview}"
            chat_target = chat_id or self._get_owner_chat_id()
            cid_s = str(live_sess.get("conversation_id") or "").strip()
            prog: Dict[str, Any] = {}
            if cid_s:
                try:
                    prog = extract_agent_progress_snapshot(cid_s, is_running=True, reply_limit=1650)
                except Exception:
                    prog = {}
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="focus",
                sid=sid_num,
                selected_session=live_sess,
                feedback=fb,
                prompt_text=txt,
                elapsed_sec=0,
                is_final=False,
                focus_progress=prog,
                fetch_tail=False,
            )
            emitted_ok, card_msg_id = self._emit_cockpit_bottom(
                chat_id=chat_target,
                reply_message_id=message_id,
                card=card,
                meta=meta,
            )
            if emitted_ok and self._watch_enabled:
                self._start_focus_stream(
                    live_sess,
                    txt,
                    chat_target,
                    open_id=open_id,
                    card_msg_id=card_msg_id,
                    focus_progress=prog,
                )
        else:
            self._reply_text(message_id, f"❌ 下发失败 (#{sess['short_id']}): {detail}", chat_id=chat_id)

    def _handle_card_action_async(
        self,
        open_id: str,
        open_chat_id: str,
        open_message_id: str,
        value: Dict[str, Any],
    ) -> None:
        try:
            cmd = str(value.get("cmd") or "").strip().lower()
            sid_raw = value.get("sid")
            sid = int(sid_raw) if sid_raw is not None else None

            if open_chat_id:
                with self._cfg_lock:
                    if self.config.owner_chat_id != open_chat_id:
                        self.config.owner_chat_id = open_chat_id
                        self.config.save(self._config_path)

            with self._cockpit_lock:
                cur_c = dict(self._cockpit_state) if self._cockpit_state else None
            cur_tab_for_msg = (
                str(cur_c.get("tab") or "focus")
                if (cur_c and open_message_id and cur_c.get("message_id") == open_message_id)
                else ""
            )
            cur_sid_for_msg = cur_c.get("sid") if (cur_c and open_message_id and cur_c.get("message_id") == open_message_id) else None

            if cmd == "cockpit":
                target_tab = str(value.get("tab") or "live").lower()
                turn_val = int(value["turn"]) if value.get("turn") is not None else None
                page_val = int(value["p"]) if value.get("p") is not None else None
                sel_sess: Optional[Dict[str, Any]] = None
                fb = ""
                if sid is not None and target_tab in ("focus", "ctx", "raw"):
                    sel_sess, err = self._resolve_target_session(
                        sid,
                        open_id,
                        allow_focus_fallback=False,
                        refresh_live=True,
                    )
                    if sel_sess is None and err:
                        fb = f"⚠️ {err}"
                fresh_sess_list: Optional[List[Dict[str, Any]]] = None
                raw_reps: Optional[List[Dict[str, Any]]] = None
                if target_tab in ("global", "live"):
                    fresh_sess_list = self.sessions.get_active_sessions()
                    raw_reps = self._collect_reports(fresh_sess_list)
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab=target_tab,
                    sid=sid,
                    selected_session=sel_sess,
                    sessions=fresh_sess_list,
                    reports=raw_reps,
                    refresh_all_sessions=(target_tab in ("global", "live")),
                    refresh_ops=(target_tab == "ops"),
                    feedback=fb,
                    target_turn=turn_val,
                    page_start=page_val,
                )
                patched_ok, used_msg_id = self._patch_cockpit_in_place(
                    open_message_id,
                    chat_id=open_chat_id,
                    card=card,
                    meta=meta,
                )
                if patched_ok:
                    if target_tab == "live" and fresh_sess_list is not None and raw_reps is not None:
                        self._sync_live_snapshot_state(self._attach_live_finish_flags(raw_reps))
                    elif target_tab == "focus" and self._watch_enabled and used_msg_id and meta.get("sid") is not None:
                        track_sess = sel_sess or self.sessions.get_session_by_id(int(meta["sid"]), refresh=False)
                        if track_sess and track_sess.get("status") in ("running", "waiting_approval"):
                            self._ensure_focus_tracker(
                                track_sess,
                                open_id=open_id,
                                chat_id=open_chat_id or self._get_owner_chat_id(),
                                card_msg_id=used_msg_id,
                                attached_running=True,
                            )
                return

            if cmd in ("list", "report"):
                if value.get("patch") == 0:
                    self._build_and_send_status_report(open_id, chat_id=open_chat_id)
                else:
                    self._build_and_send_status_report(
                        open_id,
                        chat_id=open_chat_id,
                        patch_message_id=open_message_id,
                    )
                return

            if cmd == "live_refresh":
                if self._refresh_global_live_once(
                    force_patch=True,
                    target_msg_id=open_message_id,
                    open_id=open_id,
                    chat_id=open_chat_id,
                ):
                    return
                self._build_and_send_global_live(
                    open_id,
                    chat_id=open_chat_id,
                    patch_message_id=open_message_id,
                    feedback="🔄 已刷新全局实时监控视图",
                )
                return

            if cmd == "periodic_toggle":
                if self._periodic_broadcast_sec > 0:
                    self._periodic_broadcast_sec = 0
                    fb = "🔕 全局定时进展推送已**关闭**（不会每隔几分钟推送新卡片；秒级原位刷新可单独控制）。"
                else:
                    self._periodic_broadcast_sec = 120
                    self._last_periodic_broadcast_at = time.monotonic()
                    fb = "🔔 全局定时进展推送已**开启（每 2 分钟）**：仅当有 AGY 运行中或待审批时自动推送新卡，全部空闲时保持静默。"
                target_tab = cur_tab_for_msg if cur_tab_for_msg in ("live", "global", "focus", "ctx", "raw", "ops") else "live"
                sel_sid = sid if sid is not None else (cur_sid_for_msg if cur_sid_for_msg is not None else self._get_focus_id(open_id))
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab=target_tab,
                    sid=sel_sid,
                    refresh_all_sessions=(target_tab in ("global", "live")),
                    feedback=fb,
                )
                self._patch_cockpit_in_place(
                    open_message_id,
                    chat_id=open_chat_id,
                    card=card,
                    meta=meta,
                )
                return

            if cmd == "ops_refresh":
                aw_res = away_mode_command("status", away_state_path=self._away_state_path)
                aw_obj = aw_res.get("away_mode") or {}
                if "enabled" in aw_obj:
                    self._set_away_mode_active(bool(aw_obj.get("enabled")))
                rc_res = get_remote_control_status(refresh=True)
                self._record_ops_cache(away_res=aw_res, rc_res=rc_res)
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="ops",
                    sid=sid if sid is not None else cur_sid_for_msg,
                    ops_away_res=aw_res,
                    ops_rc_res=rc_res,
                    feedback="🔄 已刷新离开模式与 Remote 实时状态",
                    fetch_tail=False,
                )
                self._patch_cockpit_in_place(open_message_id, chat_id=open_chat_id, card=card, meta=meta)
                return

            if cmd in ("remote_status", "remote_connect", "remote_stop", "remote_restart"):
                sub_map = {
                    "remote_status": "status",
                    "remote_connect": "connect",
                    "remote_stop": "stop",
                    "remote_restart": "restart",
                }
                sub = sub_map[cmd]
                target_tab = (
                    cur_tab_for_msg
                    if (cmd != "remote_status" and cur_tab_for_msg in ("live", "global", "focus", "ctx", "raw", "ops") and value.get("patch", 1))
                    else "ops"
                )
                sel_sid = sid if sid is not None else cur_sid_for_msg
                self._run_remote_ops(
                    sub,
                    open_id=open_id,
                    target_tab=target_tab,
                    selected_sid=sel_sid,
                    chat_id=open_chat_id,
                    patch_message_id=open_message_id if value.get("patch", 1) else "",
                )
                return

            if cmd in ("away_status", "away_check", "away_enter", "away_exit"):
                act_map = {
                    "away_status": "status",
                    "away_check": "check",
                    "away_enter": "enter",
                    "away_exit": "exit",
                }
                target_tab = (
                    cur_tab_for_msg
                    if (cmd in ("away_enter", "away_exit") and cur_tab_for_msg in ("live", "global", "focus", "ctx", "raw", "ops"))
                    else "ops"
                )
                sel_sid = sid if sid is not None else cur_sid_for_msg
                self._run_away_ops(
                    act_map[cmd],
                    open_id=open_id,
                    target_tab=target_tab,
                    selected_sid=sel_sid,
                    chat_id=open_chat_id,
                    patch_message_id=open_message_id if value.get("patch", 1) else "",
                )
                return

            if cmd == "watch_toggle":
                self._watch_enabled = not self._watch_enabled
                if not self._watch_enabled:
                    self._stop_focus_tracker()
                    fb = "⏸️ 秒级自动实时已切换为 **关闭**（不再每2秒自动刷新，点「🔄 立即刷新」仍可手动更新）"
                else:
                    fb = "📡 秒级自动实时已切换为 **开启**（运行中或待审批会话将每~2.5秒在当前卡片原位自动更新进度）"
                target_tab = cur_tab_for_msg or "live"
                sel_sid = sid if sid is not None else (cur_sid_for_msg if cur_sid_for_msg is not None else self._get_focus_id(open_id))
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab=target_tab,
                    sid=sel_sid,
                    refresh_all_sessions=(target_tab in ("global", "live")),
                    feedback=fb,
                )
                patched_ok, used_msg_id = self._patch_cockpit_in_place(
                    open_message_id,
                    chat_id=open_chat_id,
                    card=card,
                    meta=meta,
                )
                if patched_ok:
                    if self._watch_enabled and target_tab == "focus" and used_msg_id and meta.get("sid") is not None:
                        track_sess = self.sessions.get_session_by_id(int(meta["sid"]), refresh=False)
                        if track_sess and track_sess.get("status") in ("running", "waiting_approval"):
                            self._ensure_focus_tracker(
                                track_sess,
                                open_id=open_id,
                                chat_id=open_chat_id or self._get_owner_chat_id(),
                                card_msg_id=used_msg_id,
                                attached_running=True,
                            )
                return

            if cmd == "focus_refresh":
                if self._refresh_focus_tracker_once(force_patch=True, target_msg_id=open_message_id):
                    return
                sel_sid = sid if sid is not None else (cur_sid_for_msg if cur_sid_for_msg is not None else self._get_focus_id(open_id))
                sess: Optional[Dict[str, Any]] = None
                fb = "🔄 已刷新驾驶舱实时视图"
                if sel_sid is not None:
                    sess, err = self._resolve_target_session(sel_sid, open_id, allow_focus_fallback=False, refresh_live=True)
                    if sess is None and err:
                        fb = f"⚠️ {err}"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="focus",
                    sid=sel_sid,
                    selected_session=sess,
                    feedback=fb,
                )
                patched_ok, used_msg_id = self._patch_cockpit_in_place(
                    open_message_id,
                    chat_id=open_chat_id,
                    card=card,
                    meta=meta,
                )
                if patched_ok and self._watch_enabled and sess and used_msg_id and sess.get("status") in ("running", "waiting_approval"):
                    self._ensure_focus_tracker(
                        sess,
                        open_id=open_id,
                        chat_id=open_chat_id or self._get_owner_chat_id(),
                        card_msg_id=used_msg_id,
                        attached_running=True,
                    )
                return

            if cmd == "help":
                fid = self._get_focus_id(open_id)
                fsess = self.sessions.get_session_by_id(fid, refresh=False) if fid is not None else None
                rc_snap = self._get_global_ops_snapshot(refresh=False).get("remote_control")
                hcard = build_help_card(fsess, remote_control=rc_snap)
                if open_message_id and cur_tab_for_msg:
                    if not self._patch_card(open_message_id, hcard):
                        self._send_to_chat(open_chat_id, "interactive", hcard)
                else:
                    self._send_to_chat(open_chat_id, "interactive", hcard)
                return

            if cmd == "switch_select":
                opt_raw = value.get("option")
                if opt_raw in (None, ""):
                    opt_raw = value.get("sid") if value.get("sid") is not None else value.get("selected")
                try:
                    target_sid = int(str(opt_raw or "").strip().lstrip("#"))
                except ValueError:
                    return
                target_tab = str(value.get("tab") or cur_tab_for_msg or "focus").lower()
                if target_tab not in ("focus", "ctx", "raw"):
                    target_tab = "focus"
                self._switch_cockpit_to_session(
                    open_id,
                    open_chat_id,
                    open_message_id,
                    target_sid,
                    target_tab,
                    feedback_prefix="🔀 已从下拉列表切换并聚焦",
                    patch_self=bool(value.get("patch", 1)),
                )
                return

            if cmd == "switch_next":
                cur_sid = sid if sid is not None else (cur_sid_for_msg if cur_sid_for_msg is not None else self._get_focus_id(open_id))
                sess_list = self.sessions.list_cached_active_sessions()
                if len(sess_list) < 2:
                    sess_list = self.sessions.get_active_sessions()
                ordered = sorted(sess_list, key=lambda s: int(s["short_id"]))
                if not ordered:
                    card, meta = self._build_cockpit_card_for_state(
                        open_id,
                        tab="global",
                        sessions=[],
                        reports=[],
                        feedback="⚠️ 当前没有可切换的活跃 AGY 会话",
                    )
                    self._patch_cockpit_in_place(open_message_id, chat_id=open_chat_id, card=card, meta=meta)
                    return
                next_sess = None
                if cur_sid is not None:
                    next_sess = next((s for s in ordered if int(s["short_id"]) > int(cur_sid)), None)
                if next_sess is None:
                    next_sess = ordered[0]
                target_tab = str(value.get("tab") or cur_tab_for_msg or "focus").lower()
                if target_tab not in ("focus", "ctx", "raw"):
                    target_tab = "focus"
                self._switch_cockpit_to_session(
                    open_id,
                    open_chat_id,
                    open_message_id,
                    int(next_sess["short_id"]),
                    target_tab,
                    feedback_prefix="⏭️ 已切换到下一个 CLI",
                    patch_self=bool(value.get("patch", 1)),
                )
                return

            if sid is None:
                return

            sess, err = self._resolve_target_session(sid, open_id, allow_focus_fallback=False, refresh_live=(cmd in ("peek", "ctx", "raw", "use")))
            if sess is None:
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="global",
                    refresh_all_sessions=True,
                    feedback=f"⚠️ {err}",
                )
                self._patch_cockpit_in_place(open_message_id, chat_id=open_chat_id, card=card, meta=meta)
                return

            if cmd == "use":
                self._set_focus_id(open_id, sid)
                target_tab = cur_tab_for_msg if cur_tab_for_msg in ("live", "global", "focus", "ctx", "raw") else "focus"
                fb = f"🎯 已将当前焦点设为 **#{sid} [{sess.get('project')}]**（可直接发消息操控，无需 `/use`）"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab=target_tab,
                    sid=sid,
                    selected_session=sess,
                    refresh_all_sessions=(target_tab in ("global", "live")),
                    feedback=fb,
                )
                patched_ok, used_msg_id = self._patch_cockpit_in_place(
                    open_message_id,
                    chat_id=open_chat_id,
                    card=card,
                    meta=meta,
                )
                if patched_ok:
                    if target_tab == "focus" and self._watch_enabled and used_msg_id and sess.get("status") in ("running", "waiting_approval"):
                        self._ensure_focus_tracker(
                            sess,
                            open_id=open_id,
                            chat_id=open_chat_id or self._get_owner_chat_id(),
                            card_msg_id=used_msg_id,
                            attached_running=True,
                        )
                return

            if cmd in ("peek", "ctx", "raw"):
                turn_val = int(value["turn"]) if value.get("turn") is not None else None
                page_val = int(value["p"]) if value.get("p") is not None else None
                target_tab = "raw" if cmd == "raw" else "ctx"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab=target_tab,
                    sid=sid,
                    selected_session=sess,
                    target_turn=turn_val,
                    page_start=page_val,
                )
                if value.get("patch", 1) and open_message_id:
                    self._patch_cockpit_in_place(open_message_id, chat_id=open_chat_id, card=card, meta=meta)
                else:
                    self._emit_cockpit_bottom(chat_id=open_chat_id, card=card, meta=meta)
                return

            if cmd == "ok":
                ok, detail = send_approve(sess)
                if ok:
                    self.sessions.mark_dispatched(sid)
                    time.sleep(0.12)
                    live_s = self.sessions.refresh_session_live(sid)
                    if isinstance(live_s, dict):
                        sess = live_s
                    elif sess.get("status") == "waiting_approval":
                        sess = dict(sess)
                        sess["status"] = "running"
                fb = (
                    f"✅ 已批准执行 **#{sid} [{sess.get('project')}]** ({detail})"
                    if ok
                    else f"❌ 批准失败 (#{sid}): {detail}"
                )
                target_tab = cur_tab_for_msg if cur_tab_for_msg in ("live", "global", "focus", "ctx", "raw") else "focus"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab=target_tab,
                    sid=sid,
                    selected_session=sess,
                    refresh_all_sessions=(target_tab in ("global", "live")),
                    feedback=fb,
                )
                patched_ok, used_msg_id = self._patch_cockpit_in_place(open_message_id, chat_id=open_chat_id, card=card, meta=meta)
                if ok and target_tab == "focus" and self._watch_enabled and used_msg_id and sid == self._get_focus_id(open_id):
                    with self._focus_lock:
                        tr = self._focus_tracker
                        already_tracking = bool(
                            tr and not tr.get("finalized") and tr.get("card_message_id") == used_msg_id and int(tr.get("short_id") or -1) == sid
                        )
                    if not already_tracking:
                        self._start_focus_stream(
                            sess,
                            "",
                            open_chat_id,
                            open_id=open_id,
                            card_msg_id=used_msg_id,
                            attached_running=True,
                        )
                return

            if cmd == "no":
                ok, detail = send_reject(sess)
                if ok:
                    time.sleep(0.08)
                    live_s = self.sessions.refresh_session_live(sid)
                    if isinstance(live_s, dict):
                        sess = live_s
                fb = (
                    f"🚫 已拒绝执行 **#{sid} [{sess.get('project')}]** ({detail})"
                    if ok
                    else f"❌ 拒绝失败 (#{sid}): {detail}"
                )
                target_tab = cur_tab_for_msg if cur_tab_for_msg in ("live", "global", "focus", "ctx", "raw") else "focus"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab=target_tab,
                    sid=sid,
                    selected_session=sess,
                    refresh_all_sessions=(target_tab in ("global", "live")),
                    feedback=fb,
                )
                self._patch_cockpit_in_place(open_message_id, chat_id=open_chat_id, card=card, meta=meta)
                return

            if cmd == "stop":
                ok, detail = send_interrupt(sess, ctrl_c=False)
                if ok:
                    time.sleep(0.08)
                    live_s = self.sessions.refresh_session_live(sid)
                    if isinstance(live_s, dict):
                        sess = live_s
                fb = (
                    f"🛑 已发送中断信号给 **#{sid} [{sess.get('project')}]** ({detail})"
                    if ok
                    else f"❌ 中断失败 (#{sid}): {detail}"
                )
                target_tab = cur_tab_for_msg if cur_tab_for_msg in ("live", "global", "focus", "ctx", "raw") else "focus"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab=target_tab,
                    sid=sid,
                    selected_session=sess,
                    refresh_all_sessions=(target_tab in ("global", "live")),
                    feedback=fb,
                )
                self._patch_cockpit_in_place(open_message_id, chat_id=open_chat_id, card=card, meta=meta)
                return
        except Exception as exc:
            _LOG.exception("Error handling card action %s: %s", value, exc)

    # ---------------- Status Briefing, Focus Live Stream & Away Rollup ----------------

    def _switch_cockpit_to_session(
        self,
        open_id: str,
        open_chat_id: str,
        open_message_id: str,
        target_sid: int,
        target_tab: str,
        *,
        feedback_prefix: str = "🔀 已切换并聚焦",
        patch_self: bool = True,
        sessions_snapshot: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        eff_tab = target_tab if target_tab in ("focus", "ctx", "raw") else "focus"
        sess, err = self._resolve_target_session(
            target_sid,
            open_id,
            allow_focus_fallback=False,
            refresh_live=True,
        )
        if sess is None:
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="global",
                refresh_all_sessions=True,
                feedback=f"⚠️ {err}",
            )
            if patch_self and open_message_id:
                self._patch_cockpit_in_place(
                    open_message_id,
                    chat_id=open_chat_id,
                    card=card,
                    meta=meta,
                    open_id_fallback=open_id,
                )
            else:
                self._emit_cockpit_bottom(
                    chat_id=open_chat_id,
                    card=card,
                    meta=meta,
                    open_id_fallback=open_id,
                )
            return

        self._set_focus_id(open_id, int(target_sid))
        with self._focus_lock:
            tr = self._focus_tracker
            if tr and not tr.get("finalized") and (
                int(tr.get("short_id") or -1) != int(target_sid)
                or (open_message_id and tr.get("card_message_id") == open_message_id and eff_tab != "focus")
            ):
                tr["finalized"] = True

        fb = f"{feedback_prefix} **#{int(target_sid)} [{sess.get('project')}]**（当前直接发文字即可下发给它）"
        card, meta = self._build_cockpit_card_for_state(
            open_id,
            tab=eff_tab,
            sid=int(target_sid),
            selected_session=sess,
            sessions=sessions_snapshot,
            feedback=fb,
        )
        if patch_self and open_message_id:
            patched_ok, used_msg_id = self._patch_cockpit_in_place(
                open_message_id,
                chat_id=open_chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        else:
            patched_ok, used_msg_id = self._emit_cockpit_bottom(
                chat_id=open_chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        if patched_ok and eff_tab == "focus" and self._watch_enabled and used_msg_id and sess.get("status") in ("running", "waiting_approval"):
            self._ensure_focus_tracker(
                sess,
                open_id=open_id,
                chat_id=open_chat_id or self._get_owner_chat_id() or open_id,
                card_msg_id=used_msg_id,
                attached_running=True,
            )

    def _handle_bot_menu_async(self, open_id: str, event_key: str) -> None:
        try:
            raw_key = (event_key or "").strip()
            key = re.sub(r"[\s:/-]+", "_", raw_key.lower()).strip("_")
            while True:
                for prefix in ("agy_", "menu_", "bot_", "btn_", "cmd_"):
                    if key.startswith(prefix):
                        key = key[len(prefix) :]
                        break
                else:
                    break
            chat_id = self._get_owner_chat_id()
            _LOG.info(
                "Handling bot menu event_key=%r normalized=%r target=%s",
                raw_key,
                key,
                "owner_chat" if chat_id else "open_id",
            )

            if key in ("", "report", "report_all", "global_report", "status_report", "list", "all", "all_cli", "cli_list", "global", "fleet", "brief", "status", "汇报", "汇报进展", "汇报状态", "全部cli", "总览", "列表"):
                self._build_and_send_status_report(open_id, chat_id=chat_id)
                return

            if key in ("live", "realtime", "rt", "global_live", "live_stream", "realtime_stream", "实时", "全局实时", "实时监控"):
                self._build_and_send_global_live(open_id, chat_id=chat_id)
                return

            if key in ("focus", "focus_cli", "current", "cockpit", "焦点", "当前焦点", "驾驶舱"):
                fid = self._get_focus_id(open_id)
                sess: Optional[Dict[str, Any]] = None
                fb = ""
                if fid is not None:
                    sess, err = self._resolve_target_session(
                        fid,
                        open_id,
                        allow_focus_fallback=False,
                        refresh_live=True,
                    )
                    if sess is None and err:
                        fb = f"⚠️ {err}"
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="focus",
                    sid=fid,
                    selected_session=sess,
                    refresh_all_sessions=True,
                    feedback=fb,
                )
                emitted_ok, card_msg_id = self._emit_cockpit_bottom(
                    chat_id=chat_id,
                    card=card,
                    meta=meta,
                    open_id_fallback=open_id,
                )
                if emitted_ok and self._watch_enabled and card_msg_id and meta.get("sid") is not None:
                    track_sess = sess or self.sessions.get_session_by_id(int(meta["sid"]), refresh=False)
                    if track_sess and track_sess.get("status") in ("running", "waiting_approval"):
                        self._ensure_focus_tracker(
                            track_sess,
                            open_id=open_id,
                            chat_id=chat_id or open_id,
                            card_msg_id=card_msg_id,
                            attached_running=True,
                        )
                return

            if key in ("next", "next_cli", "switch_next", "switch", "下一个", "下一个cli", "切换下一个"):
                cur_sid = self._get_focus_id(open_id)
                sess_list = self.sessions.get_active_sessions()
                ordered = sorted(sess_list, key=lambda s: int(s["short_id"]))
                if not ordered:
                    card, meta = self._build_cockpit_card_for_state(
                        open_id,
                        tab="global",
                        sessions=[],
                        reports=[],
                        feedback="⚠️ 当前没有可切换的活跃 AGY 会话",
                    )
                    self._emit_cockpit_bottom(chat_id=chat_id, card=card, meta=meta, open_id_fallback=open_id)
                    return
                next_sess = None
                if cur_sid is not None:
                    next_sess = next((s for s in ordered if int(s["short_id"]) > int(cur_sid)), None)
                if next_sess is None:
                    next_sess = ordered[0]
                self._switch_cockpit_to_session(
                    open_id,
                    chat_id,
                    "",
                    int(next_sess["short_id"]),
                    "focus",
                    feedback_prefix="⏭️ 已切换并聚焦下一个 CLI",
                    patch_self=False,
                    sessions_snapshot=ordered,
                )
                return

            if key in ("ctx", "history", "hist", "map", "上下文", "历史", "历史记录", "对话地图"):
                fid = self._get_focus_id(open_id)
                sess, err = (
                    self._resolve_target_session(fid, open_id, allow_focus_fallback=True, refresh_live=True)
                    if fid is not None
                    else (None, "")
                )
                if sess is None:
                    sess_list = self.sessions.get_active_sessions()
                    sess = sess_list[0] if sess_list else None
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="ctx",
                    sid=int(sess["short_id"]) if sess else None,
                    selected_session=sess,
                    refresh_all_sessions=True,
                    feedback=(f"⚠️ {err}" if (err and sess is None) else ""),
                )
                self._emit_cockpit_bottom(chat_id=chat_id, card=card, meta=meta, open_id_fallback=open_id)
                return

            if key in ("raw", "terminal", "screen", "终端", "终端画面", "原始终端"):
                fid = self._get_focus_id(open_id)
                sess, err = (
                    self._resolve_target_session(fid, open_id, allow_focus_fallback=True, refresh_live=True)
                    if fid is not None
                    else (None, "")
                )
                if sess is None:
                    sess_list = self.sessions.get_active_sessions()
                    sess = sess_list[0] if sess_list else None
                card, meta = self._build_cockpit_card_for_state(
                    open_id,
                    tab="raw",
                    sid=int(sess["short_id"]) if sess else None,
                    selected_session=sess,
                    refresh_all_sessions=True,
                    feedback=(f"⚠️ {err}" if (err and sess is None) else ""),
                )
                self._emit_cockpit_bottom(chat_id=chat_id, card=card, meta=meta, open_id_fallback=open_id)
                return

            if key in ("ops", "panel", "away_status", "remote_status", "运维", "运维面板", "控制面板", "离开远程"):
                if key == "remote_status":
                    self._run_remote_ops("status", open_id=open_id, target_tab="ops", chat_id=chat_id)
                elif key == "away_status":
                    self._run_away_ops("status", open_id=open_id, target_tab="ops", chat_id=chat_id)
                else:
                    card, meta = self._build_cockpit_card_for_state(
                        open_id,
                        tab="ops",
                        refresh_all_sessions=True,
                        refresh_ops=True,
                        fetch_tail=False,
                    )
                    self._emit_cockpit_bottom(chat_id=chat_id, card=card, meta=meta, open_id_fallback=open_id)
                return

            if key in ("away_toggle", "away", "离开", "离开模式", "切换离开模式"):
                act = "exit" if self._away_mode_active else "enter"
                self._run_away_ops(act, open_id=open_id, target_tab="ops", chat_id=chat_id)
                return

            if key in ("away_on", "away_enter", "开启离开模式"):
                self._run_away_ops("enter", open_id=open_id, target_tab="ops", chat_id=chat_id)
                return

            if key in ("away_off", "away_exit", "关闭离开模式"):
                self._run_away_ops("exit", open_id=open_id, target_tab="ops", chat_id=chat_id)
                return

            if key in ("away_check", "check", "检查离开模式", "防休眠检查"):
                self._run_away_ops("check", open_id=open_id, target_tab="ops", chat_id=chat_id)
                return

            if key in ("remote_toggle", "remote", "rc"):
                snap = self._get_global_ops_snapshot(refresh=True)
                rc_obj = snap.get("remote_control") if isinstance(snap.get("remote_control"), dict) else {}
                if rc_obj.get("running") and rc_obj.get("cloud_connected") is False:
                    sub = "restart"
                elif rc_obj.get("running"):
                    sub = "stop"
                else:
                    sub = "connect"
                self._run_remote_ops(sub, open_id=open_id, target_tab="ops", chat_id=chat_id)
                return

            if key in ("remote_connect", "remote_on", "连接remote", "开启remote"):
                self._run_remote_ops("connect", open_id=open_id, target_tab="ops", chat_id=chat_id)
                return

            if key in ("remote_stop", "remote_off", "断开remote", "关闭remote"):
                self._run_remote_ops("stop", open_id=open_id, target_tab="ops", chat_id=chat_id)
                return

            if key in ("remote_restart", "remote_reconnect", "remote_retry", "重连remote", "重启remote", "重连", "强力重连"):
                self._run_remote_ops("restart", open_id=open_id, target_tab="ops", chat_id=chat_id)
                return

            if key in ("watch_toggle", "stream_toggle", "秒级实时", "切换实时"):
                self._watch_enabled = not self._watch_enabled
                if not self._watch_enabled:
                    self._stop_focus_tracker()
                    fb = "⏸️ 全局秒级实时已切换为 **关闭**"
                else:
                    fb = "📡 全局秒级实时已切换为 **开启**"
                self._build_and_send_global_live(open_id, chat_id=chat_id, feedback=fb)
                return

            if key in ("help", "menu", "帮助"):
                fid = self._get_focus_id(open_id)
                fsess = self.sessions.get_session_by_id(fid, refresh=False) if fid is not None else None
                rc_snap = self._get_global_ops_snapshot(refresh=False).get("remote_control")
                hcard = build_help_card(fsess, remote_control=rc_snap)
                if chat_id:
                    self._send_to_chat_with_id(chat_id, "interactive", hcard)
                else:
                    self._send_to_open_id_with_id(open_id, "interactive", hcard)
                return

            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="global",
                refresh_all_sessions=True,
                feedback=f"ℹ️ 收到菜单事件 `{raw_key}`（已为你打开全局汇报；发送 `/help` 可查看支持标识）",
            )
            self._emit_cockpit_bottom(chat_id=chat_id, card=card, meta=meta, open_id_fallback=open_id)
        except Exception as exc:
            _LOG.exception("Error handling bot menu event %s: %s", event_key, exc)

    def _build_and_send_status_report(
        self,
        open_id: str,
        *,
        chat_id: str = "",
        reply_message_id: str = "",
        patch_message_id: str = "",
    ) -> None:
        sessions = self.sessions.get_active_sessions()
        reports = self._collect_reports(sessions)
        card, meta = self._build_cockpit_card_for_state(
            open_id,
            tab="global",
            sessions=sessions,
            reports=reports,
        )
        if patch_message_id:
            self._patch_cockpit_in_place(
                patch_message_id,
                chat_id=chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        elif reply_message_id:
            self._emit_cockpit_bottom(
                chat_id=chat_id,
                reply_message_id=reply_message_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        else:
            self._emit_cockpit_bottom(
                chat_id=chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )

    def _update_live_transitions(self, reports: List[Dict[str, Any]]) -> None:
        now_mono = time.monotonic()
        seen_rkeys = set()
        with self._live_global_lock:
            for r in reports:
                rkey = self._session_track_key(r)
                seen_rkeys.add(rkey)
                cur_st = str(r.get("status") or "idle")
                prev_st = self._live_prev_statuses.get(rkey)
                self._live_prev_statuses[rkey] = cur_st
                if prev_st in ("running", "waiting_approval") and cur_st in ("idle", "error"):
                    self._live_just_finished[rkey] = now_mono
            for k in list(self._live_prev_statuses.keys()):
                if k not in seen_rkeys:
                    self._live_prev_statuses.pop(k, None)
            for k, ts in list(self._live_just_finished.items()):
                if (now_mono - ts) >= 45.0:
                    self._live_just_finished.pop(k, None)

    def _compute_live_digest(self, annotated: List[Dict[str, Any]]) -> Tuple[Any, ...]:
        prio = {"waiting_approval": 0, "running": 1, "error": 2, "idle": 3}
        ordered = sorted(annotated, key=lambda r: (prio.get(str(r.get("status") or "idle"), 4), int(r["short_id"])))
        live_items = [
            r
            for r in ordered
            if str(r.get("status") or "idle") in ("waiting_approval", "running")
            or bool(r.get("live_just_finished"))
        ]
        idle_cnt = max(0, len(ordered) - len(live_items))
        rows = tuple(
            (
                int(r["short_id"]),
                str(r.get("status") or "idle"),
                int(r.get("turn_count") or 0),
                int(r.get("turn_no") or 0),
                int(r.get("tool_count") or 0),
                str(r.get("latest_step") or "")[:80],
                str(r.get("approval_hint") or "")[:80],
                str(r.get("screen_snippet") or "")[:80],
                str(r.get("thinking_preview") or "")[:80],
                str(r.get("outcome") or r.get("last_summary") or "")[:120],
                str(r.get("error_text") or "")[:100],
                bool(r.get("live_just_finished")),
            )
            for r in live_items[:10]
        )
        return (
            rows,
            idle_cnt,
            bool(self._watch_enabled),
            int(self._periodic_broadcast_sec),
            bool(self._away_mode_active),
        )

    def _sync_live_snapshot_state(self, annotated: List[Dict[str, Any]]) -> None:
        now_mono = time.monotonic()
        digest = self._compute_live_digest(annotated)
        with self._live_global_lock:
            for r in annotated:
                self._live_prev_statuses[self._session_track_key(r)] = str(r.get("status") or "idle")
            self._live_global_digest = digest
            self._live_global_last_scan_at = now_mono
            self._live_global_last_patch_at = now_mono

    def _build_and_send_global_live(
        self,
        open_id: str,
        *,
        chat_id: str = "",
        reply_message_id: str = "",
        patch_message_id: str = "",
        feedback: str = "",
    ) -> Tuple[bool, str]:
        sessions = self.sessions.get_active_sessions()
        raw_reports = self._collect_reports(sessions)
        self._update_live_transitions(raw_reports)
        card, meta = self._build_cockpit_card_for_state(
            open_id,
            tab="live",
            sessions=sessions,
            reports=raw_reports,
            feedback=feedback,
        )
        if patch_message_id:
            ok_sent, msg_id = self._patch_cockpit_in_place(
                patch_message_id,
                chat_id=chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        elif reply_message_id:
            ok_sent, msg_id = self._emit_cockpit_bottom(
                chat_id=chat_id,
                reply_message_id=reply_message_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        else:
            ok_sent, msg_id = self._emit_cockpit_bottom(
                chat_id=chat_id,
                card=card,
                meta=meta,
                open_id_fallback=open_id,
            )
        if ok_sent:
            self._sync_live_snapshot_state(self._attach_live_finish_flags(raw_reports))
        return ok_sent, msg_id

    def _refresh_global_live_once(
        self,
        *,
        force_patch: bool = False,
        target_msg_id: str = "",
        open_id: str = "",
        chat_id: str = "",
        pre_sessions: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        with self._cockpit_lock:
            cur_c = dict(self._cockpit_state) if self._cockpit_state else None
            msgs_since = int(self._messages_since_cockpit)
        if not force_patch:
            if not cur_c or msgs_since >= 2 or str(cur_c.get("tab") or "") != "live":
                return False
        card_msg_id = target_msg_id or (str(cur_c.get("message_id") or "") if cur_c else "")
        if not card_msg_id and not force_patch:
            return False

        now_mono = time.monotonic()
        with self._live_global_lock:
            if self._live_scan_in_flight and not force_patch:
                return False
            if not force_patch and (now_mono - self._live_global_last_scan_at) < 2.2 and pre_sessions is None:
                return False
            self._live_scan_in_flight = True
            self._live_global_last_scan_at = now_mono

        try:
            eff_open_id = open_id
            if not eff_open_id:
                with self._cfg_lock:
                    if self.config.allowed_open_ids:
                        eff_open_id = str(self.config.allowed_open_ids[0] or "")
            eff_chat_id = chat_id or self._get_owner_chat_id()

            sessions = list(pre_sessions) if pre_sessions is not None else self.sessions.get_active_sessions()
            raw_reports = self._collect_reports(sessions)
            self._update_live_transitions(raw_reports)
            annotated = self._attach_live_finish_flags(raw_reports)
            digest = self._compute_live_digest(annotated)

            with self._live_global_lock:
                prev_digest = self._live_global_digest
                since_patch = time.monotonic() - self._live_global_last_patch_at

            if not force_patch:
                if prev_digest == digest or since_patch < 2.0:
                    return False

            fb = "🔄 已手动刷新全局实时监控" if force_patch else ""
            card, meta = self._build_cockpit_card_for_state(
                eff_open_id,
                tab="live",
                sid=cur_c.get("sid") if cur_c else None,
                sessions=sessions,
                reports=annotated,
                feedback=fb,
            )
            if card_msg_id:
                if force_patch:
                    patched_ok, _ = self._patch_cockpit_in_place(card_msg_id, chat_id=eff_chat_id, card=card, meta=meta)
                else:
                    patched_ok = self._patch_card(card_msg_id, card)
                    if patched_ok:
                        with self._cockpit_lock:
                            if self._cockpit_state and self._cockpit_state.get("message_id") == card_msg_id:
                                self._cockpit_state["updated_at"] = time.monotonic()
            else:
                patched_ok, _ = self._emit_cockpit_bottom(chat_id=eff_chat_id, card=card, meta=meta)

            if patched_ok:
                with self._live_global_lock:
                    self._live_global_digest = digest
                    self._live_global_last_patch_at = time.monotonic()
            return patched_ok
        finally:
            with self._live_global_lock:
                self._live_scan_in_flight = False

    def _maybe_auto_attach_live_from_watchdog(self, active_sessions: List[Dict[str, Any]]) -> None:
        if not self._watch_enabled:
            return
        with self._cockpit_lock:
            cur_c = dict(self._cockpit_state) if self._cockpit_state else None
            msgs_since = int(self._messages_since_cockpit)
        if not cur_c or msgs_since >= 2 or str(cur_c.get("tab") or "") != "live":
            return
        self._refresh_global_live_once(force_patch=False, pre_sessions=active_sessions)

    def _maybe_emit_periodic_global_live(self, active_sessions: Optional[List[Dict[str, Any]]] = None) -> bool:
        sec = int(self._periodic_broadcast_sec or 0)
        if sec <= 0:
            return False
        now_mono = time.monotonic()
        if (now_mono - float(self._last_periodic_broadcast_at or 0.0)) < float(sec):
            return False
        chat_target = self._get_owner_chat_id()
        if not chat_target:
            return False

        open_id = ""
        with self._cfg_lock:
            if self.config.allowed_open_ids:
                open_id = str(self.config.allowed_open_ids[0] or "")

        sessions = list(active_sessions) if active_sessions is not None else self.sessions.get_active_sessions()
        raw_reports = self._collect_reports(sessions)
        self._update_live_transitions(raw_reports)
        annotated = self._attach_live_finish_flags(raw_reports)

        active_live = [
            r
            for r in annotated
            if str(r.get("status") or "idle") in ("running", "waiting_approval")
        ]
        if not active_live:
            self._last_periodic_broadcast_at = now_mono
            return False

        card, meta = self._build_cockpit_card_for_state(
            open_id,
            tab="live",
            sessions=sessions,
            reports=annotated,
            feedback=f"🔔 定时全局进展汇报（{_fmt_periodic_label(sec)} · 全部空闲时自动静默）",
        )
        ok_sent, _ = self._emit_cockpit_bottom(chat_id=chat_target, card=card, meta=meta)
        self._last_periodic_broadcast_at = now_mono
        if ok_sent:
            self._sync_live_snapshot_state(annotated)
        return ok_sent

    def _stop_focus_tracker(self) -> None:
        with self._focus_lock:
            if self._focus_tracker is not None:
                self._focus_tracker["finalized"] = True

    def _ensure_focus_tracker(
        self,
        sess: Dict[str, Any],
        *,
        open_id: str,
        chat_id: str,
        card_msg_id: str,
        attached_running: bool = True,
    ) -> None:
        if not self._watch_enabled or not card_msg_id or not chat_id:
            return
        sid = int(sess["short_id"])
        with self._focus_lock:
            tr = self._focus_tracker
            if (
                tr
                and not tr.get("finalized")
                and tr.get("card_message_id") == card_msg_id
                and int(tr.get("short_id") or -1) == sid
            ):
                return
        self._start_focus_stream(
            sess,
            "",
            chat_id,
            open_id=open_id,
            card_msg_id=card_msg_id,
            attached_running=attached_running,
        )

    def _maybe_auto_attach_focus_from_watchdog(self, active_sessions: List[Dict[str, Any]]) -> None:
        if not self._watch_enabled:
            return
        with self._cockpit_lock:
            cur_c = dict(self._cockpit_state) if self._cockpit_state else None
            msgs_since = int(self._messages_since_cockpit)
        if not cur_c or msgs_since >= 2 or str(cur_c.get("tab") or "") != "focus":
            return
        card_msg_id = str(cur_c.get("message_id") or "")
        sel_sid = cur_c.get("sid")
        if not card_msg_id or sel_sid is None:
            return
        sess = next((s for s in active_sessions if int(s["short_id"]) == int(sel_sid)), None)
        if not sess or sess.get("status") not in ("running", "waiting_approval"):
            return
        chat_target = self._get_owner_chat_id()
        if not chat_target:
            return
        open_id = ""
        with self._cfg_lock:
            if self.config.allowed_open_ids:
                open_id = str(self.config.allowed_open_ids[0] or "")
        self._ensure_focus_tracker(
            sess,
            open_id=open_id,
            chat_id=chat_target,
            card_msg_id=card_msg_id,
            attached_running=True,
        )

    def _start_focus_stream(
        self,
        sess: Dict[str, Any],
        prompt_text: str,
        chat_id: str,
        *,
        open_id: str = "",
        card_msg_id: str = "",
        focus_progress: Optional[Dict[str, Any]] = None,
        attached_running: bool = False,
    ) -> None:
        if not chat_id and not card_msg_id:
            return
        sid = int(sess["short_id"])
        cid = str(sess.get("conversation_id") or "").strip()
        live_sess = dict(sess)
        if live_sess.get("status") not in ("waiting_approval", "error"):
            live_sess["status"] = "running"

        progress: Dict[str, Any] = dict(focus_progress) if isinstance(focus_progress, dict) else {}
        if not progress and cid:
            try:
                progress = extract_agent_progress_snapshot(cid, is_running=True, reply_limit=1650)
            except Exception:
                progress = {}
        base_turns = int(progress.get("turn_count") or 0)

        resolved_msg_id = card_msg_id
        if not resolved_msg_id:
            card, meta = self._build_cockpit_card_for_state(
                open_id,
                tab="focus",
                sid=sid,
                selected_session=live_sess,
                prompt_text=prompt_text,
                elapsed_sec=0,
                is_final=False,
                focus_progress=progress,
                fetch_tail=False,
            )
            ok, resolved_msg_id = self._emit_cockpit_bottom(chat_id=chat_id, card=card, meta=meta)
            if not ok or not resolved_msg_id:
                return

        now_wall = time.time()
        digest = (
            str(live_sess.get("status") or "running"),
            int(progress.get("turn_count") or 0),
            int(progress.get("tool_count") or 0),
            str(progress.get("latest_step") or ""),
            str(progress.get("reply_full") or ""),
            str(progress.get("thinking_preview") or ""),
            "",
        )
        with self._focus_lock:
            self._focus_tracker = {
                "short_id": sid,
                "open_id": open_id,
                "session_key": str(sess.get("session_key") or ""),
                "conversation_id": cid,
                "chat_id": chat_id,
                "card_message_id": resolved_msg_id,
                "prompt_text": prompt_text,
                "baseline_turns": base_turns,
                "attached_running": bool(attached_running),
                "started_at": now_wall,
                "last_digest": digest,
                "last_patch_at": time.monotonic(),
                "last_tail_at": 0.0,
                "last_tail_text": "",
                "last_tp_stat": None,
                "idle_ticks": 0,
                "finalized": False,
            }

    def _refresh_focus_tracker_once(self, *, force_patch: bool = False, target_msg_id: str = "") -> bool:
        with self._focus_lock:
            tr = dict(self._focus_tracker) if self._focus_tracker else None
        if not tr or tr.get("finalized"):
            return False

        card_msg_id = target_msg_id or str(tr.get("card_message_id") or "")
        if not card_msg_id:
            return False

        sid = int(tr["short_id"])
        open_id = str(tr.get("open_id") or "")

        # Tab-awareness: never overwrite user's manual switch to ctx / raw / global / ops on the same card!
        if not force_patch:
            with self._cockpit_lock:
                cur_c = dict(self._cockpit_state) if self._cockpit_state else None
            if cur_c and cur_c.get("message_id") == card_msg_id:
                if str(cur_c.get("tab") or "focus") != "focus":
                    return False
                if cur_c.get("sid") is not None and int(cur_c["sid"]) != sid:
                    return False

        now_wall = time.time()
        elapsed = int(max(0, now_wall - float(tr.get("started_at") or now_wall)))
        if elapsed > 2700:
            with self._focus_lock:
                if self._focus_tracker and self._focus_tracker.get("card_message_id") == card_msg_id:
                    self._focus_tracker["finalized"] = True
            return False

        sess = self.sessions.get_session_by_id(sid, refresh=False)
        if sess is None:
            return False

        cid = str(sess.get("conversation_id") or tr.get("conversation_id") or "").strip()
        if cid and cid != tr.get("conversation_id"):
            with self._focus_lock:
                if self._focus_tracker and self._focus_tracker.get("short_id") == sid:
                    self._focus_tracker["conversation_id"] = cid

        tp_stat = None
        tp_path = ""
        if cid:
            tp_path, _ = resolve_transcript_paths(cid)
            if tp_path:
                try:
                    st_res = os.stat(tp_path)
                    tp_stat = (st_res.st_mtime_ns, st_res.st_size)
                except OSError:
                    tp_stat = None

        now_mono = time.monotonic()
        tail_txt = str(tr.get("last_tail_text") or "")
        status = str(sess.get("status") or "running")
        tail_due = force_patch or (now_mono - float(tr.get("last_tail_at") or 0.0)) >= 3.2
        if tail_due:
            ok_t, raw_tail = self.sessions.fetch_live_tail(sess, max_lines=32)
            log_pending = _scan_cli_log_confirmations({cid}).get(cid) if cid else None
            if ok_t and raw_tail:
                cleaned = clean_terminal_tail(raw_tail, max_lines=16)
                tail_txt = cleaned
                st_cls, _, hint = _classify_screen_state(raw_tail, log_pending)
                status = st_cls
                sess = dict(sess)
                sess["status"] = st_cls
                if hint:
                    sess["approval_hint"] = hint
                elif st_cls != "waiting_approval":
                    sess["approval_hint"] = ""
            elif log_pending:
                status = "waiting_approval"
                sess = dict(sess)
                sess["status"] = "waiting_approval"
                sess["approval_hint"] = str(log_pending.get("tool_name") or "Tool confirmation")
            with self._focus_lock:
                if self._focus_tracker and self._focus_tracker.get("short_id") == sid:
                    self._focus_tracker["last_tail_at"] = now_mono
                    self._focus_tracker["last_tail_text"] = tail_txt

        # Corroborate with transcript.jsonl + dispatch grace when terminal looks quiet
        tx_running = False
        if status == "idle" and cid:
            hook_ts = int(sess.get("hook_updated_at") or 0)
            probe_cli_dir = getattr(self.sessions, "_cli_dir", "") or ""
            if tp_path:
                cand_cli = os.path.abspath(os.path.join(os.path.dirname(tp_path), "..", "..", "..", ".."))
                if os.path.abspath(os.path.join(cand_cli, "brain", cid, ".system_generated", "logs", "transcript.jsonl")) == os.path.abspath(tp_path):
                    probe_cli_dir = cand_cli
            tx_running, tx_error, tx_hint = _probe_transcript_activity(
                cid,
                hook_updated_at=hook_ts,
                cli_dir=probe_cli_dir,
            )
            if tx_running:
                status = "running"
                sess = dict(sess)
                sess["status"] = "running"
                if tx_hint and not sess.get("screen_snippet"):
                    sess["screen_snippet"] = f"⚙️ {tx_hint}"
            elif tx_error:
                status = "error"
                sess = dict(sess)
                sess["status"] = "error"
            else:
                disp_at = self.sessions.get_dispatched_at(sid)
                if disp_at > 0 and (now_wall - disp_at) <= 15.0 and disp_at > float(hook_ts):
                    status = "running"
                    sess = dict(sess)
                    sess["status"] = "running"

        prev_tp_stat = tr.get("last_tp_stat")
        if not force_patch and tp_stat is not None and tp_stat == prev_tp_stat and not tail_due:
            return False

        progress: Dict[str, Any] = {}
        if cid:
            try:
                progress = extract_agent_progress_snapshot(
                    cid,
                    is_running=(status == "running"),
                    is_waiting=(status == "waiting_approval"),
                    reply_limit=1650,
                )
            except Exception:
                progress = {}

        idle_ticks = int(tr.get("idle_ticks") or 0)
        cur_turns = int(progress.get("turn_count") or 0)
        base_turns = int(tr.get("baseline_turns") or 0)
        turn_progressed = (
            cur_turns >= max(1, base_turns)
            if tr.get("attached_running")
            else cur_turns > base_turns
        )
        settled_done = (
            status == "idle"
            and not tx_running
            and elapsed >= 5
            and str(progress.get("turn_status") or "") == "done"
            and bool(progress.get("reply_full"))
            and turn_progressed
        )
        idle_ticks = (idle_ticks + 1) if settled_done else 0
        with self._focus_lock:
            if self._focus_tracker and self._focus_tracker.get("short_id") == sid:
                self._focus_tracker["last_tp_stat"] = tp_stat
                self._focus_tracker["idle_ticks"] = idle_ticks

        is_final_fallback = idle_ticks >= 4
        tail_snip = tail_txt[-820:] if tail_txt else ""
        digest = (
            "final" if is_final_fallback else status,
            int(progress.get("turn_count") or 0),
            int(progress.get("tool_count") or 0),
            str(progress.get("latest_step") or ""),
            str(progress.get("reply_full") or ""),
            str(progress.get("thinking_preview") or ""),
            tail_snip,
        )

        prev_digest = tr.get("last_digest")
        since_patch = now_mono - float(tr.get("last_patch_at") or 0.0)
        urgent = is_final_fallback or (status == "waiting_approval" and prev_digest and prev_digest[0] != "waiting_approval")
        should_patch = force_patch or urgent or (digest != prev_digest and since_patch >= 1.8)
        if not should_patch:
            return False

        card, meta = self._build_cockpit_card_for_state(
            open_id,
            tab="focus",
            sid=sid,
            selected_session=sess,
            prompt_text=str(tr.get("prompt_text") or ""),
            elapsed_sec=elapsed,
            is_final=is_final_fallback,
            is_error=(str(progress.get("turn_status") or "") == "error"),
            reason="settled" if is_final_fallback else "",
            tail_text=tail_snip,
            focus_progress=progress,
        )
        patched_ok = self._patch_card(card_msg_id, card)
        if patched_ok:
            self._set_cockpit_state(card_msg_id, meta)
        with self._focus_lock:
            if self._focus_tracker and self._focus_tracker.get("short_id") == sid:
                self._focus_tracker["last_digest"] = digest
                self._focus_tracker["last_patch_at"] = now_mono
                if is_final_fallback:
                    self._focus_tracker["finalized"] = True
        return patched_ok

    def _focus_stream_loop(self) -> None:
        _LOG.info("Global/Focus live-stream thread started")
        while not self._stop_event.is_set():
            if self._stop_event.wait(timeout=1.2):
                break
            try:
                if self._watch_enabled:
                    with self._cockpit_lock:
                        cur_c = dict(self._cockpit_state) if self._cockpit_state else None
                        msgs_since = int(self._messages_since_cockpit)
                    cur_tab = str(cur_c.get("tab") or "") if cur_c else ""
                    if cur_c and msgs_since < 2 and cur_tab == "live":
                        self._refresh_global_live_once(force_patch=False)
                    else:
                        self._refresh_focus_tracker_once(force_patch=False)
                if self._periodic_broadcast_sec > 0:
                    self._maybe_emit_periodic_global_live()
            except Exception as exc:
                _LOG.debug("Live stream tick error: %s", exc)

    def _finalize_focus_on_stop(self, stop_info: Dict[str, Any]) -> bool:
        """If active Focus live card matches this Stop event, patch it in-place to final Cockpit state."""
        sess = stop_info["session"]
        sid = int(sess["short_id"])
        skey = str(sess.get("session_key") or "")
        cid = str(stop_info.get("conversation_id") or sess.get("conversation_id") or "").strip()

        with self._focus_lock:
            tr = self._focus_tracker
            if not tr or tr.get("finalized"):
                return False
            matches = (
                int(tr.get("short_id") or -1) == sid
                or (skey and tr.get("session_key") == skey)
                or (cid and tr.get("conversation_id") == cid)
            )
            if not matches:
                return False
            card_msg_id = str(tr.get("card_message_id") or "")
            if not card_msg_id:
                tr["finalized"] = True
                return False
            prompt_text = str(tr.get("prompt_text") or "")
            started_at = float(tr.get("started_at") or time.time())
            open_id = str(tr.get("open_id") or "")
            last_tail = str(tr.get("last_tail_text") or "")
            tr["finalized"] = True

        with self._cockpit_lock:
            cur_c = dict(self._cockpit_state) if self._cockpit_state else None
            msgs_since = int(self._messages_since_cockpit)
        card_on_other_tab = bool(
            cur_c and cur_c.get("message_id") == card_msg_id and str(cur_c.get("tab") or "focus") != "focus"
        )
        card_scrolled_away = bool(cur_c and cur_c.get("message_id") == card_msg_id and msgs_since >= 2)
        if card_on_other_tab:
            return False

        elapsed = int(max(0, time.time() - started_at))
        card, meta = self._build_cockpit_card_for_state(
            open_id,
            tab="focus",
            sid=sid,
            selected_session=sess,
            prompt_text=prompt_text,
            elapsed_sec=elapsed,
            is_final=True,
            is_error=bool(stop_info.get("is_error")),
            reason=str(stop_info.get("reason") or "model_stop"),
            tail_text=last_tail[-820:] if last_tail else None,
            stop_info=stop_info,
        )
        patched_ok = self._patch_card(card_msg_id, card)
        if patched_ok and cur_c and cur_c.get("message_id") == card_msg_id:
            with self._cockpit_lock:
                if self._cockpit_state and self._cockpit_state.get("message_id") == card_msg_id:
                    self._cockpit_state["updated_at"] = time.monotonic()
        return bool(patched_ok and not card_scrolled_away)

    def _record_away_completion(
        self,
        sess: Dict[str, Any],
        *,
        stop_info: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not self._away_mode_active:
            return
        sid = int(sess.get("short_id") or 0)
        skey = str(sess.get("session_key") or f"sid:{sid}")
        cid = str((stop_info.get("conversation_id") if stop_info else "") or sess.get("conversation_id") or "").strip()
        is_err = bool(stop_info.get("is_error")) if stop_info else (str(sess.get("status") or "") == "error")

        prog: Dict[str, Any] = {}
        if cid:
            try:
                prog = extract_agent_progress_snapshot(cid, is_running=False, is_waiting=False)
            except Exception:
                prog = {}

        turn_no = int(prog.get("turn_no") or (stop_info.get("end_step_index") if stop_info else 0) or 0)
        intent = (
            str(stop_info.get("intent") or "") if stop_info else ""
        ) or str(prog.get("intent") or sess.get("title") or "")
        outcome = (
            str(stop_info.get("outcome") or "") if stop_info else ""
        ) or str(prog.get("outcome") or sess.get("last_summary") or sess.get("screen_snippet") or "")
        edited = list(prog.get("edited_files") or [])

        now_mono = time.monotonic()
        dkey = (skey, cid, turn_no)
        with self._away_lock:
            # Prune old dedupe entries
            for k, ts in list(self._away_batch_seen.items()):
                if (now_mono - ts) > 300.0:
                    self._away_batch_seen.pop(k, None)
            prev = self._away_batch_seen.get(dkey)
            if prev is not None and (now_mono - prev) < 60.0:
                return
            self._away_batch_seen[dkey] = now_mono
            self._away_batch.append(
                {
                    "short_id": sid,
                    "session_key": skey,
                    "conversation_id": cid,
                    "project": str(sess.get("project") or "(project)"),
                    "turn_no": turn_no,
                    "intent": intent,
                    "edited_files": edited,
                    "outcome": outcome,
                    "is_error": is_err,
                    "completed_at": int(time.time()),
                }
            )

    def _maybe_flush_away_summary(self, active_sessions: List[Dict[str, Any]]) -> bool:
        if not self._away_mode_active:
            return False
        busy_cnt = sum(1 for s in active_sessions if s.get("status") in ("running", "waiting_approval"))
        if busy_cnt > 0:
            return False
        with self._away_lock:
            if not self._away_batch:
                return False
            batch = list(self._away_batch)
            self._away_batch.clear()

        dur = int(max(0, time.time() - self._away_enabled_at)) if self._away_enabled_at else 0
        rc_snap = self._get_global_ops_snapshot(refresh=False).get("remote_control")
        card = build_away_summary_card(
            batch,
            total_active=len(active_sessions),
            away_duration_sec=dur,
            remote_control=rc_snap,
        )
        _LOG.info("All active AGY agents finished in Away Mode; sending consolidated summary for %d task(s)", len(batch))
        return self._send_to_owner("interactive", card)

    # ---------------- Background loops (Watchdog + Hook Queue) ----------------

    def _watchdog_loop(self) -> None:
        _LOG.info("Approval watchdog thread started (interval=%ss, stable=%ss)", self.config.watchdog_interval_sec, self.config.watchdog_stable_sec)
        # Initial warm scan + non-blocking sync of Away Mode & Remote Control state with local Dashboard
        try:
            ok_aw, _, aw_data, _ = _http_json(f"{_dashboard_base()}/api/away-mode?refresh=0", method="GET", timeout=2.0)
            if ok_aw and isinstance(aw_data, dict):
                self._record_ops_cache(away_res=aw_data)
                if isinstance(aw_data.get("away_mode"), dict):
                    self._set_away_mode_active(bool(aw_data["away_mode"].get("enabled")))
            ok_rc, _, rc_data, _ = _http_json(f"{_dashboard_base()}/api/remote-control?refresh=0", method="GET", timeout=2.0)
            if ok_rc and isinstance(rc_data, dict):
                self._record_ops_cache(rc_res=rc_data)
        except Exception:
            pass
        try:
            self.sessions.scan_and_refresh(fetch_tails=True)
        except Exception as exc:
            _LOG.warning("Initial scan failed: %s", exc)

        last_ops_warm = 0.0
        while not self._stop_event.is_set():
            wait_sec = 6.0 if self._away_mode_active else float(self.config.watchdog_interval_sec)
            if self._stop_event.wait(timeout=wait_sec):
                break
            try:
                now_mono = time.monotonic()
                if (now_mono - last_ops_warm) >= 20.0:
                    last_ops_warm = now_mono
                    try:
                        ok_aw, _, aw_data, _ = _http_json(f"{_dashboard_base()}/api/away-mode?refresh=0", method="GET", timeout=1.0)
                        if ok_aw and isinstance(aw_data, dict):
                            self._record_ops_cache(away_res=aw_data)
                            if isinstance(aw_data.get("away_mode"), dict) and "enabled" in aw_data["away_mode"]:
                                en = bool(aw_data["away_mode"].get("enabled"))
                                if en != self._away_mode_active:
                                    self._set_away_mode_active(en)
                        ok_rc, _, rc_data, _ = _http_json(f"{_dashboard_base()}/api/remote-control?refresh=0", method="GET", timeout=1.0)
                        if ok_rc and isinstance(rc_data, dict):
                            self._record_ops_cache(rc_res=rc_data)
                    except Exception:
                        pass

                active_sessions, alerts = self.sessions.scan_and_refresh(fetch_tails=True)
                waiting_sids = {
                    int(s["short_id"])
                    for s in active_sessions
                    if s.get("status") == "waiting_approval" and s.get("short_id") is not None
                }
                now_mono = time.monotonic()
                with self._approval_push_lock:
                    for psid in list(self._recent_approval_push.keys()):
                        if psid not in waiting_sids:
                            self._recent_approval_push.pop(psid, None)

                for alert in alerts:
                    sid = int(alert["short_id"])
                    with self._approval_push_lock:
                        recent_at = self._recent_approval_push.get(sid, 0.0)
                    if recent_at > 0 and (now_mono - recent_at) < 100.0:
                        _LOG.info(
                            "Skipping duplicate watchdog alert for #%s (recently pushed via away_pending_approval)",
                            sid,
                        )
                        continue
                    _LOG.info(
                        "Watchdog detected stable approval prompt on #%s [%s]: %s (away_mode=%s)",
                        sid,
                        alert["project"],
                        alert["tool_hint"],
                        self._away_mode_active,
                    )
                    cid_a = str(alert.get("conversation_id") or "").strip()
                    if cid_a:
                        try:
                            brief = get_latest_turn_brief(cid_a, is_session_running=True)
                            if brief:
                                alert["context_brief"] = brief
                        except Exception:
                            pass
                    rc_snap = self._get_global_ops_snapshot(refresh=False).get("remote_control")
                    self._send_to_owner(
                        "interactive",
                        build_approval_alert_card(
                            alert,
                            strong_mode=self._away_mode_active,
                            remote_control=rc_snap,
                        ),
                    )

                # Track state transitions for Away Mode completion rollup (fallback if Stop hook missed)
                seen_keys_tick = set()
                now_wall = int(time.time())
                for s in active_sessions:
                    sk = str(s.get("session_key") or s.get("short_id") or "")
                    seen_keys_tick.add(sk)
                    cur_st = str(s.get("status") or "idle")
                    prev_st = self._prev_agent_states.get(sk)
                    self._prev_agent_states[sk] = cur_st
                    if (
                        self._away_mode_active
                        and prev_st in ("running", "waiting_approval")
                        and cur_st in ("idle", "error")
                    ):
                        hook_age = now_wall - int(s.get("hook_updated_at") or 0)
                        if hook_age > 25:
                            self._record_away_completion(s, stop_info=None)
                for stale_k in [k for k in self._prev_agent_states if k not in seen_keys_tick]:
                    self._prev_agent_states.pop(stale_k, None)

                if self._watch_enabled:
                    self._maybe_auto_attach_live_from_watchdog(active_sessions)
                    self._maybe_auto_attach_focus_from_watchdog(active_sessions)

                if self._periodic_broadcast_sec > 0:
                    self._maybe_emit_periodic_global_live(active_sessions)

                if self._away_mode_active:
                    self._maybe_flush_away_summary(active_sessions)
            except Exception as exc:
                _LOG.warning("Watchdog tick failed: %s", exc)

    def _drain_stop_queue(self) -> None:
        try:
            entries = sorted(
                fn for fn in os.listdir(QUEUE_DIR) if fn.startswith("stop_") and fn.endswith(".json")
            )
        except OSError:
            return

        now = time.monotonic()
        # Clean old dedupe entries
        for k, ts in list(self._stop_dedupe.items()):
            if (now - ts) > 300:
                self._stop_dedupe.pop(k, None)

        processed_any = False
        for fn in entries:
            full = os.path.join(QUEUE_DIR, fn)
            try:
                with open(full, "r", encoding="utf-8") as f:
                    ev = json.load(f)
            except Exception:
                try:
                    os.unlink(full)
                except OSError:
                    pass
                continue
            try:
                os.unlink(full)
            except OSError:
                pass
            if not isinstance(ev, dict):
                continue

            stop_info = self.sessions.ingest_stop_hook_event(ev)
            if not stop_info:
                continue

            reason = str(stop_info.get("reason") or "").upper()
            if "CANCEL" in reason or "INTERRUPT" in reason:
                continue

            cid = str(stop_info.get("conversation_id") or "")
            step_idx = int(stop_info.get("end_step_index") or 0)
            dkey = (cid or str(stop_info["session"]["session_key"]), step_idx)
            if dkey in self._stop_dedupe and (now - self._stop_dedupe[dkey]) < 15.0:
                continue
            self._stop_dedupe[dkey] = now
            processed_any = True

            _LOG.info(
                "Stop hook event processed for #%s [%s] reason=%s",
                stop_info["session"]["short_id"],
                stop_info["session"]["project"],
                stop_info.get("reason"),
            )
            focus_id = None
            with self._cfg_lock:
                focus_id = self.config.focus_session_id

            # Finalize Focus live-stream card in-place when active; otherwise push standard Stop card
            if not self._finalize_focus_on_stop(stop_info):
                rc_snap = self._get_global_ops_snapshot(refresh=False).get("remote_control")
                self._send_to_owner("interactive", build_stop_done_card(stop_info, focus_id, remote_control=rc_snap))

            if self._away_mode_active:
                self._record_away_completion(stop_info["session"], stop_info=stop_info)

        if processed_any and self._away_mode_active:
            try:
                active_sessions, _ = self.sessions.scan_and_refresh(fetch_tails=True)
                self._maybe_flush_away_summary(active_sessions)
            except Exception as exc:
                _LOG.warning("Away batch flush check failed after stop hook: %s", exc)

    def _drain_notify_queue(self, queue_dir: Optional[str] = None) -> int:
        qdir = queue_dir or QUEUE_DIR
        try:
            entries = sorted(
                fn for fn in os.listdir(qdir) if fn.startswith("notify_") and fn.endswith(".json")
            )
        except OSError:
            return 0

        now_mono = time.monotonic()
        now_wall = int(time.time())
        for k, ts_m in list(self._notify_dedupe.items()):
            ttl_m = 10800.0 if (isinstance(k, tuple) and len(k) >= 1 and k[0] == "away_health_warning") else 600.0
            if (now_mono - ts_m) > ttl_m:
                self._notify_dedupe.pop(k, None)

        dispatched = 0
        for fn in entries:
            full = os.path.join(qdir, fn)
            try:
                with open(full, "r", encoding="utf-8") as f:
                    ev = json.load(f)
            except Exception:
                try:
                    os.unlink(full)
                except OSError:
                    pass
                continue
            try:
                os.unlink(full)
            except OSError:
                pass
            if not isinstance(ev, dict):
                continue
            schema = str(ev.get("schema") or "")
            if schema and schema != "agy_system_notice_v1":
                continue

            ev_ts = int(ev.get("ts") or 0)
            if ev_ts > 0 and abs(now_wall - ev_ts) > 3600:
                _LOG.info("Skipping stale notify event kind=%s age=%ss", ev.get("kind"), now_wall - ev_ts)
                continue

            kind = redact_secrets(str(ev.get("kind") or "system_notice")).strip()
            dedupe_key = redact_secrets(str(ev.get("dedupe_key") or kind)).strip()
            severity = str(ev.get("severity") or "info").lower()
            if kind in ("away_mode_enabled", "away_mode_disabled", "away_pending_approval"):
                cooldown = 20.0
            elif kind == "away_health_warning":
                cooldown = 7200.0
            elif severity == "error" or "circuit" in kind:
                cooldown = 300.0
            else:
                cooldown = 120.0
            dkey = (kind, dedupe_key)
            prev_ts = self._notify_dedupe.get(dkey)
            if prev_ts is not None and (now_mono - prev_ts) < cooldown:
                continue
            self._notify_dedupe[dkey] = now_mono

            if kind == "away_mode_enabled":
                self._set_away_mode_active(True)
            elif kind == "away_mode_disabled":
                self._set_away_mode_active(False)

            raw_details = ev.get("details") if isinstance(ev.get("details"), dict) else {}
            safe_details: Dict[str, Any] = {}
            for dk, dv in raw_details.items():
                key_s = str(dk)
                if isinstance(dv, str):
                    max_len = 1600 if key_s == "checks_text" else 320
                    safe_details[key_s] = redact_secrets(dv)[:max_len]
                else:
                    safe_details[key_s] = dv

            if kind == "away_pending_approval":
                matched_sess = self.sessions.match_session_for_notice(
                    conv_id=str(safe_details.get("conv_id") or ""),
                    root_id=str(safe_details.get("root_id") or ""),
                    cwd=str(safe_details.get("cwd") or ""),
                    refresh_if_miss=True,
                )
                if matched_sess:
                    sid = int(matched_sess["short_id"])
                    safe_details["sid"] = sid
                    if matched_sess.get("project"):
                        safe_details["project"] = str(matched_sess["project"])
                    with self._approval_push_lock:
                        self._recent_approval_push[sid] = now_mono
                    try:
                        ok_tail, raw_tail = self.sessions.fetch_live_tail(matched_sess, max_lines=22)
                        if ok_tail and raw_tail:
                            cleaned_tail = redact_secrets(clean_terminal_tail(raw_tail, max_lines=16))
                            if cleaned_tail:
                                safe_details["terminal_tail"] = cleaned_tail[:1800]
                    except Exception:
                        pass
                conv_for_brief = str(
                    safe_details.get("conv_id")
                    or (matched_sess.get("conversation_id") if matched_sess else "")
                    or ""
                ).strip()
                if conv_for_brief:
                    try:
                        brief = get_latest_turn_brief(conv_for_brief, is_session_running=True)
                        if brief and brief.get("user_prompt"):
                            tno = brief.get("turn_no")
                            safe_details["context_intent"] = (
                                (f"T{tno} " if tno else "") + str(brief["user_prompt"])
                            )[:200]
                    except Exception:
                        pass

            safe_ev = {
                "schema": "agy_system_notice_v1",
                "ts": ev_ts or now_wall,
                "kind": kind,
                "severity": severity,
                "title": redact_secrets(str(ev.get("title") or "AGY 系统通知"))[:140],
                "summary": redact_secrets(str(ev.get("summary") or ""))[:420],
                "details": safe_details,
            }
            _LOG.info("Dispatching system notice card kind=%s severity=%s", kind, severity)
            rc_snap = self._get_global_ops_snapshot(refresh=False).get("remote_control")
            if self._send_to_owner("interactive", build_system_notice_card(safe_ev, remote_control=rc_snap)):
                dispatched += 1
        return dispatched

    def _queue_loop(self) -> None:
        """Listen on Unix DGRAM wake socket (with 1.0s fallback poll) for Stop hook notifications."""
        ensure_directories()
        try:
            if os.path.exists(WAKE_SOCK_PATH):
                os.unlink(WAKE_SOCK_PATH)
        except OSError:
            pass

        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            sock.bind(WAKE_SOCK_PATH)
            os.chmod(WAKE_SOCK_PATH, 0o600)
            sock.setblocking(False)
        except Exception as exc:
            _LOG.warning("Could not bind wake socket %s (falling back to 1s polling): %s", WAKE_SOCK_PATH, exc)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
                sock = None

        self._drain_stop_queue()
        self._drain_notify_queue()
        try:
            while not self._stop_event.is_set():
                if sock is not None:
                    r, _, _ = select.select([sock], [], [], 1.0)
                    if r:
                        try:
                            while sock.recv(1024):
                                pass
                        except BlockingIOError:
                            pass
                        except Exception:
                            pass
                else:
                    if self._stop_event.wait(timeout=1.0):
                        break
                self._drain_stop_queue()
                self._drain_notify_queue()
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

    def run_forever(self) -> int:
        _setup_logging()
        self.config = BridgeConfig.load(self._config_path)
        register_secret_literal(self.config.app_secret)
        if not self.config.app_id or not self.config.app_secret:
            _LOG.error("Missing app_id or app_secret in %s", self._config_path)
            return 2

        self._api_client = self._build_api_client()

        _LOG.info(
            "Starting agy-feishu-bridge (brand=%s domain=%s no_proxy_active=%s)",
            self.config.brand,
            self.config.domain,
            bool(os.environ.get("NO_PROXY")),
        )
        with self._cfg_lock:
            if not self.config.allowed_open_ids:
                _LOG.info(
                    "No owner paired yet. Retrieve your local 6-digit pairing code via `~/.gemini/feishu_bridge/agy-feishu pair-code` and send `/pair <code>` to your bot."
                )
            else:
                _LOG.info("Authorized open_id count: %d", len(self.config.allowed_open_ids))

        # Start Watchdog, Hook Queue & Focus Live-Stream consumer threads before entering blocking lark.ws loop
        t_watch = threading.Thread(target=self._watchdog_loop, name="watchdog", daemon=True)
        t_queue = threading.Thread(target=self._queue_loop, name="hook-queue", daemon=True)
        t_focus = threading.Thread(target=self._focus_stream_loop, name="focus-stream", daemon=True)
        t_watch.start()
        t_queue.start()
        t_focus.start()

        builder = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self.on_message_receive)
            .register_p2_card_action_trigger(self.on_card_action)
        )
        registered_handlers = ["im.message.receive_v1", "card.action.trigger"]
        if hasattr(builder, "register_p2_application_bot_menu_v6"):
            builder = builder.register_p2_application_bot_menu_v6(self.on_bot_menu)
            registered_handlers.append("application.bot.menu_v6")
        else:
            _LOG.warning("lark_oapi EventDispatcherHandlerBuilder lacks register_p2_application_bot_menu_v6")
        event_handler = builder.build()
        _LOG.info("Registered WS event handlers: %s", ", ".join(registered_handlers))

        ws_client = lark.ws.Client(
            app_id=self.config.app_id,
            app_secret=self.config.app_secret,
            log_level=lark.LogLevel.INFO,
            event_handler=event_handler,
            domain=self.config.domain,
            auto_reconnect=True,
        )

        def _handle_sig(signum: int, frame: Any) -> None:
            _LOG.info("Received signal %d, shutting down...", signum)
            self._stop_event.set()
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

        try:
            ws_client.start()
        except Exception as exc:
            msg = str(exc)
            _LOG.error("WebSocket client exited with error: %s", msg)
            if "1000040351" in msg or "Incorrect domain name" in msg:
                other = "feishu" if self.config.brand == "lark" else "lark"
                other_domain = domain_for_brand(other)
                _LOG.error(
                    "检测到 1000040351 Incorrect domain name！当前域名为 %s，若你的应用建在 %s，请运行: agy-feishu domain %s && agy-feishu restart",
                    self.config.domain,
                    other_domain,
                    other,
                )
                time.sleep(8)
            return 1
        finally:
            self._stop_event.set()
            try:
                self._executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        return 0


def run_daemon() -> int:
    app = FeishuBridgeApp()
    return app.run_forever()
