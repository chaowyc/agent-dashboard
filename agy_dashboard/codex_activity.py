"""Read current thread status and background terminal IDs from the local Codex daemon."""

from __future__ import annotations

import base64
import json
import os
import socket
import stat
import time
from pathlib import Path

from .ws_server import OP_PING, OP_PONG, OP_TEXT, compute_ws_accept, encode_ws_frame, read_ws_frame


def _send(sock, opcode, data):
    key = os.urandom(4)
    frame = bytearray(encode_ws_frame(opcode, data))
    header = len(frame) - len(data)
    frame[1] |= 128
    sock.sendall(frame[:header] + key + bytes(byte ^ key[index % 4] for index, byte in enumerate(data)))


def _handshake(sock):
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((f"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    accept = None
    with sock.makefile("rb", buffering=0) as stream:
        if stream.readline(256).split()[1:2] != [b"101"]:
            raise ValueError("upgrade rejected")
        for _ in range(32):
            line = stream.readline(1024)
            if line == b"\r\n":
                break
            if line.lower().startswith(b"sec-websocket-accept:"):
                accept = line.partition(b":")[2].strip()
        else:
            raise ValueError("bad upgrade headers")
    if accept != compute_ws_accept(key).encode():
        raise ValueError("bad handshake")


def probe_codex(home):
    snapshot = {"threads": {}, "commands": [], "threads_complete": False, "commands_complete": False}
    try:
        path = Path(home) / "app-server-control/app-server-control.sock"
        info = path.stat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return snapshot
        with socket.socket(socket.AF_UNIX) as sock:
            deadline = time.monotonic() + 2.0
            sock.settimeout(0.7)
            sock.connect(str(path))
            _handshake(sock)
            seq = 0

            def rpc(method, params):
                nonlocal seq
                seq += 1
                _send(sock, OP_TEXT, json.dumps(dict(id=seq, method=method, params=params)).encode())
                while time.monotonic() < deadline:
                    sock.settimeout(min(0.7, max(0.001, deadline - time.monotonic())))
                    fin, opcode, raw = read_ws_frame(sock)
                    if opcode == OP_PING:
                        _send(sock, OP_PONG, raw)
                        continue
                    if opcode != OP_TEXT or not fin:
                        raise ValueError("unsupported RPC frame")
                    msg = json.loads(raw)
                    if msg.get("id") == seq and "method" not in msg:
                        return msg.get("result")
                raise TimeoutError

            if not rpc("initialize", {"clientInfo": {"name": "agy_dashboard", "version": "1"},
                                      "capabilities": {"experimentalApi": True}}):
                return snapshot
            _send(sock, OP_TEXT, b'{"method":"initialized","params":{}}')
            listing = rpc("thread/loaded/list", {"limit": 64})
            complete = not listing.get("nextCursor")
            threads_ok = commands_ok = complete
            for sid in listing["data"]:
                result = rpc("thread/read", {"threadId": sid, "includeTurns": False})
                thread = (result or {}).get("thread") or {}
                if thread.get("id") == sid and thread.get("status", {}).get("type") in ("active", "idle"):
                    source = thread.get("source")
                    snapshot["threads"][sid] = {
                        "status": thread["status"]["type"], "flags": thread["status"].get("activeFlags", []),
                        "subagent": bool(thread.get("parentThreadId") or isinstance(source, dict) and "subAgent" in source),
                        "parent": thread.get("parentThreadId"), "stamp": thread.get("updatedAt"),
                    }
                else:
                    threads_ok = False
                terminals = rpc("thread/backgroundTerminals/list", {"threadId": sid, "limit": 64})
                if not terminals or not isinstance(terminals.get("data"), list) or terminals.get("nextCursor"):
                    commands_ok = False
                for term in (terminals or {}).get("data", []):
                    snapshot["commands"].append((sid, str(term["processId"])))
            snapshot.update(threads_complete=threads_ok, commands_complete=commands_ok)
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return snapshot


def read_codex_rate_limits_rpc(home, timeout: float = 0.35):
    """Best-effort bounded RPC read of `account/rateLimits/read` outside critical thread probing."""
    try:
        path = Path(home) / "app-server-control/app-server-control.sock"
        info = path.stat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
        cap = max(0.05, min(float(timeout or 0.35), 0.8))
        with socket.socket(socket.AF_UNIX) as sock:
            deadline = time.monotonic() + cap
            sock.settimeout(cap)
            sock.connect(str(path))
            _handshake(sock)
            seq = 0

            def rpc(method, params):
                nonlocal seq
                seq += 1
                _send(sock, OP_TEXT, json.dumps(dict(id=seq, method=method, params=params)).encode())
                frames = 0
                while time.monotonic() < deadline and frames < 16:
                    frames += 1
                    sock.settimeout(min(cap, max(0.001, deadline - time.monotonic())))
                    fin, opcode, raw = read_ws_frame(sock)
                    if opcode == OP_PING:
                        _send(sock, OP_PONG, raw)
                        continue
                    if opcode != OP_TEXT or not fin:
                        raise ValueError("unsupported RPC frame")
                    msg = json.loads(raw)
                    if msg.get("id") == seq and "method" not in msg:
                        return msg.get("result")
                raise TimeoutError

            if not rpc(
                "initialize",
                {
                    "clientInfo": {"name": "agy_dashboard", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            ):
                return None
            _send(sock, OP_TEXT, b'{"method":"initialized","params":{}}')
            rl = rpc("account/rateLimits/read", {})
            return rl if isinstance(rl, dict) else None
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError):
        return None
