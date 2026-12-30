"""Comprehensive unit & integration tests for Phase 1 Tailscale Mobile Gateway."""

from __future__ import annotations

import base64
import io
import json
import os
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from agy_dashboard.collector import AgyTokenCollector
from agy_dashboard.mobile_auth import (
    MobileAuthManager,
    classify_client_ip,
    encode_qr_matrix,
    is_allowed_client_ip,
    render_qr_ascii,
    render_qr_svg,
)
from agy_dashboard.mobile_gateway import (
    MOBILE_CAPABILITIES,
    MobileGateway,
    _split_complete_jsonl_bytes,
    extract_full_user_prompt,
    parse_mobile_transcript_turns,
)
from agy_dashboard.server import _EventBus, create_handler
from agy_dashboard.terminal_bridge import (
    TerminalBridge,
    classify_terminal_screen,
    clean_terminal_tail,
    detect_approval_prompt_kind,
    get_iterm_session_tail,
    get_iterm_tails_batch,
)
from agy_dashboard.ws_server import MobileWebSocketHub, compute_ws_accept, read_ws_frame


def _write_jsonl(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _encode_client_ws_frame(opcode: int, payload: bytes) -> bytes:
    """Encode a masked client-to-server RFC 6455 frame per spec."""
    mask = os.urandom(4)
    hdr = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        hdr.append(0x80 | n)
    elif n <= 0xFFFF:
        hdr.append(0x80 | 126)
        hdr.extend(struct.pack("!H", n))
    else:
        hdr.append(0x80 | 127)
        hdr.extend(struct.pack("!Q", n))
    hdr.extend(mask)
    masked_body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes(hdr) + masked_body


def _make_isolated_collector(tmpdir: str) -> AgyTokenCollector:
    cli_dir = os.path.join(tmpdir, "cli")
    os.makedirs(cli_dir, exist_ok=True)
    empty_hooks = os.path.join(tmpdir, "hooks.json")
    with open(empty_hooks, "w", encoding="utf-8") as f:
        json.dump({}, f)
    return AgyTokenCollector(
        cli_dir=cli_dir,
        desktop_dir=os.path.join(tmpdir, "desktop_empty"),
        include_desktop=False,
        quota_cache_path=os.path.join(tmpdir, "quota.json"),
        colab_dir=os.path.join(tmpdir, "colab_empty"),
        colab_cache_path=os.path.join(tmpdir, "colab_cache.json"),
        colab_ledger_path=os.path.join(tmpdir, "colab_ledger.json"),
        enable_colab_cloud=False,
        colab_run_state_dir=os.path.join(tmpdir, "colab_run_empty"),
        codex_dir=os.path.join(tmpdir, "codex_empty"),
        dsh_dir=os.path.join(tmpdir, "dsh_empty"),
        review_hooks_json_path=empty_hooks,
    )


class MobileGatewayTestCase(unittest.TestCase):
    def test_ip_allowlist_and_bearer_auth_and_rotation(self) -> None:
        self.assertEqual(classify_client_ip("127.0.0.1"), "loopback")
        self.assertEqual(classify_client_ip("::1"), "loopback")
        self.assertEqual(classify_client_ip("::ffff:127.0.0.1"), "loopback")
        self.assertEqual(classify_client_ip("100.64.12.34"), "tailscale")
        self.assertEqual(classify_client_ip("100.127.255.254"), "tailscale")
        self.assertEqual(classify_client_ip("fd7a:115c:a1e0::42"), "tailscale")
        self.assertEqual(classify_client_ip("192.168.1.44"), "lan_private")
        self.assertEqual(classify_client_ip("10.0.2.15"), "lan_private")
        self.assertEqual(classify_client_ip("8.8.8.8"), "external")
        self.assertEqual(classify_client_ip("invalid-ip"), "external")

        self.assertTrue(is_allowed_client_ip("100.100.1.2"))
        self.assertFalse(is_allowed_client_ip("8.8.8.8"))
        self.assertFalse(is_allowed_client_ip("192.168.1.44", allow_lan_private=False))

        with tempfile.TemporaryDirectory() as td:
            cfg_p = os.path.join(td, ".data", "mobile_gateway.json")
            mgr = MobileAuthManager(config_path=cfg_p)
            st_mode = stat.S_IMODE(os.stat(cfg_p).st_mode)
            self.assertEqual(st_mode, 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(cfg_p)).st_mode), 0o700)
            self.assertFalse(mgr.allow_lan_private())

            tok1 = mgr.get_token()
            self.assertGreaterEqual(len(tok1), 32)

            # Loopback is trusted without Bearer
            self.assertEqual(mgr.authorize_request(client_ip="127.0.0.1")[:2], (True, 200))
            # Private RFC1918 LAN is disabled by default until explicitly enabled
            self.assertEqual(
                mgr.authorize_request(client_ip="192.168.1.44", auth_header=f"Bearer {tok1}")[:3],
                (False, 403, "ip_not_allowed"),
            )
            mgr.set_allow_lan_private(True)
            self.assertEqual(
                mgr.authorize_request(client_ip="192.168.1.44", auth_header=f"Bearer {tok1}")[:2],
                (True, 200),
            )
            # H-01 (Round 2): Explicit AGY_MOBILE_ALLOW_LAN=0/1 overrides saved disk state when reloaded
            reloaded_true = MobileAuthManager(config_path=cfg_p)
            self.assertTrue(reloaded_true.allow_lan_private())
            with mock.patch.dict(os.environ, {"AGY_MOBILE_ALLOW_LAN": "0"}):
                self.assertFalse(reloaded_true.allow_lan_private())
                self.assertEqual(
                    reloaded_true.authorize_request(client_ip="192.168.1.44", auth_header=f"Bearer {tok1}")[:3],
                    (False, 403, "ip_not_allowed"),
                )
            mgr.set_allow_lan_private(False)
            reloaded_false = MobileAuthManager(config_path=cfg_p)
            self.assertFalse(reloaded_false.allow_lan_private())
            with mock.patch.dict(os.environ, {"AGY_MOBILE_ALLOW_LAN": "1"}):
                self.assertTrue(reloaded_false.allow_lan_private())
                self.assertEqual(
                    reloaded_false.authorize_request(client_ip="192.168.1.44", auth_header=f"Bearer {tok1}")[:2],
                    (True, 200),
                )
            # External IP rejected 403 even with valid token
            self.assertEqual(
                mgr.authorize_request(client_ip="1.1.1.1", auth_header=f"Bearer {tok1}")[:3],
                (False, 403, "ip_not_allowed"),
            )
            # Tailscale missing/wrong Bearer rejected 401
            self.assertEqual(
                mgr.authorize_request(client_ip="100.77.88.99")[:3],
                (False, 401, "missing_bearer_token"),
            )
            self.assertEqual(
                mgr.authorize_request(client_ip="100.77.88.99", auth_header="Bearer wrong")[:3],
                (False, 401, "invalid_bearer_token"),
            )
            # Tailscale valid Bearer & ?token= query accepted 200
            self.assertEqual(
                mgr.authorize_request(client_ip="100.77.88.99", auth_header=f"Bearer {tok1}")[:2],
                (True, 200),
            )
            self.assertEqual(
                mgr.authorize_request(client_ip="100.77.88.99", query_token=tok1)[:2],
                (True, 200),
            )

            # Token rotation persists & invalidates old token
            mgr.rotate_token()
            tok2 = mgr.get_token()
            self.assertNotEqual(tok1, tok2)
            self.assertEqual(
                mgr.authorize_request(client_ip="100.77.88.99", auth_header=f"Bearer {tok1}")[:3],
                (False, 401, "invalid_bearer_token"),
            )
            self.assertEqual(
                mgr.authorize_request(client_ip="100.77.88.99", auth_header=f"Bearer {tok2}")[:2],
                (True, 200),
            )

    def test_qr_encoder_matrix_ascii_and_svg(self) -> None:
        uri = "agyremote://pair?host=100.88.1.2&port=8795&token=test_token_1234567890"
        mat = encode_qr_matrix(uri)
        n = len(mat)
        self.assertGreaterEqual(n, 25)
        self.assertTrue(all(len(row) == n for row in mat))
        # Verify 7x7 finder rings at top-left (0,0), top-right (0,n-7), bottom-left (n-7,0)
        for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
            for i in range(7):
                self.assertTrue(mat[r0][c0 + i])
                self.assertTrue(mat[r0 + 6][c0 + i])
                self.assertTrue(mat[r0 + i][c0])
                self.assertTrue(mat[r0 + i][c0 + 6])
            self.assertTrue(mat[r0 + 3][c0 + 3])

        ascii_qr = render_qr_ascii(uri)
        self.assertGreater(len(ascii_qr.splitlines()), 10)
        self.assertIn("█", ascii_qr)

        svg_qr = render_qr_svg(uri)
        self.assertTrue(svg_qr.startswith("<svg "))
        self.assertIn("</svg>", svg_qr)
        self.assertIn("<rect ", svg_qr)

    def test_transcript_selective_hydration_and_screen_classification(self) -> None:
        raw_prompt = (
            "<CONTEXT_SUMMARY>old</CONTEXT_SUMMARY>\n"
            "<USER_REQUEST>\n分析 sk-SyntheticSecret99887766554433 脱敏与修复方案\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>"
        )
        extracted = extract_full_user_prompt(raw_prompt)
        self.assertIn("分析", extracted)
        self.assertIn("REDACTED", extracted)
        self.assertNotIn("sk-SyntheticSecret99887766554433", extracted)
        self.assertNotIn("CONTEXT_SUMMARY", extracted)

        with tempfile.TemporaryDirectory() as td:
            tp = os.path.join(td, "transcript.jsonl")
            tp_full = os.path.join(td, "transcript_full.jsonl")
            long_reply = "完整修复报告：" + ("详情段落A。" * 120)
            rows = [
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "created_at": "2026-12-05T03:00:00Z",
                    "content": "<USER_REQUEST>第一轮分析</USER_REQUEST>",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 1,
                    "status": "DONE",
                    "model": "MODEL_GEMINI_PRO",
                    "created_at": "2026-12-05T03:00:05Z",
                    "content": "第一轮简短结论。",
                },
                {
                    "type": "USER_INPUT",
                    "step_index": 2,
                    "created_at": "2026-12-05T03:05:00Z",
                    "content": "<USER_REQUEST>第二轮深度改造</USER_REQUEST>",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 3,
                    "status": "DONE",
                    "created_at": "2026-12-05T03:05:04Z",
                    "thinking": "Thinking... [... truncated]",
                    "truncated_fields": ["thinking"],
                    "tool_calls": [
                        {"name": "edit_file", "args": {"Path": '"/tmp/repo/app.py"'}},
                    ],
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 4,
                    "status": "DONE",
                    "created_at": "2026-12-05T03:05:10Z",
                    "content": "截断版本 [... truncated]",
                    "truncated_fields": ["content"],
                },
            ]
            full_rows = list(rows)
            full_rows[3] = {
                **rows[3],
                "thinking": "Full internal reasoning chain unlocked.",
            }
            full_rows[4] = {
                **rows[4],
                "content": long_reply,
            }
            _write_jsonl(tp, rows)
            _write_jsonl(tp_full, full_rows)

            res = parse_mobile_transcript_turns(
                tp,
                tp_full,
                workspace_cwd="/tmp/repo",
                from_turn=2,
                limit=10,
                include_thinking=True,
                include_steps=True,
            )
            self.assertEqual(res["total_turns"], 2)
            self.assertEqual(len(res["turns"]), 1)
            t2 = res["turns"][0]
            self.assertEqual(t2["turn_index"], 2)
            self.assertEqual(t2["assistant_reply"], long_reply)
            self.assertEqual(t2["thinking"], "Full internal reasoning chain unlocked.")
            self.assertEqual(t2["actions"]["files_edited"], ["app.py"])

        # Screen approval detection
        sel_tail = clean_terminal_tail(
            "\x1b[33mAllow command `pytest`?\x1b[0m\n❯ 1. Allow once\n  2. Always allow in this session\n  3. Deny (Esc to cancel)\n"
        )
        st, _, hint = classify_terminal_screen(sel_tail)
        self.assertEqual(st, "waiting_approval")
        self.assertTrue(hint)
        self.assertEqual(detect_approval_prompt_kind(sel_tail), ("selector", True))

    def test_http_auth_pairing_turns_git_diff_and_two_step_control(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_dir = os.path.join(td, "demo_repo")
            os.makedirs(repo_dir, exist_ok=True)
            subprocess.run(["git", "-C", repo_dir, "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.email", "test@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.name", "Tester"], check=True, capture_output=True)
            target_file = os.path.join(repo_dir, "main.py")
            with open(target_file, "w", encoding="utf-8") as f:
                f.write("def hello():\n    return 'v1'\n")
            subprocess.run(["git", "-C", repo_dir, "add", "main.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "commit", "-m", "init"], check=True, capture_output=True)
            with open(target_file, "w", encoding="utf-8") as f:
                f.write("def hello():\n    token = 'sk-secretabcdef1234567890'\n    return 'v2'\n")

            collector = _make_isolated_collector(td)
            cid = "11111111-2222-3333-4444-555555555555"
            logs_dir = os.path.join(collector.cli_dir, "brain", cid, ".system_generated", "logs")
            tp = os.path.join(logs_dir, "transcript.jsonl")
            tp_full = os.path.join(logs_dir, "transcript_full.jsonl")
            ev_rows = [
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "created_at": "2026-12-05T03:00:00Z",
                    "content": "<USER_REQUEST>更新 main.py 返回值</USER_REQUEST>",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 1,
                    "status": "DONE",
                    "model": "MODEL_GEMINI_PRO",
                    "created_at": "2026-12-05T03:00:05Z",
                    "content": "已 truncated [... truncated]",
                    "truncated_fields": ["content"],
                },
            ]
            full_rows = [
                ev_rows[0],
                {**ev_rows[1], "content": "已完整更新 main.py 并验证通过！"},
            ]
            _write_jsonl(tp, ev_rows)
            _write_jsonl(tp_full, full_rows)

            cmd_log: list[tuple[list[str], float]] = []
            sleep_log: list[float] = []

            def fake_run(argv: list[str], timeout: float) -> tuple[int, str, str]:
                cmd_log.append((argv, timeout))
                if argv and argv[0] == "git":
                    p = subprocess.run(argv, capture_output=True, text=True, check=False)
                    return p.returncode, p.stdout, p.stderr
                return 0, "OK", ""

            bridge = TerminalBridge(
                enable_probe=True,
                registry_path="",
                run_cmd_fn=fake_run,
                procs_fn=lambda: [
                    {
                        "pid": 8888,
                        "ppid": 1,
                        "tty": "/dev/ttys009",
                        "etime": "05:00",
                        "stat": "S+",
                        "command": "agy",
                        "cwd": repo_dir,
                        "conversation_id": cid,
                    }
                ],
                tmux_panes_fn=lambda: [],
                iterm_sessions_fn=lambda: (
                    [{"unique_id": "ITERM-UID-9", "tty": "/dev/ttys009", "name": "agy"}],
                    "ITERM-UID-9",
                ),
                iterm_tails_fn=lambda uids, ml: {"ITERM-UID-9": "Allow tool call?\n❯ 1. Allow once\n  2. Always allow\n  3. Deny (Esc to cancel)"},
                iterm_tail_fn=lambda uid, ml: (True, "Allow tool call?\n❯ 1. Allow once\n  2. Always allow\n  3. Deny (Esc to cancel)"),
                sleep_fn=lambda d: sleep_log.append(d),
            )
            ws_hub = MobileWebSocketHub()
            auth_mgr = MobileAuthManager(config_path=os.path.join(td, "mobile_gateway.json"))
            gateway = MobileGateway(collector=collector, ws_hub=ws_hub, terminal_bridge=bridge, enable_probe=True)
            handler_cls = create_handler(
                collector,
                auth_manager=auth_mgr,
                ws_hub=ws_hub,
                mobile_gateway=gateway,
                server_meta={"bind_host": "0.0.0.0", "port": 8795},
            )

            def call_handler(
                method: str,
                path: str,
                *,
                client_ip: str = "127.0.0.1",
                headers: dict[str, str] | None = None,
                body_obj: dict | None = None,
            ) -> tuple[int, bytes, str]:
                hdrs = dict(headers or {})
                body_bytes = json.dumps(body_obj, ensure_ascii=False).encode("utf-8") if body_obj is not None else b""
                raw_lines = [f"{method} {path} HTTP/1.1", "Host: localhost"]
                for k, v in hdrs.items():
                    raw_lines.append(f"{k}: {v}")
                if body_obj is not None:
                    raw_lines.append("Content-Type: application/json")
                    raw_lines.append(f"Content-Length: {len(body_bytes)}")
                raw_req = ("\r\n".join(raw_lines) + "\r\n\r\n").encode("utf-8") + body_bytes
                out_buf = io.BytesIO()

                class DummySock:
                    def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                        return io.BytesIO(raw_req) if "r" in mode else out_buf

                    def sendall(self, data: bytes) -> None:
                        out_buf.write(data)

                handler_cls(DummySock(), (client_ip, 44444), None)  # type: ignore[arg-type]
                head_b, resp_body = out_buf.getvalue().split(b"\r\n\r\n", 1)
                head_str = head_b.decode("ascii", errors="replace")
                code = int(head_str.splitlines()[0].split()[1])
                return code, resp_body, head_str

            # 1. Auth enforcement across external / tailscale / loopback
            tok = auth_mgr.get_token()
            c_ext, _, _ = call_handler("GET", "/api/mobile/sessions", client_ip="8.8.8.8", headers={"Authorization": f"Bearer {tok}"})
            self.assertEqual(c_ext, 403)
            c_noauth, _, _ = call_handler("GET", "/api/mobile/sessions", client_ip="100.64.10.20")
            self.assertEqual(c_noauth, 401)
            c_ok_ts, b_sess, _ = call_handler(
                "GET",
                "/api/mobile/sessions",
                client_ip="100.64.10.20",
                headers={"Authorization": f"Bearer {tok}"},
            )
            self.assertEqual(c_ok_ts, 200)
            sess_payload = json.loads(b_sess.decode("utf-8"))
            self.assertEqual(len(sess_payload["sessions"]), 1)
            self.assertEqual(sess_payload["sessions"][0]["status"], "waiting_approval")
            self.assertTrue(sess_payload["sessions"][0]["can_approve"])
            self.assertTrue(sess_payload["sessions"][0]["git"]["is_git"])
            self.assertEqual(sess_payload["sessions"][0]["git"]["dirty_files"], 1)

            # 2. Pairing endpoints (JSON & SVG) + rotate
            with mock.patch("agy_dashboard.mobile_auth.probe_tailscale_network", return_value={"running": True, "recommended_host": "100.88.1.9"}):
                c_p, b_p, _ = call_handler("GET", "/api/mobile/pairing?ascii=1")
                self.assertEqual(c_p, 200)
                p_obj = json.loads(b_p.decode("utf-8"))
                self.assertIn("agyremote://pair?", p_obj["pair_uri"])
                self.assertTrue(p_obj["qr_ascii"])

                c_svg, b_svg, _ = call_handler("GET", "/api/mobile/pairing?format=svg")
                self.assertEqual(c_svg, 200)
                self.assertIn("<svg ", b_svg.decode("utf-8"))

                c_rot, b_rot, _ = call_handler("POST", "/api/mobile/pairing/rotate", body_obj={})
                self.assertEqual(c_rot, 200)
                new_tok = json.loads(b_rot.decode("utf-8"))["token"]
                self.assertNotEqual(tok, new_tok)

            # 3. Turns endpoint hydrates full content from transcript_full.jsonl
            c_turns, b_turns, _ = call_handler("GET", f"/api/mobile/sessions/{cid}/turns")
            self.assertEqual(c_turns, 200)
            t_obj = json.loads(b_turns.decode("utf-8"))
            self.assertEqual(t_obj["turns"][0]["assistant_reply"], "已完整更新 main.py 并验证通过！")

            # 4. Git diff redacts secrets inside repo changes
            c_diff, b_diff, _ = call_handler("GET", f"/api/mobile/sessions/{cid}/git-diff")
            self.assertEqual(c_diff, 200)
            diff_obj = json.loads(b_diff.decode("utf-8"))
            self.assertTrue(diff_obj["ok"])
            self.assertIn("return 'v2'", diff_obj["diff"])
            self.assertNotIn("sk-secretabcdef1234567890", diff_obj["diff"])
            self.assertIn("REDACTED", diff_obj["diff"])

            # 5. Send message verifies Two-Step Raw Mode (write text no newline -> 0.12s -> ASCII 13)
            cmd_log.clear()
            sleep_log.clear()
            c_send, b_send, _ = call_handler(
                "POST",
                f"/api/mobile/sessions/{cid}/send",
                client_ip="100.64.10.20",
                headers={"Authorization": f"Bearer {new_tok}"},
                body_obj={"text": "run unit tests", "plan_first": True},
            )
            self.assertEqual(c_send, 200)
            send_obj = json.loads(b_send.decode("utf-8"))
            self.assertTrue(send_obj["sent_text"].startswith("[Plan First]"))
            self.assertIn(0.12, sleep_log)
            osascript_calls = [argv for argv, _ in cmd_log if argv and argv[0] == "/usr/bin/osascript"]
            self.assertEqual(len(osascript_calls), 2)
            self.assertIn("newline no", osascript_calls[0][2])
            self.assertIn("ASCII character 13", osascript_calls[1][2])

            # 6. Approve allow_always sends option "2" + 0.12s + Enter, Interrupt sends Esc (ASCII 27)
            cmd_log.clear()
            sleep_log.clear()
            c_app, b_app, _ = call_handler(
                "POST",
                f"/api/mobile/sessions/{cid}/approve",
                body_obj={"decision": "allow_always"},
            )
            self.assertEqual(c_app, 200)
            self.assertIn("2 + Enter", json.loads(b_app.decode("utf-8"))["transport"])

            cmd_log.clear()
            c_int, b_int, _ = call_handler(
                "POST",
                f"/api/mobile/sessions/{cid}/interrupt",
                body_obj={"signal": "esc"},
            )
            self.assertEqual(c_int, 200)
            self.assertIn("ASCII character 27", [a for a, _ in cmd_log if a[0] == "/usr/bin/osascript"][-1][2])

    def test_live_websocket_kqueue_delta_and_terminal_stream(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            collector = _make_isolated_collector(td)
            cid = "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb"
            logs_dir = os.path.join(collector.cli_dir, "brain", cid, ".system_generated", "logs")
            tp = os.path.join(logs_dir, "transcript.jsonl")
            tp_full = os.path.join(logs_dir, "transcript_full.jsonl")
            init_rows = [
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "created_at": "2026-12-05T04:00:00Z",
                    "content": "<USER_REQUEST>开始执行实时任务</USER_REQUEST>",
                }
            ]
            _write_jsonl(tp, init_rows)
            _write_jsonl(tp_full, init_rows)

            tail_state = {"txt": "⠋ Working step 1..."}
            bridge = TerminalBridge(
                enable_probe=True,
                registry_path="",
                run_cmd_fn=lambda argv, t: (0, "OK", ""),
                procs_fn=lambda: [
                    {
                        "pid": 9999,
                        "ppid": 1,
                        "tty": "/dev/ttys012",
                        "etime": "01:00",
                        "stat": "S+",
                        "command": "agy",
                        "cwd": td,
                        "conversation_id": cid,
                    }
                ],
                tmux_panes_fn=lambda: [],
                iterm_sessions_fn=lambda: (
                    [{"unique_id": "ITERM-LIVE-1", "tty": "/dev/ttys012", "name": "agy"}],
                    "ITERM-LIVE-1",
                ),
                iterm_tails_fn=lambda uids, ml: {"ITERM-LIVE-1": tail_state["txt"]},
                iterm_tail_fn=lambda uid, ml: (True, tail_state["txt"]),
                sleep_fn=lambda d: None,
            )
            ws_hub = MobileWebSocketHub()
            auth_mgr = MobileAuthManager(config_path=os.path.join(td, "mobile_gateway.json"))
            gateway = MobileGateway(
                collector=collector,
                ws_hub=ws_hub,
                terminal_bridge=bridge,
                enable_probe=True,
                kqueue_fallback_sec=0.1,
            )
            handler_cls = create_handler(
                collector,
                auth_manager=auth_mgr,
                ws_hub=ws_hub,
                mobile_gateway=gateway,
                server_meta={"bind_host": "127.0.0.1", "port": 0},
            )
            ThreadingHTTPServer.allow_reuse_address = True
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = httpd.server_address[1]
            gateway.start()
            srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            srv_thread.start()

            sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
            try:
                ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
                tok = auth_mgr.get_token()
                req = (
                    f"GET /ws/mobile?token={tok} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n"
                    "\r\n"
                ).encode("ascii")
                sock.sendall(req)

                # Read HTTP 101 headers carefully up to \r\n\r\n
                hdr_buf = bytearray()
                while b"\r\n\r\n" not in hdr_buf:
                    chunk = sock.recv(1)
                    if not chunk:
                        raise RuntimeError("Socket closed before HTTP 101")
                    hdr_buf.extend(chunk)
                hdr_text = hdr_buf.decode("ascii", errors="replace")
                self.assertIn("101 Switching Protocols", hdr_text)
                self.assertIn(f"Sec-WebSocket-Accept: {compute_ws_accept(ws_key)}", hdr_text)

                def recv_until_type(wanted_types: set[str], deadline_sec: float = 4.0) -> list[dict]:
                    found: list[dict] = []
                    end_at = time.monotonic() + deadline_sec
                    sock.settimeout(0.8)
                    while time.monotonic() < end_at:
                        try:
                            _, op, payload = read_ws_frame(sock)
                        except socket.timeout:
                            continue
                        if op == 0x1:
                            msg = json.loads(payload.decode("utf-8"))
                            found.append(msg)
                            if msg.get("type") in wanted_types:
                                return found
                    return found

                # 1. hello + sessions.snapshot
                boot_msgs = recv_until_type({"sessions.snapshot"})
                types_seen = [m.get("type") for m in boot_msgs]
                self.assertIn("hello", types_seen)
                self.assertIn("sessions.snapshot", types_seen)

                # 2. Ping & Subscribe with terminal_stream=True
                sock.sendall(_encode_client_ws_frame(0x1, json.dumps({"type": "ping", "ts": 123}).encode("utf-8")))
                pong_msgs = recv_until_type({"pong"})
                self.assertTrue(any(m.get("type") == "pong" and m.get("ts") == 123 for m in pong_msgs))

                sock.sendall(
                    _encode_client_ws_frame(
                        0x1,
                        json.dumps(
                            {
                                "type": "subscribe",
                                "request_id": "sub1",
                                "session_id": cid,
                                "terminal_stream": True,
                            }
                        ).encode("utf-8"),
                    )
                )
                sub_msgs = recv_until_type({"turn.snapshot"})
                self.assertTrue(any(m.get("type") == "subscribed" and m.get("session_id") == cid for m in sub_msgs))

                # 3. Append truncated delta line to transcript.jsonl + full text to transcript_full.jsonl
                new_compact = {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 2,
                    "status": "DONE",
                    "created_at": "2026-12-05T04:00:08Z",
                    "content": "简短 [... truncated]",
                    "truncated_fields": ["content"],
                }
                new_full = {
                    **new_compact,
                    "content": "实时 kqueue 增量推送：完整测试全部通过！",
                }
                with open(tp_full, "a", encoding="utf-8") as f:
                    f.write(json.dumps(new_full, ensure_ascii=False) + "\n")
                with open(tp, "a", encoding="utf-8") as f:
                    f.write(json.dumps(new_compact, ensure_ascii=False) + "\n")

                # Wait for real-time kqueue delta + hydrated turn.snapshot
                delta_msgs = recv_until_type({"transcript.delta"}, deadline_sec=3.0)
                delta = next((m for m in delta_msgs if m.get("type") == "transcript.delta"), None)
                self.assertIsNotNone(delta)
                assert delta is not None
                self.assertEqual(delta["events"][0]["text"], "实时 kqueue 增量推送：完整测试全部通过！")

                # Verify updated turn.snapshot also arrives cleanly
                snap_msgs = (
                    delta_msgs
                    if any(m.get("type") == "turn.snapshot" for m in delta_msgs)
                    else recv_until_type({"turn.snapshot"}, deadline_sec=2.0)
                )
                tsnap = next((m for m in snap_msgs if m.get("type") == "turn.snapshot"), None)
                self.assertIsNotNone(tsnap)
                assert tsnap is not None
                self.assertEqual(tsnap["turn"]["assistant_reply"], "实时 kqueue 增量推送：完整测试全部通过！")

                # 4. Change terminal tail and expect terminal.tail push
                tail_state["txt"] = "Allow command `pytest`?\n[Y/n]"
                term_msgs = recv_until_type({"terminal.tail"}, deadline_sec=3.0)
                ttail = next((m for m in term_msgs if m.get("type") == "terminal.tail"), None)
                self.assertIsNotNone(ttail)
                assert ttail is not None
                self.assertEqual(ttail["screen_status"], "waiting_approval")
                self.assertEqual(ttail["approval_kind"], "yn")

                # 5. Send action via WebSocket
                sock.sendall(
                    _encode_client_ws_frame(
                        0x1,
                        json.dumps({"type": "send", "request_id": "s1", "text": "continue"}).encode("utf-8"),
                    )
                )
                act_msgs = recv_until_type({"action.result"}, deadline_sec=2.5)
                act = next((m for m in act_msgs if m.get("type") == "action.result"), None)
                self.assertIsNotNone(act)
                assert act is not None
                self.assertTrue(act["ok"])
                self.assertEqual(act["action"], "send")
            finally:
                try:
                    sock.close()
                except Exception:
                    pass
                gateway.stop()
                httpd.shutdown()
                httpd.server_close()

    def test_live_websocket_stat_polling_without_kqueue_linux_fallback(self) -> None:
        """Simulate Linux (no select.kqueue / select.KQ_*) and verify WS delta thread never crashes."""
        import select as _select_mod

        class _LinuxSelectStub:
            def __getattr__(self, name: str):
                if name == "kqueue" or name.startswith("KQ_"):
                    raise AttributeError(f"module 'select' has no attribute {name!r}")
                return getattr(_select_mod, name)

        with tempfile.TemporaryDirectory() as td, mock.patch(
            "agy_dashboard.mobile_gateway.select", _LinuxSelectStub()
        ):
            collector = _make_isolated_collector(td)
            cid = "bbbbbbbb-1111-2222-3333-cccccccccccc"
            logs_dir = os.path.join(collector.cli_dir, "brain", cid, ".system_generated", "logs")
            tp = os.path.join(logs_dir, "transcript.jsonl")
            tp_full = os.path.join(logs_dir, "transcript_full.jsonl")
            init_rows = [
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "created_at": "2026-12-05T04:00:00Z",
                    "content": "<USER_REQUEST>测试 Linux 轮询回退</USER_REQUEST>",
                }
            ]
            _write_jsonl(tp, init_rows)
            _write_jsonl(tp_full, init_rows)

            bridge = TerminalBridge(
                enable_probe=True,
                registry_path="",
                run_cmd_fn=lambda argv, t: (0, "OK", ""),
                procs_fn=lambda: [
                    {
                        "pid": 1001,
                        "ppid": 1,
                        "tty": "/dev/pts/1",
                        "etime": "01:00",
                        "stat": "S+",
                        "command": "agy",
                        "cwd": td,
                        "conversation_id": cid,
                    }
                ],
                tmux_panes_fn=lambda: [],
                iterm_sessions_fn=lambda: (
                    [{"unique_id": "UID-LNX", "tty": "/dev/pts/1", "name": "agy"}],
                    "UID-LNX",
                ),
                iterm_tails_fn=lambda uids, ml: {"UID-LNX": "Idle prompt >"},
                iterm_tail_fn=lambda uid, ml: (True, "Idle prompt >"),
                sleep_fn=lambda d: None,
            )
            auth_mgr = MobileAuthManager(config_path=os.path.join(td, "gw.json"))
            ws_hub = MobileWebSocketHub()
            gateway = MobileGateway(
                collector=collector,
                ws_hub=ws_hub,
                terminal_bridge=bridge,
                enable_probe=True,
                kqueue_fallback_sec=0.08,
            )
            handler_cls = create_handler(
                collector,
                auth_manager=auth_mgr,
                ws_hub=ws_hub,
                mobile_gateway=gateway,
                server_meta={"bind_host": "127.0.0.1", "port": 0},
            )
            ThreadingHTTPServer.allow_reuse_address = True
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = httpd.server_address[1]
            gateway.start()
            srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            srv_thread.start()

            sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
            try:
                ws_key = base64.b64encode(b"fedcba9876543210").decode("ascii")
                tok = auth_mgr.get_token()
                req = (
                    f"GET /ws/mobile HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Authorization: Bearer {tok}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n"
                    "\r\n"
                ).encode("ascii")
                sock.sendall(req)

                hdr_buf = bytearray()
                while b"\r\n\r\n" not in hdr_buf:
                    chunk = sock.recv(1)
                    if not chunk:
                        raise RuntimeError("Socket closed before HTTP 101")
                    hdr_buf.extend(chunk)
                self.assertIn("101 Switching Protocols", hdr_buf.decode("ascii", errors="replace"))

                def recv_until_type(wanted_types: set[str], deadline_sec: float = 3.5) -> list[dict]:
                    found: list[dict] = []
                    end_at = time.monotonic() + deadline_sec
                    sock.settimeout(0.6)
                    while time.monotonic() < end_at:
                        try:
                            _, op, payload = read_ws_frame(sock)
                        except socket.timeout:
                            continue
                        if op == 0x1:
                            msg = json.loads(payload.decode("utf-8"))
                            found.append(msg)
                            if msg.get("type") in wanted_types:
                                return found
                    return found

                recv_until_type({"sessions.snapshot"})
                sock.sendall(
                    _encode_client_ws_frame(
                        0x1,
                        json.dumps({"type": "subscribe", "request_id": "lnx1", "session_id": cid}).encode("utf-8"),
                    )
                )
                recv_until_type({"turn.snapshot"})

                # Give background _stream_loop time to run _refresh_watched_set(kq=None)
                time.sleep(0.15)
                self.assertIsNotNone(gateway._thread)
                assert gateway._thread is not None
                self.assertTrue(gateway._thread.is_alive(), "Linux stat-polling WS stream thread died!")

                new_ev = {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 2,
                    "status": "DONE",
                    "created_at": "2026-12-05T04:00:09Z",
                    "content": "Linux 无 kqueue 纯轮询增量推送成功！",
                }
                with open(tp_full, "a", encoding="utf-8") as f:
                    f.write(json.dumps(new_ev, ensure_ascii=False) + "\n")
                with open(tp, "a", encoding="utf-8") as f:
                    f.write(json.dumps(new_ev, ensure_ascii=False) + "\n")

                delta_msgs = recv_until_type({"transcript.delta"}, deadline_sec=3.0)
                delta = next((m for m in delta_msgs if m.get("type") == "transcript.delta"), None)
                self.assertIsNotNone(delta)
                assert delta is not None
                self.assertEqual(delta["events"][0]["text"], "Linux 无 kqueue 纯轮询增量推送成功！")
                self.assertTrue(gateway._thread.is_alive())
            finally:
                try:
                    sock.close()
                except Exception:
                    pass
                gateway.stop()
                httpd.shutdown()
                httpd.server_close()

    def test_ws_slow_consumer_does_not_block_fast_client(self) -> None:
        hub = MobileWebSocketHub()
        slow_release = threading.Event()
        slow_entered = threading.Event()

        class BlockingSock:
            def sendall(self, data: bytes) -> None:
                slow_entered.set()
                slow_release.wait(timeout=2.0)

            def shutdown(self, how: int) -> None:
                pass

            def close(self) -> None:
                pass

        fast_srv, fast_peer = socket.socketpair()
        fast_peer.settimeout(2.0)
        try:
            slow_cli = hub.register(BlockingSock(), "100.64.0.2", max_queue_size=4)  # type: ignore[arg-type]
            fast_cli = hub.register(fast_srv, "100.64.0.3")

            t0 = time.monotonic()
            sent = hub.broadcast_json({"type": "transcript.delta", "seq": 1})
            dt = time.monotonic() - t0
            self.assertLess(dt, 0.3)
            self.assertEqual(sent, 2)
            self.assertTrue(slow_entered.wait(timeout=1.0))

            _, op, payload = read_ws_frame(fast_peer)
            self.assertEqual(op, 0x1)
            self.assertEqual(json.loads(payload.decode("utf-8"))["seq"], 1)

            # Saturate slow consumer's bounded queue -> slow consumer auto-detached, fast client keeps receiving
            for seq in range(2, 10):
                hub.broadcast_json({"type": "transcript.delta", "seq": seq})

            seen_seqs = []
            for _ in range(8):
                _, _, pl = read_ws_frame(fast_peer)
                seen_seqs.append(json.loads(pl.decode("utf-8"))["seq"])
            self.assertEqual(seen_seqs, list(range(2, 10)))
            self.assertTrue(slow_cli.closed)
            self.assertFalse(fast_cli.closed)
        finally:
            slow_release.set()
            hub.unregister(slow_cli.conn_id)
            hub.unregister(fast_cli.conn_id)
            for s in (fast_srv, fast_peer):
                try:
                    s.close()
                except Exception:
                    pass

    def test_split_complete_jsonl_and_kqueue_partial_line_no_idx_drift(self) -> None:
        self.assertEqual(_split_complete_jsonl_bytes(b""), (0, []))
        self.assertEqual(_split_complete_jsonl_bytes(b'{"a":1'), (0, []))
        self.assertEqual(_split_complete_jsonl_bytes(b'{"a":1}\n{"b":2'), (8, [b'{"a":1}']))
        self.assertEqual(_split_complete_jsonl_bytes(b"\n"), (1, [b""]))

        with tempfile.TemporaryDirectory() as td:
            collector = _make_isolated_collector(td)
            cid = "cccccccc-1111-2222-3333-444444444444"
            logs_dir = os.path.join(collector.cli_dir, "brain", cid, ".system_generated", "logs")
            tp = os.path.join(logs_dir, "transcript.jsonl")
            tp_full = os.path.join(logs_dir, "transcript_full.jsonl")
            row0 = {"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-05T05:00:00Z", "content": "<USER_REQUEST>hi</USER_REQUEST>"}
            _write_jsonl(tp, [row0])
            _write_jsonl(tp_full, [row0])

            rec_srv, rec_peer = socket.socketpair()
            rec_peer.settimeout(2.0)
            ws_hub = MobileWebSocketHub()
            cli = ws_hub.register(rec_srv, "100.64.0.5")
            cli.subscribed_session_id = cid
            gw = MobileGateway(collector=collector, ws_hub=ws_hub, enable_probe=False)
            try:
                gw._ensure_watch_baseline(cid, cwd=td)
                w = gw._watched[cid]
                self.assertEqual(w.line_count, 1)

                # Simulate partial flush without trailing '\n'
                line1_compact = {"type": "PLANNER_RESPONSE", "step_index": 1, "status": "DONE", "created_at": "2026-12-05T05:00:02Z", "content": "x [... truncated]", "truncated_fields": ["content"]}
                line1_full = {**line1_compact, "content": "LINE1_FULL_UNTRUNCATED"}
                with open(tp_full, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line1_full) + "\n")
                with open(tp, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line1_compact))  # no '\n' yet!
                gw._emit_delta_for_watched(w)
                self.assertEqual(w.line_count, 1)  # waited cleanly without advancing line_count!

                # Now newline arrives -> line 1 emits with exact line_index == 1 and hydrates line 1 from full
                with open(tp, "a", encoding="utf-8") as f:
                    f.write("\n")
                gw._emit_delta_for_watched(w)
                self.assertEqual(w.line_count, 2)
                _, _, pl1 = read_ws_frame(rec_peer)
                d1 = json.loads(pl1.decode("utf-8"))
                self.assertEqual(d1["type"], "transcript.delta")
                self.assertEqual(d1["events"][0]["line_index"], 1)
                self.assertEqual(d1["events"][0]["text"], "LINE1_FULL_UNTRUNCATED")

                # Drain paired turn.snapshot
                _, _, pl_s1 = read_ws_frame(rec_peer)
                self.assertEqual(json.loads(pl_s1.decode("utf-8"))["type"], "turn.snapshot")

                # Next appended line must align cleanly at line_index == 2
                line2 = {"type": "PLANNER_RESPONSE", "step_index": 2, "status": "DONE", "created_at": "2026-12-05T05:00:05Z", "content": "LINE2_OK"}
                with open(tp, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line2) + "\n")
                gw._emit_delta_for_watched(w)
                self.assertEqual(w.line_count, 3)
                _, _, pl2 = read_ws_frame(rec_peer)
                d2 = json.loads(pl2.decode("utf-8"))
                self.assertEqual(d2["events"][0]["line_index"], 2)
                self.assertEqual(d2["events"][0]["text"], "LINE2_OK")
            finally:
                ws_hub.unregister(cli.conn_id)
                for s in (rec_srv, rec_peer):
                    try:
                        s.close()
                    except Exception:
                        pass

    def test_terminal_bridge_bounds_cache_and_max_chars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg_p = os.path.join(td, "registry.json")
            with open(reg_p, "w", encoding="utf-8") as f:
                json.dump({"key_to_id": {"iterm:U1": 1}, "cid_to_key": {"c1": "iterm:U1"}}, f)

            seen_argvs: list[list[str]] = []

            def fake_cmd(argv: list[str], timeout: float) -> tuple[int, str, str]:
                seen_argvs.append(argv)
                if argv and argv[0] == "/usr/bin/pgrep":
                    return 0, "1234", ""
                if argv and argv[0] == "/usr/bin/osascript":
                    return 0, "FOUND\x1eok line", ""
                return 0, "", ""

            bridge = TerminalBridge(enable_probe=True, registry_path=reg_p, run_cmd_fn=fake_cmd)
            for i in range(200):
                bridge._get_send_lock(f"iterm:U-{i}")
            self.assertLessEqual(len(bridge._send_locks), 128)

            for i in range(100):
                bridge._store_git_cache(f"/tmp/repo_{i}", float(i), {"is_git": False})
            self.assertLessEqual(len(bridge._git_cache), 64)

            # Registry stat cache hits on repeated reads, refreshes when changed
            k1, _ = bridge._read_feishu_registry()
            self.assertEqual(k1.get("iterm:U1"), 1)
            with mock.patch("builtins.open", side_effect=AssertionError("should hit stat cache")):
                k2, _ = bridge._read_feishu_registry()
                self.assertEqual(k2.get("iterm:U1"), 1)
            with open(reg_p, "w", encoding="utf-8") as f:
                json.dump({"key_to_id": {"iterm:U1": 7, "iterm:U2": 2}, "cid_to_key": {}}, f)
            k3, _ = bridge._read_feishu_registry()
            self.assertEqual(k3.get("iterm:U1"), 7)

            # AppleScript maxLen scales dynamically with max_lines via argv
            seen_argvs.clear()
            ok, _ = get_iterm_session_tail("U1", max_lines=250, run_cmd_fn=fake_cmd)
            self.assertTrue(ok)
            tail_call = [a for a in seen_argvs if a and a[0] == "/usr/bin/osascript" and len(a) >= 5][-1]
            self.assertEqual(tail_call[3], "U1")
            self.assertEqual(tail_call[4], str(250 * 180))

            seen_argvs.clear()
            get_iterm_tails_batch(["U1", "U2"], max_lines=250, run_cmd_fn=fake_cmd)
            batch_call = [a for a in seen_argvs if a and a[0] == "/usr/bin/osascript" and len(a) >= 6][-1]
            self.assertEqual(batch_call[3], str(250 * 180))
            self.assertEqual(batch_call[4:], ["U1", "U2"])

    def test_session_detail_avoids_double_capture_and_resolve_skips_unrelated_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo1 = os.path.join(td, "repo1")
            repo2 = os.path.join(td, "repo2")
            os.makedirs(repo1, exist_ok=True)
            os.makedirs(repo2, exist_ok=True)
            collector = _make_isolated_collector(td)
            cid1 = "dddddddd-1111-2222-3333-111111111111"
            cid2 = "eeeeeeee-1111-2222-3333-222222222222"
            for cid in (cid1, cid2):
                logs = os.path.join(collector.cli_dir, "brain", cid, ".system_generated", "logs")
                _write_jsonl(logs + "/transcript.jsonl", [{"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-05T05:00:00Z", "content": "hi"}])

            git_cwds: list[str] = []
            counts = {"batch": 0, "single": 0}

            def fake_cmd(argv: list[str], timeout: float) -> tuple[int, str, str]:
                if len(argv) >= 3 and argv[0] == "git" and argv[1] == "-C":
                    git_cwds.append(argv[2])
                    return 1, "", ""
                return 0, "OK", ""

            def fake_batch(uids: list[str], ml: int) -> dict[str, str]:
                counts["batch"] += 1
                return {u: "idle" for u in uids}

            def fake_single(uid: str, ml: int) -> tuple[bool, str]:
                counts["single"] += 1
                return True, "Allow command `ls`?\n❯ 1. Allow once\n  2. Deny (Esc to cancel)"

            bridge = TerminalBridge(
                enable_probe=True,
                registry_path="",
                run_cmd_fn=fake_cmd,
                procs_fn=lambda: [
                    {"pid": 101, "ppid": 1, "tty": "/dev/ttys001", "etime": "01:00", "stat": "S+", "command": "agy", "cwd": repo1, "conversation_id": cid1},
                    {"pid": 102, "ppid": 1, "tty": "/dev/ttys002", "etime": "01:00", "stat": "S+", "command": "agy", "cwd": repo2, "conversation_id": cid2},
                ],
                tmux_panes_fn=lambda: [],
                iterm_sessions_fn=lambda: (
                    [
                        {"unique_id": "U-1", "tty": "/dev/ttys001", "name": "s1"},
                        {"unique_id": "U-2", "tty": "/dev/ttys002", "name": "s2"},
                    ],
                    "U-1",
                ),
                iterm_tails_fn=fake_batch,
                iterm_tail_fn=fake_single,
            )
            gw = MobileGateway(collector=collector, ws_hub=MobileWebSocketHub(), terminal_bridge=bridge, enable_probe=True)

            detail = gw.get_session_detail(cid1)
            self.assertIsNotNone(detail)
            assert detail is not None
            self.assertEqual(detail["session"]["status"], "waiting_approval")
            self.assertEqual(counts["batch"], 0)
            self.assertEqual(counts["single"], 1)
            self.assertIn(os.path.abspath(repo1), git_cwds)
            self.assertNotIn(os.path.abspath(repo2), git_cwds)

            git_cwds.clear()
            turns = gw.get_session_turns(cid1)
            self.assertIsNotNone(turns)
            self.assertEqual(counts["single"], 1)
            self.assertEqual(git_cwds, [])

    def test_static_symlink_traversal_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            static_dir = os.path.join(td, "static")
            outside_dir = os.path.join(td, "outside")
            os.makedirs(static_dir, exist_ok=True)
            os.makedirs(outside_dir, exist_ok=True)
            secret_file = os.path.join(outside_dir, "secret.txt")
            with open(secret_file, "w", encoding="utf-8") as f:
                f.write("top-secret")
            os.symlink(secret_file, os.path.join(static_dir, "leak.txt"))
            with open(os.path.join(static_dir, "ok.txt"), "w", encoding="utf-8") as f:
                f.write("hello")

            collector = _make_isolated_collector(td)
            with mock.patch("agy_dashboard.server.STATIC_DIR", static_dir):
                handler_cls = create_handler(
                    collector,
                    auth_manager=MobileAuthManager(config_path=os.path.join(td, "mg.json")),
                )

                def get_path(req_path: str) -> tuple[int, bytes]:
                    raw_req = f"GET {req_path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("ascii")
                    out_buf = io.BytesIO()

                    class DummySock:
                        def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                            return io.BytesIO(raw_req) if "r" in mode else out_buf

                        def sendall(self, data: bytes) -> None:
                            out_buf.write(data)

                    handler_cls(DummySock(), ("127.0.0.1", 55555), None)  # type: ignore[arg-type]
                    head_b, body_b = out_buf.getvalue().split(b"\r\n\r\n", 1)
                    code = int(head_b.decode("ascii", errors="replace").splitlines()[0].split()[1])
                    return code, body_b

                code_ok, body_ok = get_path("/ok.txt")
                self.assertEqual(code_ok, 200)
                self.assertEqual(body_ok, b"hello")
                code_leak, _ = get_path("/leak.txt")
                self.assertEqual(code_leak, 403)

    def test_phase2_overview_pair_verify_fleet_action_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            codex_dir = os.path.join(td, "codex_data")
            dsh_dir = os.path.join(td, "dsh_data")
            ws_dir = os.path.join(td, "ws-alpha")
            os.makedirs(ws_dir, exist_ok=True)
            now_sec = int(time.time())
            step_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_sec - 120))
            cdx_sid = "12345678-1111-2222-3333-444444444444"
            cdx_path = os.path.join(codex_dir, "sessions", "2026", "12", "05", f"rollout-2026-12-05T10-00-00-{cdx_sid}.jsonl")
            _write_jsonl(
                cdx_path,
                [
                    {"timestamp": step_iso, "type": "session_meta", "payload": {"id": cdx_sid, "cwd": ws_dir, "model_provider": "openai"}},
                    {"timestamp": step_iso, "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
                    {"timestamp": step_iso, "type": "event_msg", "payload": {"type": "user_message", "message": "Token sk-secretov1234567890abcd"}},
                    {"timestamp": step_iso, "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 9000, "cached_input_tokens": 4000, "output_tokens": 500}, "last_token_usage": {"input_tokens": 9000, "cached_input_tokens": 4000, "output_tokens": 500}}}},
                ],
            )
            dsh_path = os.path.join(dsh_dir, "sessions", "p1", "session-dsov", "session.v4.jsonl")
            _write_jsonl(
                dsh_path,
                [
                    {"type": "session", "id": "session-dsov", "cwd": ws_dir, "createdAt": (now_sec - 180) * 1000},
                    {"type": "session/title", "data": {"title": "Leak ghp_SyntheticTestToken0123456789abcd Bearer secret-tk-99"}},
                    {"type": "assistant/message", "time": (now_sec - 60) * 1000, "data": {"model": "deepseek-pro", "usage": {"inputTokens": 3000, "cacheReadTokens": 5000, "cacheWriteTokens": 0, "outputTokens": 400}}},
                ],
            )

            cli_dir = os.path.join(td, "cli")
            os.makedirs(cli_dir, exist_ok=True)
            empty_hooks = os.path.join(td, "hooks.json")
            with open(empty_hooks, "w", encoding="utf-8") as f:
                json.dump({}, f)
            collector = AgyTokenCollector(
                cli_dir=cli_dir,
                desktop_dir=os.path.join(td, "desktop_empty"),
                include_desktop=False,
                colab_dir=os.path.join(td, "colab_empty"),
                colab_cache_path=os.path.join(td, "colab_cache.json"),
                colab_ledger_path=os.path.join(td, "colab_ledger.json"),
                enable_colab_cloud=False,
                colab_run_state_dir=os.path.join(td, "colab_run_empty"),
                codex_dir=codex_dir,
                dsh_dir=dsh_dir,
                review_hooks_json_path=empty_hooks,
            )
            collector.quota_fetcher._fetching = True
            auth_mgr = MobileAuthManager(config_path=os.path.join(td, "mg.json"))
            bus = _EventBus()
            ws_hub = MobileWebSocketHub()
            gw = MobileGateway(collector=collector, ws_hub=ws_hub, enable_probe=False)
            handler_cls = create_handler(
                collector,
                auth_manager=auth_mgr,
                ws_hub=ws_hub,
                mobile_gateway=gw,
                event_bus=bus,
                stats_cache_ttl_sec=10.0,
            )

            def call_handler(
                method: str,
                path: str,
                *,
                client_ip: str = "127.0.0.1",
                headers: dict[str, str] | None = None,
                body_obj: dict | None = None,
            ) -> tuple[int, bytes]:
                hdrs = dict(headers or {})
                body_bytes = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
                lines = [f"{method} {path} HTTP/1.1", "Host: localhost"]
                for k, v in hdrs.items():
                    lines.append(f"{k}: {v}")
                if body_obj is not None:
                    lines.append("Content-Type: application/json")
                    lines.append(f"Content-Length: {len(body_bytes)}")
                raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body_bytes
                out_buf = io.BytesIO()

                class DummySock:
                    def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                        return io.BytesIO(raw_req) if "r" in mode else out_buf

                    def sendall(self, data: bytes) -> None:
                        out_buf.write(data)

                handler_cls(DummySock(), (client_ip, 44445), None)  # type: ignore[arg-type]
                head_b, resp_body = out_buf.getvalue().split(b"\r\n\r\n", 1)
                code = int(head_b.decode("ascii", errors="replace").splitlines()[0].split()[1])
                return code, resp_body

            try:
                tok = auth_mgr.get_token()

                # 1. pair/verify reports protocol_version & capabilities
                c_ver, b_ver = call_handler("POST", "/api/mobile/pair/verify", client_ip="100.64.10.20", headers={"Authorization": f"Bearer {tok}"}, body_obj={})
                self.assertEqual(c_ver, 200)
                ver_obj = json.loads(b_ver.decode("utf-8"))
                self.assertTrue(ver_obj["ok"])
                self.assertEqual(ver_obj["protocol_version"], 1)
                self.assertEqual(ver_obj["capabilities"], list(MOBILE_CAPABILITIES))

                # 2. /api/mobile/overview requires auth over Tailscale
                c_unauth, _ = call_handler("GET", "/api/mobile/overview", client_ip="100.64.10.20")
                self.assertEqual(c_unauth, 401)

                # 3. Cache sharing between /api/stats and /api/mobile/overview + full compact schema + redaction
                orig_collect = collector.collect
                collect_calls = {"count": 0}

                def counted_collect(*args, **kwargs):  # type: ignore[no-untyped-def]
                    collect_calls["count"] += 1
                    return orig_collect(*args, **kwargs)

                with mock.patch.object(collector, "collect", side_effect=counted_collect):
                    c_st, _ = call_handler("GET", "/api/stats?window=5h", client_ip="127.0.0.1")
                    self.assertEqual(c_st, 200)
                    self.assertEqual(collect_calls["count"], 1)

                    c_ov, b_ov = call_handler(
                        "GET",
                        "/api/mobile/overview?window=5h&jobs_limit=5&external_limit=3",
                        client_ip="100.64.10.20",
                        headers={"Authorization": f"Bearer {tok}"},
                    )
                    self.assertEqual(c_ov, 200)
                    self.assertEqual(collect_calls["count"], 1)  # Reused /api/stats cache!
                    raw_ov = b_ov.decode("utf-8")
                    self.assertNotIn("sk-secretov1234567890abcd", raw_ov)
                    self.assertNotIn("ghp_SyntheticTestToken0123456789abcd", raw_ov)
                    self.assertNotIn("secret-tk-99", raw_ov)
                    ov = json.loads(raw_ov)
                    self.assertTrue(ov["ok"])
                    self.assertEqual(ov["capabilities"], list(MOBILE_CAPABILITIES))
                    self.assertIn("subscription", ov["channels"])
                    self.assertIn("vertex", ov["channels"])
                    self.assertIn("aistudio", ov["channels"])
                    self.assertTrue(ov["channels"]["codex"]["available"])
                    self.assertTrue(ov["channels"]["deepseek"]["available"])
                    self.assertEqual(len(ov["projects"]), 1)
                    proj = ov["projects"][0]
                    self.assertEqual(proj["name"], "ws-alpha")
                    self.assertEqual(proj["path"], ws_dir)
                    self.assertTrue(proj["key"])
                    self.assertGreater(proj["cdx_cost_usd"], 0.0)
                    self.assertGreater(proj["dsh_cost_cny"], 0.0)

                    # ?refresh=1 bypasses cache
                    c_ov2, _ = call_handler(
                        "GET",
                        "/api/mobile/overview?window=5h&refresh=1",
                        client_ip="100.64.10.20",
                        headers={"Authorization": f"Bearer {tok}"},
                    )
                    self.assertEqual(c_ov2, 200)
                    self.assertEqual(collect_calls["count"], 2)

                # 4. POST /api/mobile/fleet/action validation & execution
                c_bad_t, b_bad_t = call_handler("POST", "/api/mobile/fleet/action", body_obj={"target": "bogus", "action": "start"})
                self.assertEqual(c_bad_t, 400)
                self.assertEqual(json.loads(b_bad_t.decode("utf-8"))["error"], "invalid_target")

                c_bad_a, b_bad_a = call_handler("POST", "/api/mobile/fleet/action", body_obj={"target": "remote-control", "action": "bogus"})
                self.assertEqual(c_bad_a, 400)
                err_a = json.loads(b_bad_a.decode("utf-8"))
                self.assertEqual(err_a["error"], "invalid_action")
                self.assertEqual(err_a["target"], "remote_control")

                with mock.patch.object(
                    collector,
                    "toggle_away_mode",
                    return_value={"ok": True, "message": "away check ok", "away_mode": {"enabled": False}},
                ) as m_away:
                    c_act, b_act = call_handler(
                        "POST",
                        "/api/mobile/fleet/action",
                        client_ip="100.64.10.20",
                        headers={"Authorization": f"Bearer {tok}"},
                        body_obj={"target": "away-mode", "action": "check"},
                    )
                self.assertEqual(c_act, 200)
                act_obj = json.loads(b_act.decode("utf-8"))
                self.assertTrue(act_obj["ok"])
                self.assertEqual(act_obj["target"], "away_mode")
                self.assertEqual(act_obj["action"], "check")
                m_away.assert_called_once_with("check", suppress_feishu_notify=False)
            finally:
                bus.close_all()
                collector.review_store.close()

    def test_mobile_sessions_parallel_git_summary_across_unique_cwds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cwd_a = os.path.join(td, "repo_a")
            cwd_b = os.path.join(td, "repo_b")
            os.makedirs(cwd_a, exist_ok=True)
            os.makedirs(cwd_b, exist_ok=True)
            collector = _make_isolated_collector(td)
            try:
                c1 = "11111111-aaaa-1111-1111-111111111111"
                c2 = "22222222-aaaa-2222-2222-222222222222"
                c3 = "33333333-aaaa-3333-3333-333333333333"
                git_calls: list[str] = []
                git_lock = threading.Lock()

                def fake_run(argv: list[str], timeout: float) -> tuple[int, str, str]:
                    if argv and argv[0] == "git" and len(argv) >= 3:
                        time.sleep(0.05)
                        with git_lock:
                            git_calls.append(argv[2])
                        br = "branch-a" if argv[2] == os.path.abspath(cwd_a) else "branch-b"
                        return 0, f"# branch.head {br}\n1 .M N... 100644 100644 100644 h1 h2 app.py\n", ""
                    return 0, "OK", ""

                bridge = TerminalBridge(
                    enable_probe=True,
                    registry_path="",
                    run_cmd_fn=fake_run,
                    procs_fn=lambda: [
                        {"pid": 11, "ppid": 1, "tty": "/dev/ttys001", "etime": "01:00", "stat": "S+", "command": "agy", "cwd": cwd_a, "conversation_id": c1},
                        {"pid": 12, "ppid": 1, "tty": "/dev/ttys002", "etime": "01:00", "stat": "S+", "command": "agy", "cwd": cwd_b, "conversation_id": c2},
                        {"pid": 13, "ppid": 1, "tty": "/dev/ttys003", "etime": "01:00", "stat": "S+", "command": "agy", "cwd": cwd_a, "conversation_id": c3},
                    ],
                    tmux_panes_fn=lambda: [],
                    iterm_sessions_fn=lambda: (
                        [
                            {"unique_id": "U-1", "tty": "/dev/ttys001", "name": "s1"},
                            {"unique_id": "U-2", "tty": "/dev/ttys002", "name": "s2"},
                            {"unique_id": "U-3", "tty": "/dev/ttys003", "name": "s3"},
                        ],
                        "U-1",
                    ),
                    iterm_tails_fn=lambda uids, ml: {u: "> " for u in uids},
                    iterm_tail_fn=lambda uid, ml: (True, "> "),
                )
                gw = MobileGateway(collector=collector, ws_hub=MobileWebSocketHub(), terminal_bridge=bridge, enable_probe=True)
                res = gw.get_sessions(active_only=True)
                self.assertEqual(len(res["sessions"]), 3)
                self.assertEqual(len(git_calls), 2)
                self.assertEqual(set(git_calls), {os.path.abspath(cwd_a), os.path.abspath(cwd_b)})
                by_id = {s["conversation_id"] or s["id"]: s for s in res["sessions"]}
                self.assertEqual(by_id[c1]["git"]["branch"], "branch-a")
                self.assertEqual(by_id[c3]["git"]["branch"], "branch-a")
                self.assertEqual(by_id[c2]["git"]["branch"], "branch-b")
            finally:
                collector.review_store.close()

    def test_websocket_phase2_fleet_subscribe_snapshot_and_action(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            collector = _make_isolated_collector(td)
            ws_hub = MobileWebSocketHub()
            auth_mgr = MobileAuthManager(config_path=os.path.join(td, "mg.json"))
            gateway = MobileGateway(
                collector=collector,
                ws_hub=ws_hub,
                enable_probe=False,
                kqueue_fallback_sec=0.1,
            )
            handler_cls = create_handler(
                collector,
                auth_manager=auth_mgr,
                ws_hub=ws_hub,
                mobile_gateway=gateway,
                server_meta={"bind_host": "127.0.0.1", "port": 0},
            )
            ThreadingHTTPServer.allow_reuse_address = True
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = httpd.server_address[1]
            gateway.start()
            srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            srv_thread.start()

            sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
            try:
                ws_key = base64.b64encode(b"abcdef0123456789").decode("ascii")
                tok = auth_mgr.get_token()
                req = (
                    f"GET /ws/mobile?token={tok}&fleet=1 HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n"
                    "\r\n"
                ).encode("ascii")
                sock.sendall(req)

                hdr_buf = bytearray()
                while b"\r\n\r\n" not in hdr_buf:
                    chunk = sock.recv(1)
                    if not chunk:
                        raise RuntimeError("Socket closed before HTTP 101")
                    hdr_buf.extend(chunk)
                self.assertIn("101 Switching Protocols", hdr_buf.decode("ascii", errors="replace"))

                def recv_until_type(wanted_types: set[str], deadline_sec: float = 4.0) -> list[dict]:
                    found: list[dict] = []
                    end_at = time.monotonic() + deadline_sec
                    sock.settimeout(0.8)
                    while time.monotonic() < end_at:
                        try:
                            _, op, payload = read_ws_frame(sock)
                        except socket.timeout:
                            continue
                        if op == 0x1:
                            msg = json.loads(payload.decode("utf-8"))
                            found.append(msg)
                            if msg.get("type") in wanted_types:
                                return found
                    return found

                # 1. hello + sessions.snapshot + fleet.snapshot on ?fleet=1
                boot = recv_until_type({"fleet.snapshot"})
                hello_m = next((m for m in boot if m.get("type") == "hello"), None)
                self.assertIsNotNone(hello_m)
                assert hello_m is not None
                self.assertEqual(hello_m["capabilities"], list(MOBILE_CAPABILITIES))
                self.assertTrue(hello_m["fleet_stream"])
                fsnap = next((m for m in boot if m.get("type") == "fleet.snapshot"), None)
                self.assertIsNotNone(fsnap)
                assert fsnap is not None
                self.assertIn("away_mode", fsnap)
                self.assertIn("colab", fsnap)

                # 2. fleet.unsubscribe
                sock.sendall(_encode_client_ws_frame(0x1, json.dumps({"type": "fleet.unsubscribe", "request_id": "fu1"}).encode("utf-8")))
                unsub_m = recv_until_type({"fleet.subscribed"})
                self.assertTrue(any(m.get("type") == "fleet.subscribed" and m.get("fleet_stream") is False for m in unsub_m))

                # 3. fleet.subscribe -> fleet.subscribed + fleet.snapshot
                sock.sendall(_encode_client_ws_frame(0x1, json.dumps({"type": "fleet.subscribe", "request_id": "fs1", "window": "1h"}).encode("utf-8")))
                sub_m = recv_until_type({"fleet.snapshot"})
                self.assertTrue(any(m.get("type") == "fleet.subscribed" and m.get("fleet_stream") is True and m.get("window") == "1h" for m in sub_m))
                self.assertTrue(any(m.get("type") == "fleet.snapshot" and m.get("request_id") == "fs1" for m in sub_m))

                # 4. fleet.action -> action.result + fleet.update broadcast
                with mock.patch.object(
                    collector,
                    "toggle_away_mode",
                    return_value={"ok": True, "message": "ws away check ok", "away_mode": {"enabled": True}},
                ):
                    sock.sendall(
                        _encode_client_ws_frame(
                            0x1,
                            json.dumps({"type": "fleet.action", "request_id": "fa1", "target": "away_mode", "action": "check"}).encode("utf-8"),
                        )
                    )
                    msgs = recv_until_type({"action.result"}, deadline_sec=3.0)
                    if not any(m.get("type") == "fleet.update" for m in msgs):
                        msgs.extend(recv_until_type({"fleet.update"}, deadline_sec=3.0))
                act_r = next((m for m in msgs if m.get("type") == "action.result"), None)
                self.assertIsNotNone(act_r)
                assert act_r is not None
                self.assertTrue(act_r["ok"])
                self.assertEqual(act_r["request_id"], "fa1")
                self.assertEqual(act_r["action"], "fleet.action")
                self.assertEqual(act_r["fleet_action"], "check")
                self.assertEqual(act_r["target"], "away_mode")
                self.assertTrue(any(m.get("type") == "fleet.update" for m in msgs))
            finally:
                try:
                    sock.close()
                except Exception:
                    pass
                gateway.stop()
                httpd.shutdown()
                httpd.server_close()
                collector.review_store.close()

    def test_end_to_end_cli_server_startup_lan_precedence_matrix(self) -> None:
        """Verify live `dashboard.py` HTTP `/api/mobile/pairing` honors CLI > Env > Config > False across default & custom `--cli-dir`."""
        import subprocess
        import sys
        import urllib.request

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        dashboard_py = os.path.join(repo_root, "dashboard.py")

        def probe_live_pairing(extra_args: list[str], env_map: dict[str, str | None]) -> bool:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_ephem:
                s_ephem.bind(("127.0.0.1", 0))
                port = int(s_ephem.getsockname()[1])
            env = dict(os.environ)
            for k, v in env_map.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
            proc = subprocess.Popen(
                [sys.executable, dashboard_py, "--host", "127.0.0.1", "--port", str(port), "--no-desktop", *extra_args],
                cwd=repo_root,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 8.0
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                last_err = ""
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        err_txt = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
                        raise AssertionError(f"dashboard.py exited early ({proc.returncode}): {err_txt}")
                    try:
                        with opener.open(f"http://127.0.0.1:{port}/api/mobile/pairing", timeout=0.6) as resp:
                            body = json.loads(resp.read().decode("utf-8"))
                            return bool(body["allow_lan_private"])
                    except Exception as exc:
                        last_err = str(exc)
                        time.sleep(0.08)
                raise AssertionError(f"Timed out waiting for live /api/mobile/pairing on port {port}: {last_err}")
            finally:
                import signal
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        proc.kill()
                    proc.wait(timeout=1.0)
                if proc.stderr:
                    proc.stderr.close()

        for use_custom_cli in (False, True):
            with tempfile.TemporaryDirectory() as td:
                home_dir = os.path.join(td, "home")
                os.makedirs(home_dir, exist_ok=True)
                base_args: list[str] = []
                base_env: dict[str, str | None] = {
                    "HOME": home_dir,
                    "PATH": "/usr/bin:/bin",
                    "AGY_MOBILE_ALLOW_LAN": None,
                    "AGY_DASHBOARD_HOST": None,
                    "AGY_DASHBOARD_PORT": None,
                }
                if use_custom_cli:
                    custom_cli = os.path.join(td, "custom_cli")
                    os.makedirs(custom_cli, exist_ok=True)
                    base_args = ["--cli-dir", custom_cli]
                    base_env["AGY_DASHBOARD_DATA_DIR"] = None
                else:
                    default_cli = os.path.join(home_dir, ".gemini", "antigravity-cli")
                    os.makedirs(default_cli, exist_ok=True)
                    base_env["AGY_DASHBOARD_DATA_DIR"] = os.path.join(td, "data")

                # 1. Cold boot with AGY_MOBILE_ALLOW_LAN=1 -> True, and unsetting env next boot restores False!
                self.assertTrue(probe_live_pairing(base_args, {**base_env, "AGY_MOBILE_ALLOW_LAN": "1"}))
                self.assertFalse(probe_live_pairing(base_args, {**base_env, "AGY_MOBILE_ALLOW_LAN": None}))

                # 2. CLI --allow-lan overrides AGY_MOBILE_ALLOW_LAN=0 -> True (and persists True)
                self.assertTrue(
                    probe_live_pairing([*base_args, "--allow-lan"], {**base_env, "AGY_MOBILE_ALLOW_LAN": "0"})
                )
                self.assertTrue(probe_live_pairing(base_args, {**base_env, "AGY_MOBILE_ALLOW_LAN": None}))

                # 3. AGY_MOBILE_ALLOW_LAN=0 overrides persisted True -> False
                self.assertFalse(probe_live_pairing(base_args, {**base_env, "AGY_MOBILE_ALLOW_LAN": "0"}))

                # 4. CLI --no-allow-lan overrides AGY_MOBILE_ALLOW_LAN=1 -> False (and persists False)
                self.assertFalse(
                    probe_live_pairing([*base_args, "--no-allow-lan"], {**base_env, "AGY_MOBILE_ALLOW_LAN": "1"})
                )
                self.assertFalse(probe_live_pairing(base_args, {**base_env, "AGY_MOBILE_ALLOW_LAN": None}))


if __name__ == "__main__":
    unittest.main()
