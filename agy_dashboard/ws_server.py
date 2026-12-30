"""Pure Python 3.9+ stdlib RFC 6455 WebSocket connection & thread-safe broadcast hub."""

from __future__ import annotations

import base64
from collections import deque
import hashlib
import json
import socket
import struct
import threading
import time
from typing import Any, Callable


_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


def compute_ws_accept(client_key: str) -> str:
    digest = hashlib.sha1(((client_key or "").strip() + _WS_MAGIC).encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_ws_frame(opcode: int, payload: bytes) -> bytes:
    """Encode an unmasked server-to-client RFC 6455 frame."""
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    return bytes(header) + payload


def _read_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket socket closed")
        buf.extend(chunk)
    return bytes(buf)


def read_ws_frame(sock: socket.socket, *, max_payload: int = 2 * 1024 * 1024) -> tuple[bool, int, bytes]:
    """Read one RFC 6455 frame returning (fin, opcode, unmasked_payload)."""
    hdr = _read_exact(sock, 2)
    b1, b2 = hdr[0], hdr[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(sock, 8))[0]
    if length > max_payload:
        raise ValueError(f"WebSocket payload too large: {length}")
    mask_key = _read_exact(sock, 4) if masked else b""
    raw_payload = _read_exact(sock, length) if length > 0 else b""
    if masked and raw_payload:
        n = len(raw_payload)
        rep = (mask_key * ((n + 3) // 4))[:n]
        unmasked = (int.from_bytes(raw_payload, "big") ^ int.from_bytes(rep, "big")).to_bytes(n, "big")
    else:
        unmasked = raw_payload
    return fin, opcode, unmasked


class MobileWebSocketClient:
    """One authenticated mobile WebSocket client session with non-blocking bounded outbound queue."""

    def __init__(
        self,
        conn_id: int,
        sock: socket.socket,
        client_ip: str,
        *,
        max_queue_size: int = 512,
    ) -> None:
        self.conn_id = conn_id
        self.sock = sock
        self.client_ip = client_ip
        self.send_lock = threading.Lock()
        self.closed = False
        self.subscribed_session_id: str = "*"
        self.terminal_stream: bool = False
        self.fleet_stream: bool = False
        self.fleet_window: str = "5h"
        self.last_terminal_hash: str = ""
        self.connected_at: float = time.time()

        self._max_queue_size = max(4, int(max_queue_size))
        self._q_cond = threading.Condition()
        self._out_q: deque[tuple[bytes, bool] | None] = deque()
        self._writer_started = False
        self._writer_done = threading.Event()
        self._writer_thread: threading.Thread | None = None

    def _safe_shutdown_sock(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    def _writer_loop(self) -> None:
        try:
            while True:
                with self._q_cond:
                    while not self._out_q:
                        self._q_cond.wait(timeout=1.0)
                    item = self._out_q.popleft()
                if item is None:
                    break
                frame, is_close = item
                with self.send_lock:
                    try:
                        self.sock.sendall(frame)
                    except Exception:
                        with self._q_cond:
                            self.closed = True
                            self._out_q.clear()
                        self._safe_shutdown_sock()
                        break
                if is_close:
                    break
        finally:
            with self._q_cond:
                self.closed = True
                self._out_q.clear()
            self._writer_done.set()

    def _ensure_writer_locked(self) -> None:
        if self._writer_started:
            return
        if hasattr(self.sock, "gettimeout") and hasattr(self.sock, "settimeout"):
            try:
                if self.sock.gettimeout() is None:
                    self.sock.settimeout(15.0)
            except OSError:
                pass
        self._writer_started = True
        self._writer_done.clear()
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name=f"agy-ws-tx-{self.conn_id}",
            daemon=True,
        )
        self._writer_thread.start()

    def send_frame(self, opcode: int, payload: bytes) -> bool:
        frame = encode_ws_frame(opcode, payload)
        overflowed = False
        with self._q_cond:
            if self.closed:
                return False
            self._ensure_writer_locked()
            if len(self._out_q) >= self._max_queue_size:
                self.closed = True
                self._out_q.clear()
                self._out_q.append(None)
                self._q_cond.notify_all()
                overflowed = True
            else:
                self._out_q.append((frame, False))
                self._q_cond.notify_all()
                return True
        if overflowed:
            self._safe_shutdown_sock()
        return False

    def send_json(self, obj: dict[str, Any]) -> bool:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        return self.send_frame(OP_TEXT, raw)

    def abort(self) -> None:
        """Immediately stop outbound writer and detach slow/dead client without blocking."""
        with self._q_cond:
            self.closed = True
            self._out_q.clear()
            if self._writer_started:
                self._out_q.append(None)
                self._q_cond.notify_all()
            else:
                self._writer_done.set()
        self._safe_shutdown_sock()

    def close(self, code: int = 1000, reason: str = "") -> None:
        body = struct.pack("!H", code) + reason.encode("utf-8")[:120]
        frame = encode_ws_frame(OP_CLOSE, body)
        wait_writer = False
        with self._q_cond:
            if self.closed:
                return
            self.closed = True
            if self._writer_started:
                if len(self._out_q) >= self._max_queue_size:
                    self._out_q.clear()
                self._out_q.append((frame, True))
                self._out_q.append(None)
                self._q_cond.notify_all()
                wait_writer = True
            else:
                self._writer_done.set()
        if wait_writer:
            self._writer_done.wait(timeout=0.15)
        else:
            with self.send_lock:
                try:
                    self.sock.sendall(frame)
                except Exception:
                    pass


class MobileWebSocketHub:
    """Thread-safe registry of connected mobile WebSocket clients."""

    def __init__(self, *, max_queue_size: int = 512) -> None:
        self._lock = threading.Lock()
        self._next_id = 1
        self._clients: dict[int, MobileWebSocketClient] = {}
        self._max_queue_size = max(4, int(max_queue_size))

    def register(
        self,
        sock: socket.socket,
        client_ip: str,
        *,
        max_queue_size: int | None = None,
    ) -> MobileWebSocketClient:
        q_sz = self._max_queue_size if max_queue_size is None else max(4, int(max_queue_size))
        with self._lock:
            cid = self._next_id
            self._next_id += 1
            cli = MobileWebSocketClient(
                cid,
                sock,
                client_ip,
                max_queue_size=q_sz,
            )
            self._clients[cid] = cli
            return cli

    def unregister(self, conn_id: int) -> None:
        with self._lock:
            cli = self._clients.pop(conn_id, None)
        if cli is not None:
            cli.abort()

    def count(self) -> int:
        with self._lock:
            return sum(1 for c in self._clients.values() if not c.closed)

    def snapshot_clients(self) -> list[MobileWebSocketClient]:
        with self._lock:
            return [c for c in self._clients.values() if not c.closed]

    def broadcast_json(
        self,
        obj: dict[str, Any],
        *,
        predicate: Callable[[MobileWebSocketClient], bool] | None = None,
    ) -> int:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        sent = 0
        dead: list[int] = []
        with self._lock:
            all_clients = list(self._clients.values())
        for cli in all_clients:
            if cli.closed:
                dead.append(cli.conn_id)
                continue
            if predicate is not None and not predicate(cli):
                continue
            if cli.send_frame(OP_TEXT, raw):
                sent += 1
            else:
                dead.append(cli.conn_id)
        for cid in dead:
            self.unregister(cid)
        return sent


def serve_ws_client_loop(
    client: MobileWebSocketClient,
    hub: MobileWebSocketHub,
    *,
    on_message: Callable[[MobileWebSocketClient, dict[str, Any]], None],
    on_connect: Callable[[MobileWebSocketClient], None] | None = None,
    stop_event: threading.Event | None = None,
    heartbeat_sec: float = 25.0,
) -> None:
    """Blocking read loop for one upgraded WebSocket connection."""
    sock = client.sock
    sock.settimeout(heartbeat_sec)
    frag_opcode: int | None = None
    frag_buf = bytearray()

    try:
        if on_connect is not None:
            on_connect(client)

        while not client.closed and not (stop_event and stop_event.is_set()):
            try:
                fin, opcode, payload = read_ws_frame(sock)
            except socket.timeout:
                if not client.send_frame(OP_PING, b"ping"):
                    break
                continue
            except (EOFError, OSError, ValueError):
                break

            if opcode == OP_CLOSE:
                client.close(1000, "bye")
                break
            if opcode == OP_PING:
                client.send_frame(OP_PONG, payload[:125])
                continue
            if opcode == OP_PONG:
                continue

            if opcode in (OP_TEXT, OP_BINARY):
                if not fin:
                    frag_opcode = opcode
                    frag_buf = bytearray(payload)
                    continue
                msg_bytes = payload
            elif opcode == OP_CONTINUATION and frag_opcode is not None:
                frag_buf.extend(payload)
                if len(frag_buf) > 2 * 1024 * 1024:
                    break
                if not fin:
                    continue
                msg_bytes = bytes(frag_buf)
                frag_opcode = None
                frag_buf.clear()
            else:
                continue

            try:
                txt = msg_bytes.decode("utf-8", errors="replace").strip()
                if not txt:
                    continue
                obj = json.loads(txt)
                if isinstance(obj, dict):
                    on_message(client, obj)
            except Exception:
                client.send_json({"type": "error", "error": "invalid_ws_message"})
    finally:
        hub.unregister(client.conn_id)
        try:
            sock.close()
        except Exception:
            pass
