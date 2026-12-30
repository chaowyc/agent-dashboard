"""HTTP JSON API & static web server for the AGY Thread Token Dashboard."""

from __future__ import annotations

import gzip
import json
import mimetypes
import os
import sys
import threading
import time
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from .collector import AgyTokenCollector
from .mcp_bridge import BridgeError, HANDOFF_ID, MCPBridge
from .model_fingerprint import FingerprintError, ModelFingerprintEngine, PROBE_ID_RE
from .mobile_auth import MobileAuthManager, classify_client_ip, render_qr_svg, resolve_mobile_auth_config_path
from .mobile_gateway import MOBILE_CAPABILITIES, MobileGateway
from .server_sse import _EventBus, _EventSubscriber
from .ws_server import MobileWebSocketHub, compute_ws_accept, serve_ws_client_loop


STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def create_handler(
    collector: AgyTokenCollector,
    *,
    auth_manager: MobileAuthManager | None = None,
    ws_hub: MobileWebSocketHub | None = None,
    mobile_gateway: MobileGateway | None = None,
    server_meta: dict[str, Any] | None = None,
    event_bus: _EventBus | None = None,
    stats_cache_ttl_sec: float = 1.5,
    mcp_bridge: MCPBridge | None = None,
    fingerprint_engine: ModelFingerprintEngine | None = None,
) -> type[BaseHTTPRequestHandler]:
    default_cli = os.path.abspath(os.path.expanduser("~/.gemini/antigravity-cli"))
    is_custom_cli = os.path.abspath(collector.cli_dir) != default_cli

    if auth_manager is None:
        auth_manager = MobileAuthManager(
            config_path=resolve_mobile_auth_config_path(collector.cli_dir)
        )
    if ws_hub is None:
        ws_hub = MobileWebSocketHub()
    if mobile_gateway is None:
        mobile_gateway = MobileGateway(
            collector=collector,
            ws_hub=ws_hub,
            enable_probe=(not is_custom_cli),
        )
    if server_meta is None:
        server_meta = {"bind_host": "127.0.0.1", "port": 8795}
    if event_bus is None:
        event_bus = server_meta.get("event_bus")
    if event_bus is None:
        event_bus = _EventBus()
    server_meta["event_bus"] = event_bus

    _auth_mgr = auth_manager
    bridge = mcp_bridge if mcp_bridge is not None else MCPBridge()
    if fingerprint_engine is None:
        fp_db_p = (
            os.path.join(collector.cli_dir, ".review_data", "model_fingerprints.db")
            if is_custom_cli
            else None
        )
        cdx_coll = getattr(collector, "codex_collector", None)
        dsh_coll = getattr(collector, "deepseek_collector", None)
        fp_cdx_dir = (
            getattr(cdx_coll, "codex_dir", None)
            if cdx_coll is not None
            else (os.path.join(collector.cli_dir, "_isolated_codex") if is_custom_cli else None)
        )
        fp_dsh_dir = (
            getattr(dsh_coll, "dsh_dir", None)
            if dsh_coll is not None
            else (os.path.join(collector.cli_dir, "_isolated_dsh") if is_custom_cli else None)
        )
        fp_desk_dir = (
            os.path.join(collector.cli_dir, "_isolated_desktop")
            if is_custom_cli
            else getattr(collector, "desktop_dir", None)
        )
        fp_engine = ModelFingerprintEngine(
            collector=collector if hasattr(collector, "collect") else None,
            mobile_gateway=mobile_gateway,
            db_path=fp_db_p,
            cli_dir=collector.cli_dir,
            desktop_dir=fp_desk_dir,
            codex_dir=fp_cdx_dir,
            dsh_dir=fp_dsh_dir,
        )
    else:
        fp_engine = fingerprint_engine
    _ws_hub = ws_hub
    _mobile_gw = mobile_gateway
    _srv_meta = server_meta
    _event_bus = event_bus
    _stats_ttl = max(0.0, float(stats_cache_ttl_sec))
    _stats_cache: dict[str, tuple[float, bytes, bytes, dict[str, Any]]] = {}
    _stats_cache_lock = threading.Lock()
    _stats_cache_gen = 0

    def _invalidate_stats_cache() -> None:
        nonlocal _stats_cache_gen
        with _stats_cache_lock:
            _stats_cache_gen += 1
            _stats_cache.clear()

    def _on_bus_publish(ev_name: str, _data: dict[str, Any]) -> None:
        if ev_name not in ("fingerprint.changed", "mcp_bridge.changed"):
            _invalidate_stats_cache()
        if ev_name in ("control.changed", "approvals.changed") and any(
            c.fleet_stream for c in _ws_hub.snapshot_clients()
        ):
            threading.Thread(
                target=_mobile_gw.broadcast_fleet_update,
                kwargs={"force": False, "use_cached_colab": True},
                daemon=True,
            ).start()

    if hasattr(_event_bus, "add_publish_hook"):
        _event_bus.add_publish_hook(_on_bus_publish)
    if hasattr(_mobile_gw, "add_control_change_hook"):
        _mobile_gw.add_control_change_hook(
            lambda tgt, act: _event_bus.publish("control.changed", {"target": tgt, "action": act})
        )

    _static_cache: dict[str, tuple[int, int, str, bytes, bytes, str]] = {}
    _static_lock = threading.Lock()
    _BENIGN_SOCK_ERRNOS = frozenset({32, 54, 104, 110})

    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        auth_manager = _auth_mgr
        ws_hub = _ws_hub
        mobile_gateway = _mobile_gw
        server_meta = _srv_meta
        event_bus = _event_bus

        def setup(self) -> None:
            super().setup()
            if hasattr(self.connection, "settimeout"):
                try:
                    self.connection.settimeout(30.0)
                except OSError:
                    pass

        def handle_one_request(self) -> None:
            try:
                super().handle_one_request()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                self.close_connection = True
            except OSError as exc:
                if getattr(exc, "errno", None) in _BENIGN_SOCK_ERRNOS:
                    self.close_connection = True
                else:
                    raise

        def log_message(self, format: str, *args: object) -> None:
            # Keep server stdout quiet and clean
            pass

        def _accepts_gzip(self) -> bool:
            ae = str(self.headers.get("Accept-Encoding") or "").lower()
            return "gzip" in ae

        def _send_bytes(
            self,
            status: int,
            content_type: str,
            body: bytes,
            *,
            cache_control: str = "no-store",
            allow_gzip: bool = True,
            pre_gzipped: bytes | None = None,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            use_gz = allow_gzip and self._accepts_gzip() and (pre_gzipped is not None or len(body) >= 1024)
            payload = (
                pre_gzipped
                if (use_gz and pre_gzipped is not None)
                else (gzip.compress(body, compresslevel=5) if use_gz else body)
            )
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", cache_control)
                if allow_gzip:
                    self.send_header("Vary", "Accept-Encoding")
                if use_gz:
                    self.send_header("Content-Encoding", "gzip")
                if extra_headers:
                    for hk, hv in extra_headers:
                        self.send_header(hk, hv)
                self.end_headers()
                if payload:
                    self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                self.close_connection = True
            except OSError as exc:
                if getattr(exc, "errno", None) in _BENIGN_SOCK_ERRNOS:
                    self.close_connection = True
                else:
                    raise

        def _send_json(self, status: int, data: object) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                status,
                "application/json; charset=utf-8",
                body,
                cache_control="no-store",
                allow_gzip=True,
            )

        def _send_svg(self, status: int, svg_text: str) -> None:
            body = svg_text.encode("utf-8")
            self._send_bytes(
                status,
                "image/svg+xml; charset=utf-8",
                body,
                cache_control="no-store",
                allow_gzip=True,
            )

        def _authorize_http(self, qs: dict[str, list[str]], *, allow_query_token: bool = False) -> bool:
            client_ip = str(self.client_address[0] if self.client_address else "")
            auth_hdr = str(self.headers.get("Authorization") or "")
            q_tok = str((qs.get("token", [""])[0] or "")) if allow_query_token else ""
            allowed, status_code, err_code, client_kind = auth_manager.authorize_request(
                client_ip=client_ip,
                auth_header=auth_hdr,
                query_token=q_tok,
            )
            if not allowed:
                msg = (
                    "Access restricted to loopback, Tailscale (100.64.0.0/10), or opt-in private LAN"
                    if status_code == 403
                    else (
                        "Authorization: Bearer <token> header (or ?token= for WS/SSE) is required"
                        if allow_query_token
                        else "Authorization: Bearer <token> header is required for REST endpoints"
                    )
                )
                self._send_json(
                    status_code,
                    {
                        "ok": False,
                        "error": err_code,
                        "client_kind": client_kind,
                        "message": msg,
                    },
                )
                return False
            return True

        def _serve_static(self, rel_path: str) -> None:
            safe_rel = os.path.normpath(rel_path).lstrip(os.sep)
            if safe_rel.startswith(".."):
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            static_root = os.path.realpath(STATIC_DIR)
            real_target = os.path.realpath(os.path.join(static_root, safe_rel))
            if real_target != static_root and not real_target.startswith(static_root + os.sep):
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            try:
                st = os.stat(real_target)
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if not os.path.isfile(real_target):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            with _static_lock:
                cached = _static_cache.get(real_target)
                if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                    _, _, ctype, content, gz_content, etag = cached
                else:
                    ctype, _ = mimetypes.guess_type(real_target)
                    if not ctype:
                        ctype = "application/octet-stream"
                    if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                        ctype += "; charset=utf-8"
                    with open(real_target, "rb") as f:
                        content = f.read()
                    gz_content = gzip.compress(content, compresslevel=6) if len(content) >= 1024 else b""
                    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
                    _static_cache[real_target] = (st.st_mtime_ns, st.st_size, ctype, content, gz_content, etag)

            inm = str(self.headers.get("If-None-Match") or "").strip()
            if etag in inm:
                try:
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Vary", "Accept-Encoding")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                    self.close_connection = True
                except OSError as exc:
                    if getattr(exc, "errno", None) in _BENIGN_SOCK_ERRNOS:
                        self.close_connection = True
                    else:
                        raise
                return

            self._send_bytes(
                HTTPStatus.OK,
                ctype,
                content,
                cache_control="no-cache",
                allow_gzip=bool(gz_content),
                pre_gzipped=gz_content or None,
                extra_headers=[("ETag", etag)],
            )

        def _read_json_body(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"})
                return None
            if length < 0 or length > 4 * 1024 * 1024:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "payload_too_large"})
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
            except Exception:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json"})
                return None
            if not isinstance(data, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "expected_json_object"})
                return None
            return data

        @staticmethod
        def _parse_int_qs(
            qs: dict[str, list[str]],
            name: str,
            default: int,
            *,
            min_val: int = 0,
            max_val: int = 500,
        ) -> int:
            raw = (qs.get(name, [str(default)])[0] or str(default)).strip()
            try:
                val = int(raw)
            except ValueError:
                val = default
            return max(min_val, min(val, max_val))

        def _handle_ws_mobile(self, qs: dict[str, list[str]]) -> None:
            upgrade_hdr = str(self.headers.get("Upgrade") or "").strip().lower()
            sec_key = str(self.headers.get("Sec-WebSocket-Key") or "").strip()
            if upgrade_hdr != "websocket" or not sec_key:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "expected_websocket_upgrade"},
                )
                return

            accept = compute_ws_accept(sec_key)
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n"
                "Cache-Control: no-store\r\n"
                "\r\n"
            ).encode("ascii")
            self.wfile.write(resp)
            self.wfile.flush()
            self.close_connection = True

            client_ip = str(self.client_address[0] if self.client_address else "")
            cli = ws_hub.register(self.connection, client_ip)
            init_sid = (qs.get("session_id", [""])[0] or "").strip()
            if init_sid and init_sid != "*":
                cli.subscribed_session_id = init_sid
            cli.terminal_stream = (qs.get("terminal_stream", ["0"])[0] or "0").lower() in (
                "1",
                "true",
                "yes",
            )
            cli.fleet_stream = (qs.get("fleet", ["0"])[0] or "0").lower() in (
                "1",
                "true",
                "yes",
            )
            serve_ws_client_loop(
                cli,
                ws_hub,
                on_message=mobile_gateway.handle_ws_message,
                on_connect=mobile_gateway.handle_ws_connect,
            )

        def _handle_sse_events(self, qs: dict[str, list[str]]) -> None:
            self.close_connection = True
            once = (qs.get("once", ["0"])[0] or "0").lower() in ("1", "true", "yes")
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.wfile.write(b'event: connected\ndata: {"ok":true}\n\n')
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                return
            except OSError as exc:
                if getattr(exc, "errno", None) in _BENIGN_SOCK_ERRNOS:
                    return
                raise

            if once:
                return

            stop_ev = _srv_meta.get("stop_event")
            sub = _event_bus.subscribe()
            try:
                while not (stop_ev is not None and stop_ev.is_set()):
                    batch: list[tuple[str, str]] = []
                    with sub.cond:
                        if sub.closed:
                            break
                        if not sub.queue:
                            sub.cond.wait(timeout=15.0)
                        if sub.closed:
                            break
                        while sub.queue:
                            batch.append(sub.queue.popleft())
                    if stop_ev is not None and stop_ev.is_set():
                        break
                    if batch:
                        chunks = [
                            f"event: {ev_name}\ndata: {ev_data}\n\n".encode("utf-8")
                            for ev_name, ev_data in batch
                        ]
                        self.wfile.write(b"".join(chunks))
                    else:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                pass
            except OSError as exc:
                if getattr(exc, "errno", None) not in _BENIGN_SOCK_ERRNOS:
                    raise
            finally:
                _event_bus.unsubscribe(sub)

        def do_OPTIONS(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if not self._authorize_http(qs):
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Allow", "GET, POST, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            # RFC 6750 §2.3: accept ?token= fallback ONLY for browser WebSocket/EventSource streams
            if not self._authorize_http(qs, allow_query_token=path in ("/ws/mobile", "/api/events")):
                return

            if path == "/ws/mobile":
                self._handle_ws_mobile(qs)
                return

            if path == "/api/mobile/pairing":
                ascii_qr = (qs.get("ascii", ["0"])[0] or "0").lower() in ("1", "true", "yes")
                fmt = (qs.get("format", ["json"])[0] or "json").strip().lower()
                info = auth_manager.build_pairing_info(
                    port=int(server_meta.get("port") or 8795),
                    bind_host=str(server_meta.get("bind_host") or "127.0.0.1"),
                    include_secret=True,
                    include_qr_ascii=ascii_qr,
                )
                if fmt == "svg":
                    svg = render_qr_svg(str(info.get("pair_uri") or ""))
                    self._send_svg(HTTPStatus.OK, svg)
                    return
                self._send_json(HTTPStatus.OK, info)
                return

            if path == "/api/mobile/overview":
                window = (qs.get("window", ["5h"])[0] or "5h").lower()
                win_key = window if window in ("1h", "5h", "24h", "7d", "all") else "5h"
                jobs_limit = self._parse_int_qs(qs, "jobs_limit", 20, min_val=1, max_val=100)
                external_limit = self._parse_int_qs(qs, "external_limit", 20, min_val=1, max_val=100)
                refresh = (qs.get("refresh", ["0"])[0] or "0").lower() in ("1", "true", "yes")
                if refresh:
                    _invalidate_stats_cache()
                stats_payload: dict[str, Any] | None = None
                if not refresh and _stats_ttl > 0.0:
                    now_mono = time.monotonic()
                    with _stats_cache_lock:
                        cached_stats = _stats_cache.get(win_key)
                        if cached_stats is not None and now_mono < cached_stats[0]:
                            stats_payload = cached_stats[3]
                if stats_payload is None:
                    with _stats_cache_lock:
                        start_gen = _stats_cache_gen
                    stats_payload = collector.collect(
                        window=win_key,
                        refresh_quota=refresh,
                        blocking_quota=False,
                    )
                    if _stats_ttl > 0.0 and not refresh:
                        body_b = json.dumps(stats_payload, ensure_ascii=False).encode("utf-8")
                        gz_b = gzip.compress(body_b, compresslevel=5) if len(body_b) >= 1024 else b""
                        with _stats_cache_lock:
                            if _stats_cache_gen == start_gen:
                                _stats_cache[win_key] = (
                                    time.monotonic() + _stats_ttl,
                                    body_b,
                                    gz_b,
                                    stats_payload,
                                )
                overview = mobile_gateway.get_overview(
                    window=win_key,
                    stats_payload=stats_payload,
                    jobs_limit=jobs_limit,
                    external_limit=external_limit,
                )
                self._send_json(HTTPStatus.OK, overview)
                return

            if path == "/api/mobile/sessions":
                active_only = (qs.get("active_only", ["0"])[0] or "0").lower() in ("1", "true", "yes")
                include_subagents = (qs.get("include_subagents", ["0"])[0] or "0").lower() in (
                    "1",
                    "true",
                    "yes",
                )
                query = (qs.get("q", [""])[0] or "").strip()
                limit = self._parse_int_qs(qs, "limit", 80, min_val=1, max_val=300)
                payload = mobile_gateway.get_sessions(
                    active_only=active_only,
                    limit=limit,
                    include_subagents=include_subagents,
                    query=query,
                )
                self._send_json(HTTPStatus.OK, payload)
                return

            if path.startswith("/api/mobile/sessions/"):
                rel = path[len("/api/mobile/sessions/") :]
                parts = [unquote(p) for p in rel.split("/") if p != ""]
                if not parts:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing_session_id"})
                    return
                sid = parts[0]
                if len(parts) == 1:
                    detail = mobile_gateway.get_session_detail(sid)
                    if detail is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_not_found"})
                        return
                    self._send_json(HTTPStatus.OK, detail)
                    return
                if len(parts) == 2 and parts[1] == "turns":
                    from_turn = self._parse_int_qs(qs, "from_turn", 0, min_val=0, max_val=100000)
                    limit = self._parse_int_qs(qs, "limit", 30, min_val=1, max_val=200)
                    order = (qs.get("order", ["asc"])[0] or "asc").strip().lower()
                    include_thinking = (qs.get("include_thinking", ["0"])[0] or "0").lower() in (
                        "1",
                        "true",
                        "yes",
                    )
                    include_steps = (qs.get("include_steps", ["1"])[0] or "1").lower() not in (
                        "0",
                        "false",
                        "no",
                    )
                    turns_res = mobile_gateway.get_session_turns(
                        sid,
                        from_turn=from_turn,
                        limit=limit,
                        order=order,
                        include_thinking=include_thinking,
                        include_steps=include_steps,
                    )
                    if turns_res is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_not_found"})
                        return
                    self._send_json(HTTPStatus.OK, turns_res)
                    return
                if len(parts) == 2 and parts[1] == "terminal":
                    max_lines = self._parse_int_qs(qs, "max_lines", 80, min_val=10, max_val=300)
                    snap = mobile_gateway.get_terminal_snapshot(sid, max_lines=max_lines)
                    code = int(snap.pop("status_code", HTTPStatus.OK if snap.get("ok") else HTTPStatus.BAD_REQUEST))
                    self._send_json(code, snap)
                    return
                if len(parts) == 2 and parts[1] == "git-diff":
                    file_path = (qs.get("file", [""])[0] or "").strip()
                    staged = (qs.get("staged", ["0"])[0] or "0").lower() in ("1", "true", "yes")
                    diff_res = mobile_gateway.get_git_diff(sid, file_path=file_path, staged=staged)
                    code = int(
                        diff_res.pop("status_code", HTTPStatus.OK if diff_res.get("ok") else HTTPStatus.BAD_REQUEST)
                    )
                    self._send_json(code, diff_res)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})
                return

            if path == "/api/stats":
                window = (qs.get("window", ["5h"])[0] or "5h").lower()
                win_key = window if window in ("1h", "5h", "24h", "7d", "all") else "5h"
                refresh_quota = (qs.get("refresh_quota", ["0"])[0] or "0").lower() in ("1", "true", "yes")
                force_refresh = refresh_quota or (
                    (qs.get("refresh", ["0"])[0] or "0").lower() in ("1", "true", "yes")
                )
                if force_refresh:
                    _invalidate_stats_cache()
                if not force_refresh and _stats_ttl > 0.0:
                    now_mono = time.monotonic()
                    with _stats_cache_lock:
                        cached_stats = _stats_cache.get(win_key)
                        if cached_stats is not None and now_mono < cached_stats[0]:
                            body_b, gz_b = cached_stats[1], cached_stats[2]
                        else:
                            cached_stats = None
                    if cached_stats is not None:
                        self._send_bytes(
                            HTTPStatus.OK,
                            "application/json; charset=utf-8",
                            body_b,
                            cache_control="no-store",
                            allow_gzip=True,
                            pre_gzipped=gz_b or None,
                        )
                        return
                with _stats_cache_lock:
                    start_gen = _stats_cache_gen
                payload = collector.collect(
                    window=win_key,
                    refresh_quota=refresh_quota,
                    blocking_quota=False,
                )
                body_b = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                gz_b = gzip.compress(body_b, compresslevel=5) if len(body_b) >= 1024 else b""
                if _stats_ttl > 0.0:
                    with _stats_cache_lock:
                        if _stats_cache_gen == start_gen:
                            _stats_cache[win_key] = (
                                time.monotonic() + _stats_ttl,
                                body_b,
                                gz_b,
                                payload,
                            )
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    body_b,
                    cache_control="no-store",
                    allow_gzip=True,
                    pre_gzipped=gz_b or None,
                )
                return

            if path == "/api/review":
                range_key = (qs.get("range", ["all"])[0] or "all").lower()
                cwd = (qs.get("cwd", [""])[0] or "").strip()
                status = (qs.get("status", ["all"])[0] or "all").strip()
                query = (qs.get("q", [""])[0] or "").strip()
                agent = (qs.get("agent", [""])[0] or "").strip()
                order = (qs.get("order", ["desc"])[0] or "desc").strip().lower()
                include_subagents = qs.get("include_subagents", ["0"])[0] in ("1", "true", "yes")
                include_turns = qs.get("include_turns", ["0"])[0] in ("1", "true", "yes")
                force_sync = qs.get("sync", ["1"])[0] not in ("0", "false", "no")
                try:
                    limit = int(qs.get("limit", ["200"])[0] or "200")
                except ValueError:
                    limit = 200
                payload = collector.collect_reviews(
                    range_key=range_key,
                    cwd=cwd,
                    status=status,
                    query=query,
                    agent=agent,
                    include_subagents=include_subagents,
                    include_turns=include_turns,
                    order=order,
                    limit=limit,
                    force_sync=force_sync,
                )
                self._send_json(HTTPStatus.OK, payload)
                return

            if path == "/api/review/session":
                sid = (qs.get("id", [""])[0] or "").strip()
                if not sid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing_session_id"})
                    return
                detail = collector.get_review_session(sid, force_sync=False)
                if detail is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "session_not_found"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "session": detail})
                return

            if path == "/api/review/config":
                self._send_json(HTTPStatus.OK, {"ok": True, "config": collector.get_review_config()})
                return

            if path == "/api/remote-control":
                force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                if force_refresh:
                    _invalidate_stats_cache()
                rc_info = collector.get_remote_control_status(force_refresh=force_refresh)
                self._send_json(HTTPStatus.OK, {"ok": True, "remote_control": rc_info})
                return

            if path == "/api/feishu-bridge":
                force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                if force_refresh:
                    _invalidate_stats_cache()
                fb_info = collector.get_feishu_bridge_status(force_refresh=force_refresh)
                self._send_json(HTTPStatus.OK, {"ok": True, "feishu_bridge": fb_info})
                return

            if path == "/api/away-mode":
                force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                if force_refresh:
                    _invalidate_stats_cache()
                away_info = collector.get_away_mode_status(force_refresh=force_refresh)
                self._send_json(HTTPStatus.OK, {"ok": True, "away_mode": away_info})
                return

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if path == "/api/mcp-bridge" or path.startswith("/api/mcp-bridge/"):
                path = urlsplit(self.path).path
                parts = path.split("/")
                try:
                    params = parse_qs(parsed.query, keep_blank_values=True)
                    if path == "/api/mcp-bridge/overview":
                        if params.keys() - {"token", "attention_page"}:
                            raise BridgeError(400, "invalid_parameter", "概览查询参数无效。")
                        pages = params.get("attention_page", ["1"])
                        if len(pages) != 1 or not (pages[0].isascii() and pages[0].isdigit()
                                                   and len(pages[0]) <= 8 and int(pages[0]) > 0):
                            raise BridgeError(400, "invalid_page", "需处理列表页码无效。")
                        page = int(pages[0])
                        snapshot = bridge.overview() if page == 1 else bridge.overview(page)
                    elif len(parts) == 5 and parts[3] == "handoffs":
                        if params.keys() - {"token"}:
                            raise BridgeError(400, "invalid_parameter", "详情查询参数无效。")
                        hid = unquote(parts[4])
                        if not HANDOFF_ID.fullmatch(hid):
                            raise BridgeError(400, "invalid_handoff_id", "交接 ID 格式无效。")
                        snapshot = bridge.handoff(hid)
                    else:
                        raise BridgeError(404, "not_found", "没有这个桥接接口。")
                except BridgeError as exc:
                    self._send_json(exc.status, exc.payload)
                except Exception:
                    self._send_json(503, {"ok": False, "error": "source_unavailable", "message": "暂时无法读取桥接数据。"})
                else:
                    self._send_json(HTTPStatus.OK, snapshot)
                return

            if path == "/api/fingerprint" or path.startswith("/api/fingerprint/"):
                raw_fp_path = urlsplit(self.path).path
                fp_parts = raw_fp_path.split("/")
                try:
                    if raw_fp_path == "/api/fingerprint/overview":
                        lim = self._parse_int_qs(qs, "history_limit", 20, min_val=1, max_val=100)
                        cached_payload = None
                        now_mono = time.monotonic()
                        with _stats_cache_lock:
                            for wk in ("24h", "5h", "7d", "1h", "all"):
                                ent = _stats_cache.get(wk)
                                if ent is not None and now_mono < (ent[0] + 60.0):
                                    cached_payload = ent[3]
                                    break
                        snap = fp_engine.overview(stats=cached_payload, history_limit=lim)
                        self._send_json(HTTPStatus.OK, snap)
                    elif len(fp_parts) == 5 and fp_parts[3] == "runs":
                        pid = unquote(fp_parts[4])
                        if not PROBE_ID_RE.fullmatch(pid):
                            raise FingerprintError(400, "invalid_probe_id", "验真记录 ID 格式无效。")
                        rep = fp_engine.get_probe_report(pid)
                        self._send_json(HTTPStatus.OK, {"ok": True, "report": rep})
                    else:
                        raise FingerprintError(404, "not_found", "没有这个模型验真接口。")
                except FingerprintError as exc:
                    self._send_json(exc.status, exc.payload)
                except Exception:
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"ok": False, "error": "fingerprint_unavailable", "message": "暂时无法读取模型验真数据。"},
                    )
                return

            if path == "/api/events":
                self._handle_sse_events(qs)
                return

            if path in ("/", "/index.html"):
                self._serve_static("index.html")
                return

            self._serve_static(path.lstrip("/"))

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if not self._authorize_http(qs):
                return

            if path == "/api/mobile/pairing/rotate":
                _ = self._read_json_body()
                auth_manager.rotate_token()
                info = auth_manager.build_pairing_info(
                    port=int(server_meta.get("port") or 8795),
                    bind_host=str(server_meta.get("bind_host") or "127.0.0.1"),
                    include_secret=True,
                    include_qr_ascii=False,
                )
                self._send_json(HTTPStatus.OK, info)
                return

            if path == "/api/mobile/pair/verify":
                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    clen = 0
                if 0 < clen <= 65536:
                    self.rfile.read(clen)
                elif clen > 65536:
                    self.close_connection = True
                info = auth_manager.build_pairing_info(
                    port=int(server_meta.get("port") or 8795),
                    bind_host=str(server_meta.get("bind_host") or "127.0.0.1"),
                    include_secret=False,
                    include_qr_ascii=False,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "protocol_version": 1,
                        "capabilities": list(MOBILE_CAPABILITIES),
                        "server_time": int(time.time()),
                        "ws_url": info.get("ws_url"),
                        "tailscale": info.get("tailscale"),
                    },
                )
                return

            if path == "/api/fingerprint/cli/run":
                client_ip = str(self.client_address[0] if self.client_address else "")
                if classify_client_ip(client_ip) != "loopback":
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {
                            "ok": False,
                            "error": "cli_run_loopback_only",
                            "message": "安全策略：后台拉起本机 CLI 验真仅允许从本机回环 (127.0.0.1) 发起。",
                        },
                    )
                    return
                body = self._read_json_body()
                if body is None:
                    return
                raw_timeout = body.get("timeout_sec", 75.0)
                try:
                    timeout_sec = max(5.0, min(120.0, float(raw_timeout)))
                except (TypeError, ValueError):
                    timeout_sec = 75.0
                try:
                    report = fp_engine.run_cli_verification(
                        cli_name=str(body.get("cli") or ""),
                        model=str(body.get("model") or body.get("expected_model") or ""),
                        timeout_sec=timeout_sec,
                    )
                except FingerprintError as exc:
                    self._send_json(exc.status, exc.payload)
                    return
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_GATEWAY,
                        {"ok": False, "error": "cli_run_failed", "message": "后台调用官方 CLI 验真异常，请检查本机 CLI 状态。"},
                    )
                    return
                _event_bus.publish("fingerprint.changed", {"id": report["id"], "verdict": report["verdict"]})
                self._send_json(HTTPStatus.OK, {"ok": True, "report": report})
                return

            if path == "/api/fingerprint/chat/challenge":
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    ch = fp_engine.create_chat_challenge(
                        expected_model=str(body.get("expected_model") or ""),
                        target_session=str(body.get("target_session") or ""),
                        deliver=bool(body.get("deliver", False)),
                    )
                except FingerprintError as exc:
                    self._send_json(exc.status, exc.payload)
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "challenge": ch})
                return

            if path == "/api/fingerprint/chat/verify":
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    res = fp_engine.verify_chat_challenge(
                        str(body.get("challenge_id") or "")
                    )
                except FingerprintError as exc:
                    self._send_json(exc.status, exc.payload)
                    return
                if res.get("status") == "completed" and isinstance(res.get("report"), dict):
                    rep = res["report"]
                    _event_bus.publish("fingerprint.changed", {"id": rep["id"], "verdict": rep["verdict"]})
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/fingerprint/probe":
                client_ip = str(self.client_address[0] if self.client_address else "")
                caller_is_loopback = classify_client_ip(client_ip) == "loopback"
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    report = fp_engine.run_active_probe(
                        claimed_model=str(body.get("claimed_model") or body.get("model") or ""),
                        protocol=str(body.get("protocol") or ""),
                        base_url=str(body.get("base_url") or ""),
                        api_key=str(body.get("api_key") or ""),
                        preset_id=str(body.get("preset_id") or ""),
                        include_cache_probe=bool(body.get("include_cache_probe", True)),
                        allow_local_target=bool(body.get("allow_local_target", False)),
                        caller_is_loopback=caller_is_loopback,
                    )
                except FingerprintError as exc:
                    self._send_json(exc.status, exc.payload)
                    return
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_GATEWAY,
                        {"ok": False, "error": "probe_failed", "message": "主动探针执行异常，请检查端点连通性。"},
                    )
                    return
                _event_bus.publish("fingerprint.changed", {"id": report["id"], "verdict": report["verdict"]})
                self._send_json(HTTPStatus.OK, {"ok": True, "report": report})
                return

            if path == "/api/mobile/fleet/action":
                body = self._read_json_body()
                if body is None:
                    return
                raw_params = body.get("params")
                act_params = raw_params if isinstance(raw_params, dict) else body
                res = mobile_gateway.execute_fleet_action(
                    target=str(body.get("target") or ""),
                    action=str(body.get("action") or ""),
                    params=act_params,
                    notify_hooks=False,
                )
                code = int(res.pop("status_code", HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST))
                if res.get("ok"):
                    _event_bus.publish(
                        "control.changed",
                        {"target": res.get("target") or "", "action": res.get("action") or ""},
                    )
                self._send_json(code, res)
                return

            if path.startswith("/api/mobile/sessions/"):
                rel = path[len("/api/mobile/sessions/") :]
                parts = [unquote(p) for p in rel.split("/") if p != ""]
                if len(parts) == 2 and parts[1] == "send":
                    body = self._read_json_body()
                    if body is None:
                        return
                    res = mobile_gateway.send_message(
                        parts[0],
                        text=str(body.get("text") or ""),
                        plan_first=bool(body.get("plan_first", False)),
                    )
                    code = int(res.pop("status_code", HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST))
                    if res.get("ok"):
                        _event_bus.publish("session.action", {"session_id": res.get("session_id"), "action": "send"})
                    self._send_json(code, res)
                    return
                if len(parts) == 2 and parts[1] == "approve":
                    body = self._read_json_body()
                    if body is None:
                        return
                    res = mobile_gateway.approve(
                        parts[0],
                        decision=str(body.get("decision") or "allow"),
                        force_y=bool(body.get("force_y", False)),
                        force_n=bool(body.get("force_n", False)),
                    )
                    code = int(res.pop("status_code", HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST))
                    if res.get("ok"):
                        _event_bus.publish("session.action", {"session_id": res.get("session_id"), "action": "approve"})
                    self._send_json(code, res)
                    return
                if len(parts) == 2 and parts[1] == "interrupt":
                    body = self._read_json_body()
                    if body is None:
                        return
                    res = mobile_gateway.interrupt(
                        parts[0],
                        signal_name=str(body.get("signal") or "esc"),
                    )
                    code = int(res.pop("status_code", HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST))
                    if res.get("ok"):
                        _event_bus.publish("session.action", {"session_id": res.get("session_id"), "action": "interrupt"})
                    self._send_json(code, res)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})
                return

            if path == "/api/review/hook":
                body = self._read_json_body()
                if body is None:
                    return
                res = collector.ingest_review_hook(body)
                if res.get("ok"):
                    try:
                        mobile_gateway.notify_hook_event(body)
                    except Exception:
                        pass
                    _event_bus.publish(
                        "review.hook",
                        {"session_id": res.get("session_id"), "status": res.get("status")},
                    )
                status_code = HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
                self._send_json(status_code, res)
                return

            if path == "/api/review/config":
                body = self._read_json_body()
                if body is None:
                    return
                cfg = collector.update_review_config(body)
                _event_bus.publish("review.changed", {"reason": "config"})
                self._send_json(HTTPStatus.OK, {"ok": True, "config": cfg})
                return

            if path == "/api/review/summarize":
                body = self._read_json_body()
                if body is None:
                    return
                sid = str(body.get("session_id") or "").strip()
                if not sid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing_session_id"})
                    return
                res = collector.summarize_review_session(sid, async_only=True)
                if res.get("ok"):
                    _event_bus.publish("review.changed", {"reason": "summarize", "session_id": sid})
                self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if path == "/api/remote-control":
                body = self._read_json_body()
                if body is None:
                    return
                action = str(body.get("action") or "").strip().lower()
                if not action and (
                    "auto_reconnect_enabled" in body
                    or "feishu_notify_enabled" in body
                    or "reset_breaker" in body
                ):
                    action = "set_auto_reconnect"
                valid_actions = (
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
                if action not in valid_actions:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": "invalid_action",
                            "message": "action must be one of connect, disconnect, start, stop, restart, reconnect, set_auto_reconnect, reset_breaker",
                        },
                    )
                    return
                if action in ("set_auto_reconnect", "config"):
                    ar_val = body.get("auto_reconnect_enabled")
                    fn_val = body.get("feishu_notify_enabled")
                    res = collector.update_remote_control_config(
                        auto_reconnect_enabled=bool(ar_val) if ar_val is not None else None,
                        feishu_notify_enabled=bool(fn_val) if fn_val is not None else None,
                        reset_breaker=bool(body.get("reset_breaker", False)),
                    )
                    _event_bus.publish("control.changed", {"target": "remote_control", "action": action})
                    self._send_json(HTTPStatus.OK, res)
                    return
                if action == "reset_breaker":
                    reconnect_now = bool(body.get("reconnect", True))
                    has_session = "session" in body
                    has_name = "name" in body and bool(str(body.get("name") or "").strip())
                    res = collector.reset_remote_control_breaker(
                        reconnect_now=reconnect_now,
                        session=bool(body.get("session", False)) if has_session else None,
                        name=str(body.get("name") or "").strip() if has_name else None,
                    )
                    status_code = HTTPStatus.OK if res.get("ok") else HTTPStatus.INTERNAL_SERVER_ERROR
                    if not res.get("ok") and res.get("error") in ("invalid_action", "invalid_name"):
                        status_code = HTTPStatus.BAD_REQUEST
                    if res.get("ok"):
                        _event_bus.publish("control.changed", {"target": "remote_control", "action": action})
                    self._send_json(status_code, res)
                    return
                session_flag = bool(body.get("session", False))
                inst_name = str(body.get("name") or "").strip()
                if action == "connect":
                    has_session = "session" in body
                    has_name = "name" in body and bool(inst_name)
                    res = collector.connect_remote_control(
                        session=session_flag if has_session else None,
                        name=inst_name if has_name else None,
                    )
                elif action in ("restart", "reconnect"):
                    res = collector.reconnect_remote_control(session=session_flag, name=inst_name)
                elif action == "disconnect":
                    res = collector.toggle_remote_control("stop", session=False, name="")
                else:
                    res = collector.toggle_remote_control(action, session=session_flag, name=inst_name)
                if res.get("ok"):
                    status_code = HTTPStatus.OK
                    _event_bus.publish("control.changed", {"target": "remote_control", "action": action})
                elif res.get("error") in ("invalid_action", "invalid_name"):
                    status_code = HTTPStatus.BAD_REQUEST
                else:
                    status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                self._send_json(status_code, res)
                return

            if path == "/api/feishu-bridge":
                body = self._read_json_body()
                if body is None:
                    return
                action = str(body.get("action") or "").strip().lower()
                if action not in ("start", "stop", "restart", "stayawake_on", "stayawake_off"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": "invalid_action",
                            "message": "action must be one of start, stop, restart, stayawake_on, stayawake_off",
                        },
                    )
                    return
                res = collector.toggle_feishu_bridge(action)
                if res.get("ok"):
                    status_code = HTTPStatus.OK
                    _event_bus.publish("control.changed", {"target": "feishu_bridge", "action": action})
                elif res.get("error") == "invalid_action":
                    status_code = HTTPStatus.BAD_REQUEST
                else:
                    status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                self._send_json(status_code, res)
                return

            if path == "/api/away-mode":
                body = self._read_json_body()
                if body is None:
                    return
                action = str(body.get("action") or "").strip().lower()
                cfg_keys = (
                    "strong_approval_notify",
                    "approval_repeat_sec",
                    "approval_max_repeats",
                    "auto_heal_remote",
                    "auto_heal_feishu",
                )
                if not action and any(k in body for k in cfg_keys):
                    action = "config"
                if action in ("config", "set_config"):
                    res = collector.update_away_mode_config(body)
                    _event_bus.publish("control.changed", {"target": "away_mode", "action": action})
                    self._send_json(HTTPStatus.OK, res)
                    return
                if action not in ("enter", "exit", "toggle", "check"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": "invalid_action",
                            "message": "action must be one of enter, exit, toggle, check, config",
                        },
                    )
                    return
                suppress_notify = bool(body.get("suppress_feishu_notify", False))
                res = collector.toggle_away_mode(action, suppress_feishu_notify=suppress_notify)
                status_code = HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
                if res.get("ok"):
                    _event_bus.publish("control.changed", {"target": "away_mode", "action": action})
                self._send_json(status_code, res)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})

    return DashboardHandler


def run_server(
    collector: AgyTokenCollector,
    host: str = "127.0.0.1",
    port: int = 8795,
    auth_manager: MobileAuthManager | None = None,
) -> None:
    class _DashboardHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

        def handle_error(self, request: Any, client_address: Any) -> None:
            _, exc, _ = sys.exc_info()
            if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
                return
            if isinstance(exc, OSError) and getattr(exc, "errno", None) in (32, 54, 104, 110):
                return
            super().handle_error(request, client_address)

    default_cli = os.path.abspath(os.path.expanduser("~/.gemini/antigravity-cli"))
    is_custom_cli = os.path.abspath(collector.cli_dir) != default_cli
    if auth_manager is None:
        auth_manager = MobileAuthManager(
            config_path=resolve_mobile_auth_config_path(collector.cli_dir)
        )
    ws_hub = MobileWebSocketHub()
    mobile_gateway = MobileGateway(
        collector=collector,
        ws_hub=ws_hub,
        enable_probe=(not is_custom_cli),
    )
    stop_watcher = threading.Event()
    event_bus = _EventBus()
    server_meta: dict[str, Any] = {
        "bind_host": host,
        "port": port,
        "event_bus": event_bus,
        "stop_event": stop_watcher,
    }
    handler_cls = create_handler(
        collector,
        auth_manager=auth_manager,
        ws_hub=ws_hub,
        mobile_gateway=mobile_gateway,
        server_meta=server_meta,
        event_bus=event_bus,
        mcp_bridge=MCPBridge(),
    )
    httpd = None
    chosen_port = port
    for candidate in range(port, port + 15):
        try:
            httpd = _DashboardHTTPServer((host, candidate), handler_cls)
            chosen_port = candidate
            break
        except OSError:
            continue
    if httpd is None:
        raise RuntimeError(f"Could not bind any port in range {port}..{port + 14}")
    server_meta["port"] = chosen_port
    server_meta["bind_host"] = host
    if hasattr(collector, "review_store") and hasattr(collector.review_store, "set_hook_endpoint"):
        collector.review_store.set_hook_endpoint(host, chosen_port)
    mobile_gateway.start()
    # Warm up transcript/external collector caches in background so /api/health responds immediately
    threading.Thread(
        target=collector.collect,
        kwargs={"window": "5h", "refresh_quota": False, "blocking_quota": False},
        daemon=True,
    ).start()

    def _watch_pending_approvals() -> None:
        last_pa_keys: list[str] = []
        while not stop_watcher.wait(2.5):
            try:
                pa_list = collector.poll_pending_approvals()
                cur_keys = sorted(str(p.get("key") or "") for p in pa_list if p.get("key"))
                if cur_keys != last_pa_keys:
                    last_pa_keys = cur_keys
                    event_bus.publish("approvals.changed", {"count": len(cur_keys)})
            except Exception:
                time.sleep(1.0)

    threading.Thread(
        target=_watch_pending_approvals,
        name="agy-approval-watcher",
        daemon=True,
    ).start()

    def _watch_remote_control() -> None:
        if stop_watcher.wait(2.0):
            return
        while not stop_watcher.is_set():
            try:
                rc_res = collector.poll_remote_control_auto_reconnect()
                if isinstance(rc_res, dict) and (
                    rc_res.get("attempted") or rc_res.get("circuit_tripped")
                ):
                    event_bus.publish(
                        "control.changed",
                        {"target": "remote_control", "issue": rc_res.get("issue") or ""},
                    )
                    ts_lbl = time.strftime("%Y-%m-%d %H:%M:%S")
                    print(
                        f"[{ts_lbl}] [rc-guard] issue={rc_res.get('issue') or '-'} "
                        f"attempted={bool(rc_res.get('attempted'))} "
                        f"recovered={bool(rc_res.get('recovered'))} "
                        f"still_starting={bool(rc_res.get('still_starting'))} "
                        f"skipped={rc_res.get('skipped_reason') or '-'}",
                        flush=True,
                    )
            except Exception as exc:
                ts_lbl = time.strftime("%Y-%m-%d %H:%M:%S")
                print(
                    f"[{ts_lbl}] [rc-guard] error: {exc}\n{traceback.format_exc()}",
                    file=sys.stderr,
                    flush=True,
                )
            try:
                collector.poll_away_mode()
            except Exception as exc:
                ts_lbl = time.strftime("%Y-%m-%d %H:%M:%S")
                print(
                    f"[{ts_lbl}] [away-mode] error: {exc}\n{traceback.format_exc()}",
                    file=sys.stderr,
                    flush=True,
                )
            wait_sec = 4.0 if collector.away_mode_manager.is_enabled() else 5.0
            if stop_watcher.wait(wait_sec):
                break

    threading.Thread(
        target=_watch_remote_control,
        name="agy-rc-auto-reconnect",
        daemon=True,
    ).start()
    url = f"http://{host}:{chosen_port}"
    print(f"🚀 Agent Resource Dashboard running at {url}")
    print("   Press Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        stop_watcher.set()
        event_bus.close_all()
        mobile_gateway.stop()
        if hasattr(collector, "review_store") and hasattr(collector.review_store, "close"):
            collector.review_store.close()
        httpd.server_close()
