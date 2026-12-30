"""Offline smoke tests for agy-feishu-bridge modules, hooks, cards, transcript Mini-Map, ops fallback, and routing."""

from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import importlib.util
import unittest
from unittest.mock import patch

if importlib.util.find_spec("lark_oapi") is None:
    raise unittest.SkipTest("lark_oapi not installed in active interpreter")

_RUNTIME_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime")
sys.path.insert(0, _RUNTIME_DIR)

from bridge_lib.daemon import (  # noqa: E402
    DedupeCache,
    FeishuBridgeApp,
    _extract_message_text,
    _parse_ctx_args,
    _parse_id_and_rest,
    _parse_new_args,
)
from bridge_lib.env_config import BridgeConfig, apply_proxy_bypass, detect_client_platform  # noqa: E402
from bridge_lib.feishu_cards import (  # noqa: E402
    build_approval_alert_card,
    build_away_mode_card,
    build_away_summary_card,
    build_cockpit_card,
    build_context_card,
    build_focus_live_card,
    build_help_card,
    build_peek_card,
    build_remote_control_card,
    build_session_list_card,
    build_status_report_card,
    build_stop_done_card,
    build_system_notice_card,
)
from bridge_lib.ops_ctl import (  # noqa: E402
    away_mode_command,
    connect_remote_control,
    force_restart_remote_control,
    get_remote_control_status,
    stop_remote_control,
)
from bridge_lib.session_manager import (  # noqa: E402
    SessionManager,
    _classify_screen_state,
    _probe_transcript_activity,
)
from bridge_lib.terminal_ctl import (  # noqa: E402
    _screen_bottom_is_selector,
    _screen_bottom_is_yn_prompt,
    clean_terminal_tail,
    redact_secrets,
    register_secret_literal,
)
from bridge_lib.transcript_view import (  # noqa: E402
    beautify_mobile_markdown,
    clip_markdown_preserving_fences,
    extract_agent_progress_snapshot,
    get_latest_turn_brief,
    load_conversation_view,
)


class BridgeSmokeTests(unittest.TestCase):
    def test_proxy_bypass_and_platform(self) -> None:
        apply_proxy_bypass()
        import requests.utils

        self.assertTrue(
            requests.utils.should_bypass_proxies("https://open.larksuite.com/open-apis/im/v1/messages", None)
        )
        self.assertTrue(
            requests.utils.should_bypass_proxies("https://open.feishu.cn/open-apis/im/v1/messages", None)
        )
        plat = detect_client_platform()
        self.assertIn(plat["brand"], ("feishu", "lark"))
        self.assertTrue(plat["domain"].startswith("https://open."))

    def test_config_file_mode_600(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "config.json")
            cfg = BridgeConfig(brand="lark", domain="https://open.larksuite.com", app_id="cli_test123456", app_secret="sec_secret")
            cfg.save(p)
            st = os.stat(p)
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
            loaded = BridgeConfig.load(p)
            self.assertEqual(loaded.app_id, "cli_test123456")
            self.assertEqual(loaded.masked_dict()["app_secret"], "***")

    def test_clean_tail_strips_borders_chrome_and_redacts(self) -> None:
        register_secret_literal("my_dummy_app_secret_987654")
        raw = (
            "\x1b[32mOK\x1b[0m\n"
            "╭────────────────────────────────────────╮\n"
            "│   hello world                          │\n"
            "│ ⎿  nested step                         │\n"
            "╰────────────────────────────────────────╯\n"
            "| ColA | ColB |\n"
            "Authorization: Bearer abcdef1234567890xyz\n"
            "key=AIzaSyDUMMYVALUE1234567890abcdef\n"
            "sec=my_dummy_app_secret_987654\n"
            "──────────────────────────────────────────\n"
            "agy-dashboard | Gemini 3 | Ctx: 14%\n"
            "Quota[auto: 98%]\n"
            "shift+tab to cycle · esc to dismiss\n"
            "line_end\n"
        )
        cleaned = clean_terminal_tail(raw, max_lines=20)
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("╭", cleaned)
        self.assertNotIn("│", cleaned)
        self.assertNotIn("Ctx: 14%", cleaned)
        self.assertNotIn("Quota[", cleaned)
        self.assertNotIn("shift+tab", cleaned)
        self.assertIn("  hello world", cleaned)
        self.assertIn("↳ nested step", cleaned)
        self.assertIn("| ColA | ColB |", cleaned)
        self.assertNotIn("abcdef1234567890xyz", cleaned)
        self.assertNotIn("AIzaSyDUMMYVALUE", cleaned)
        self.assertNotIn("my_dummy_app_secret_987654", cleaned)
        self.assertIn("[REDACTED]", cleaned)
        self.assertTrue(cleaned.endswith("line_end"))
        self.assertEqual(redact_secrets("token=my_dummy_app_secret_987654"), "token=[REDACTED]")

    def test_transcript_view_minimap_and_selective_full_hydration(self) -> None:
        cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        with tempfile.TemporaryDirectory() as td:
            logs_dir = os.path.join(td, "brain", cid, ".system_generated", "logs")
            os.makedirs(logs_dir, exist_ok=True)
            tp = os.path.join(logs_dir, "transcript.jsonl")
            tp_full = os.path.join(logs_dir, "transcript_full.jsonl")

            compact_events = [
                # Turn 1 with duplicate empty USER_INPUT coalesced + XML stripping
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "created_at": "2026-12-05T01:00:00Z",
                    "content": "<CONTEXT_SUMMARY>old summary</CONTEXT_SUMMARY><USER_REQUEST>检查 auth.py 登录逻辑</USER_REQUEST>",
                },
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "created_at": "2026-12-05T01:00:01Z",
                    "content": "<USER_REQUEST>检查 auth.py 登录逻辑</USER_REQUEST>",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 1,
                    "status": "DONE",
                    "model": "MODEL_GEMINI_PRO",
                    "created_at": "2026-12-05T01:00:05Z",
                    "thinking": "Reading auth files first",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": '"/tmp/work/auth.py"'}},
                        {"name": "read_file", "args": {"Path": '"/tmp/work/server.py"'}},
                    ],
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 2,
                    "status": "DONE",
                    "created_at": "2026-12-05T01:00:10Z",
                    "content": "发现 [auth.py](file:///tmp/work/auth.py#L10-L20) 正常，Token key=sk-secret1234567890abcdef 已脱敏。",
                },
                # Turn 2 with truncated content hydrated from transcript_full.jsonl ONLY when selected
                {
                    "type": "USER_INPUT",
                    "step_index": 3,
                    "created_at": "2026-12-05T01:05:00Z",
                    "content": "<USER_REQUEST>修复单测并补齐校验</USER_REQUEST>",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 4,
                    "status": "DONE",
                    "created_at": "2026-12-05T01:05:04Z",
                    "tool_calls": [
                        {"name": "edit_file", "args": {"Path": '"/tmp/work/auth.py"'}},
                        {"name": "run_command", "args": {"toolSummary": '"Unit tests"', "CommandLine": '"pytest -q"'}},
                    ],
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 5,
                    "status": "DONE",
                    "created_at": "2026-12-05T01:05:12Z",
                    "content": "已截断预览 [... truncated]",
                    "truncated_fields": ["content"],
                },
                # Turns 3..6 for Mini-Map pagination testing
                {"type": "USER_INPUT", "step_index": 6, "created_at": "2026-12-05T01:10:00Z", "content": "<USER_REQUEST>第三轮检查</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "step_index": 7, "status": "DONE", "created_at": "2026-12-05T01:10:05Z", "content": "第3轮完成"},
                {"type": "USER_INPUT", "step_index": 8, "created_at": "2026-12-05T01:15:00Z", "content": "<USER_REQUEST>第四轮优化</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "step_index": 9, "status": "DONE", "created_at": "2026-12-05T01:15:05Z", "content": "第4轮完成"},
                {"type": "USER_INPUT", "step_index": 10, "created_at": "2026-12-05T01:20:00Z", "content": "<USER_REQUEST>第五轮部署</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "step_index": 11, "status": "RUNNING", "created_at": "2026-12-05T01:20:05Z", "thinking": "正在部署中..."},
            ]

            full_events = list(compact_events)
            full_events[6] = {
                "type": "PLANNER_RESPONSE",
                "step_index": 5,
                "status": "DONE",
                "created_at": "2026-12-05T01:05:12Z",
                "content": "完整回复：全部 42 项单元测试已通过！",
            }

            with open(tp, "w", encoding="utf-8") as f:
                for ev in compact_events:
                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            with open(tp_full, "w", encoding="utf-8") as f:
                for ev in full_events:
                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")

            # Latest view (default -> Turn 5) with page_size=3 -> window T3..T5
            view_latest = load_conversation_view(cid, is_session_running=True, page_size=3, cli_dir=td, desktop_dir="")
            self.assertIsNotNone(view_latest)
            assert view_latest is not None
            self.assertEqual(view_latest["turn_count"], 5)
            self.assertEqual([t["turn_no"] for t in view_latest["window_turns"]], [3, 4, 5])
            self.assertEqual(view_latest["selected_turn"]["turn_no"], 5)
            self.assertEqual(view_latest["selected_turn"]["status"], "running")

            # Jump to Turn 1 -> coalesced prompt, stripped XML & links, redacted secret
            view_t1 = load_conversation_view(cid, target_turn=1, page_size=3, cli_dir=td, desktop_dir="")
            assert view_t1 is not None
            self.assertEqual(view_t1["selected_turn"]["user_prompt"], "检查 auth.py 登录逻辑")
            self.assertIn("`auth.py`", view_t1["selected_turn"]["assistant_reply"])
            self.assertNotIn("file:///", view_t1["selected_turn"]["assistant_reply"])
            self.assertNotIn("sk-secret1234567890abcdef", view_t1["selected_turn"]["assistant_reply"])

            # Jump to Turn 2 -> hydrates exact line from transcript_full.jsonl
            view_t2 = load_conversation_view(cid, target_turn=2, page_size=3, cli_dir=td, desktop_dir="")
            assert view_t2 is not None
            self.assertIn("全部 42 项单元测试已通过", view_t2["selected_turn"]["assistant_reply"])
            self.assertIn("auth.py", view_t2["selected_turn"]["edited_files"])

            brief = get_latest_turn_brief(cid, is_session_running=True, cli_dir=td, desktop_dir="")
            self.assertEqual(brief["turn_no"], 5)
            self.assertEqual(brief["user_prompt"], "第五轮部署")

    def test_ops_ctl_dashboard_and_offline_fallback(self) -> None:
        recorded_requests = []
        poll_count = {"n": 0}
        away_state = {"enabled": False}

        class MockDashHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/api/remote-control"):
                    poll_count["n"] += 1
                    connected = True if poll_count["n"] >= 2 else None
                    body = {
                        "ok": True,
                        "remote_control": {
                            "installed": True,
                            "running": True,
                            "status": "running",
                            "state_label": "云端在线" if connected else "握手中",
                            "cloud_connected": connected,
                            "pid": 4321,
                            "instance_name": "mac-mini",
                            "outbound_conns": 1 if connected else 0,
                            "auto_reconnect": {"enabled": True, "circuit_open": False, "consecutive_failures": 0, "total_reconnects": 2},
                        },
                    }
                elif self.path.startswith("/api/away-mode"):
                    body = {
                        "ok": True,
                        "away_mode": {
                            "enabled": away_state["enabled"],
                            "active_duration_sec": 30 if away_state["enabled"] else 0,
                            "checklist": {"overall": "ok" if away_state["enabled"] else "idle", "checks": [], "power": {}},
                            "stats": {},
                        },
                    }
                else:
                    body = {"ok": False}
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                recorded_requests.append((self.path, payload))
                if self.path == "/api/remote-control":
                    act = str(payload.get("action") or "")
                    if act == "stop":
                        rc_payload = {
                            "installed": True,
                            "running": False,
                            "status": "stopped",
                            "state_label": "已停止 (按需待命)",
                            "cloud_connected": None,
                            "pid": None,
                            "instance_name": "",
                            "outbound_conns": None,
                            "auto_reconnect": {"enabled": False, "circuit_open": False, "consecutive_failures": 0, "total_reconnects": 2},
                        }
                        msg_txt = "已停止并注销 Remote Control 守护进程"
                    elif act == "connect":
                        rc_payload = {
                            "installed": True,
                            "running": True,
                            "status": "running",
                            "state_label": "正在握手",
                            "cloud_connected": None,
                            "pid": 4321,
                            "instance_name": "mac-mini",
                            "outbound_conns": 0,
                            "auto_reconnect": {"enabled": False, "circuit_open": False, "consecutive_failures": 0, "total_reconnects": 2},
                        }
                        msg_txt = "已按需启动 Remote Control"
                    else:
                        rc_payload = {
                            "installed": True,
                            "running": True,
                            "status": "running",
                            "state_label": "正在握手",
                            "cloud_connected": None,
                            "pid": 4321,
                            "instance_name": "mac-mini",
                            "outbound_conns": 0,
                            "auto_reconnect": {"enabled": True, "circuit_open": False, "consecutive_failures": 0, "total_reconnects": 2},
                        }
                        msg_txt = "已重置熔断并重启 Remote Control"
                    body = {
                        "ok": True,
                        "action": act,
                        "message": msg_txt,
                        "remote_control": rc_payload,
                    }
                elif self.path == "/api/away-mode":
                    act = payload.get("action")
                    if act == "enter":
                        away_state["enabled"] = True
                    elif act == "exit":
                        away_state["enabled"] = False
                    body = {
                        "ok": True,
                        "action": act,
                        "message": "离开模式状态已更新",
                        "away_mode": {
                            "enabled": away_state["enabled"],
                            "active_duration_sec": 5 if away_state["enabled"] else 0,
                            "checklist": {
                                "overall": "ok" if away_state["enabled"] else "idle",
                                "checks": [{"id": "stayawake", "label": "防休眠", "status": "pass" if away_state["enabled"] else "idle", "detail": "ok"}],
                                "power": {"on_ac": True, "label": "电源适配器"},
                            },
                            "stats": {},
                        },
                        "remote_control": {"running": True, "cloud_connected": True},
                        "feishu_bridge": {"stay_awake": away_state["enabled"]},
                    }
                else:
                    body = {"ok": False}
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockDashHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            rc_res = force_restart_remote_control(wait_sec=4.0, dashboard_url=base)
            self.assertTrue(rc_res["ok"])
            self.assertFalse(rc_res["fallback"])
            self.assertTrue(rc_res["remote_control"]["cloud_connected"])
            self.assertIn(("/api/remote-control", {"action": "reset_breaker", "reconnect": True}), recorded_requests)

            rc_conn = connect_remote_control(wait_sec=4.0, dashboard_url=base)
            self.assertTrue(rc_conn["ok"])
            self.assertTrue(rc_conn["remote_control"]["cloud_connected"])
            self.assertIn(("/api/remote-control", {"action": "connect"}), recorded_requests)

            rc_stop = stop_remote_control(dashboard_url=base)
            self.assertTrue(rc_stop["ok"])
            self.assertFalse(rc_stop["remote_control"]["running"])
            self.assertIn(("/api/remote-control", {"action": "stop"}), recorded_requests)

            aw_on = away_mode_command("enter", dashboard_url=base)
            self.assertTrue(aw_on["ok"])
            self.assertFalse(aw_on["fallback"])
            self.assertTrue(aw_on["away_mode"]["enabled"])
            self.assertIn(("/api/away-mode", {"action": "enter", "suppress_feishu_notify": True}), recorded_requests)

            aw_off = away_mode_command("off", dashboard_url=base)
            self.assertTrue(aw_off["ok"])
            self.assertFalse(aw_off["away_mode"]["enabled"])
        finally:
            srv.shutdown()
            srv.server_close()

        # Verify offline fallback safely with mocked subprocesses
        dead_base = f"http://127.0.0.1:{port}"
        with patch("bridge_lib.ops_ctl.resolve_agy_bin", return_value="/usr/bin/agy"), patch(
            "bridge_lib.ops_ctl._resolve_agy_feishu_cli", return_value="/tmp/agy-feishu"
        ), patch("bridge_lib.ops_ctl._run_cmd", return_value=(0, "StayAwake: ON (caffeinate PID 777)", "")):
            fb_away = away_mode_command("enter", dashboard_url=dead_base)
            self.assertTrue(fb_away["fallback"])
            self.assertTrue(fb_away["away_mode"]["enabled"])
            fb_rc = get_remote_control_status(dashboard_url=dead_base)
            self.assertTrue(fb_rc["fallback"])

    def test_known_iterm_fallback_preserves_short_id_on_partial_blip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sess_dir = os.path.join(td, "sessions")
            reg_path = os.path.join(sess_dir, "registry.json")
            os.makedirs(sess_dir, exist_ok=True)
            with patch("bridge_lib.session_manager.SESSIONS_DIR", sess_dir), patch(
                "bridge_lib.session_manager.REGISTRY_PATH", reg_path
            ):
                mgr = SessionManager(stable_sec=15)
                procs = [
                    {"pid": 5575, "ppid": 1, "tty": "/dev/ttys015", "etime": "01:00", "stat": "S+", "command": "agy", "cwd": "/tmp/p1", "conversation_id": ""},
                    {"pid": 5576, "ppid": 1, "tty": "/dev/ttys002", "etime": "01:00", "stat": "S+", "command": "agy", "cwd": "/tmp/p2", "conversation_id": ""},
                ]
                full_iterm = (
                    [
                        {"unique_id": "UID-15", "tty": "/dev/ttys015", "name": "agy"},
                        {"unique_id": "UID-02", "tty": "/dev/ttys002", "name": "agy"},
                    ],
                    "UID-15",
                )
                partial_iterm = ([{"unique_id": "UID-02", "tty": "/dev/ttys002", "name": "agy"}], "UID-02")

                with patch("bridge_lib.session_manager.discover_agy_processes", return_value=procs), patch(
                    "bridge_lib.session_manager.list_tmux_panes", return_value=[]
                ), patch("bridge_lib.session_manager.list_iterm_sessions", return_value=full_iterm):
                    s1, _ = mgr.scan_and_refresh(fetch_tails=False)
                self.assertEqual([s["session_key"] for s in s1], ["iterm:UID-15", "iterm:UID-02"])

                with patch("bridge_lib.session_manager.discover_agy_processes", return_value=procs), patch(
                    "bridge_lib.session_manager.list_tmux_panes", return_value=[]
                ), patch("bridge_lib.session_manager.list_iterm_sessions", return_value=partial_iterm):
                    s2, _ = mgr.scan_and_refresh(fetch_tails=False)
                self.assertEqual([s["session_key"] for s in s2], ["iterm:UID-15", "iterm:UID-02"])
                self.assertEqual([s["short_id"] for s in s2], [s["short_id"] for s in s1])

    def test_approval_classification_and_yn_vs_selector(self) -> None:
        selector_txt = "Some output\nAllow this tool call?\n❯ 1. Allow once\n  2. Always allow\n  3. Deny (Esc to cancel)\n"
        self.assertTrue(_screen_bottom_is_selector(selector_txt))
        self.assertFalse(_screen_bottom_is_yn_prompt(selector_txt))
        st, _, hint = _classify_screen_state(selector_txt, None)
        self.assertEqual(st, "waiting_approval")
        self.assertTrue(hint)

        yn_txt = "Do you want to continue? [Y/n]\n"
        self.assertTrue(_screen_bottom_is_yn_prompt(yn_txt))
        st2, _, _ = _classify_screen_state(yn_txt, None)
        self.assertEqual(st2, "waiting_approval")

        idle_txt = "All done.\n────────────────────────────────\n> \n────────────────────────────────\nproj | Gemini | Ctx: 10%\n"
        st3, _, _ = _classify_screen_state(idle_txt, None)
        self.assertEqual(st3, "idle")

        run_txt = "⠋ Running unit tests (ctrl+c to interrupt)\n"
        st4, _, _ = _classify_screen_state(run_txt, None)
        self.assertEqual(st4, "running")

    def test_cards_serializable(self) -> None:
        sess = {
            "short_id": 1,
            "session_key": "iterm:UUID-1",
            "project": "demo",
            "cwd": os.path.expanduser("~/Work/demo"),
            "tty": "/dev/ttys001",
            "conversation_id": "12345678-1234-1234-1234-123456789012",
            "status": "waiting_approval",
            "screen_snippet": "Allow once?",
            "hook_updated_at": int(time.time()),
        }
        conv_view = {
            "conversation_id": sess["conversation_id"],
            "turn_count": 3,
            "window_start": 0,
            "window_end": 3,
            "page_size": 5,
            "window_turns": [
                {"turn_no": 1, "time_label": "10:00", "mini_label": "第一轮", "status": "done", "tool_count": 1},
                {"turn_no": 2, "time_label": "10:05", "mini_label": "第二轮", "status": "done", "tool_count": 2},
                {"turn_no": 3, "time_label": "10:10", "mini_label": "第三轮", "status": "running", "tool_count": 1},
            ],
            "selected_turn": {
                "turn_no": 2,
                "time_label": "10:05",
                "status": "done",
                "user_prompt": "检查测试",
                "steps": [{"kind": "tool", "text": "📖 读取 `a.py`"}],
                "edited_files": ["a.py"],
                "assistant_reply": "全部通过。",
                "thinking_preview": "",
                "error_text": "",
                "tool_count": 2,
            },
        }
        cards = [
            build_session_list_card([sess], 1),
            build_context_card(sess, conv_view, focus_id=1, live_tail="Allow once?"),
            build_peek_card(sess, "line 1\nline 2\n```block```", 1),
            build_remote_control_card(
                {
                    "ok": True,
                    "fallback": False,
                    "message": "已重连",
                    "remote_control": {"running": True, "cloud_connected": True, "pid": 111, "instance_name": "mac", "outbound_conns": 1, "auto_reconnect": {"enabled": True, "circuit_open": False, "consecutive_failures": 0, "total_reconnects": 1}},
                }
            ),
            build_away_mode_card(
                {
                    "ok": True,
                    "fallback": False,
                    "message": "已开启",
                    "away_mode": {"enabled": True, "active_duration_sec": 75, "checklist": {"overall": "ok", "checks": [{"id": "stayawake", "label": "防休眠", "status": "pass", "detail": "PID 123"}]}, "stats": {"approvals_alerted": 1}},
                }
            ),
            build_approval_alert_card(
                {"short_id": 1, "conversation_id": sess["conversation_id"], "project": "demo", "cwd": "/tmp/demo", "tool_hint": "run_command", "tail": "Approve?", "stable_sec": 15, "context_brief": {"turn_no": 3, "user_prompt": "运行单测"}},
                strong_mode=True,
            ),
            build_stop_done_card({"session": sess, "reason": "NO_TOOL_CALL", "is_error": False, "intent": "run tests", "actions_summary": "2 tools", "outcome": "All passed"}, 1),
            build_system_notice_card({"kind": "remote_control_circuit_open", "severity": "error", "title": "熔断", "summary": "连续失败", "details": {"consecutive_failures": 3}}),
            build_status_report_card([sess], 1, True),
            build_focus_live_card(sess, {"turn_no": 3, "turn_count": 3, "reply_full": "ok", "tool_count": 0, "steps": []}),
            build_away_summary_card([{"short_id": 1, "project": "demo", "turn_no": 3, "intent": "run tests", "edited_files": [], "outcome": "done"}]),
            build_help_card(sess),
        ]
        for c in cards:
            dumped = json.dumps(c, ensure_ascii=False)
            self.assertIn("header", dumped)
            self.assertIn("elements", dumped)
            self.assertTrue(
                any(k in dumped for k in ('"remote_connect"', '"remote_stop"', '"remote_restart"')),
                f"Missing 1-tap Remote button on card: {c.get('header')}",
            )

    def test_dedupe_and_parsers(self) -> None:
        dc = DedupeCache(max_entries=10, ttl_sec=60.0)
        self.assertFalse(dc.seen_or_add(["ev:1", "msg:1"]))
        self.assertTrue(dc.seen_or_add(["ev:1", "msg:2"]))
        self.assertTrue(dc.seen_or_add(["ev:2", "msg:1"]))
        self.assertFalse(dc.seen_or_add(["ev:3", "msg:3"]))

        self.assertEqual(
            _extract_message_text("text", json.dumps({"text": '<at user_id="ou_bot">@bot</at> 状态'})),
            "状态",
        )
        self.assertEqual(_parse_id_and_rest("#3 hello world"), (3, "hello world"))
        self.assertEqual(_parse_id_and_rest("2"), (2, ""))
        self.assertEqual(_parse_ctx_args("#2 T5"), (2, 5))
        self.assertEqual(_parse_ctx_args("T3"), (None, 3))
        self.assertEqual(_parse_ctx_args("#1"), (1, None))
        self.assertEqual(_parse_new_args('"/tmp/my dir" run tests'), ("/tmp/my dir", "run tests"))
        self.assertEqual(_parse_new_args("~/Work/demo check status"), ("~/Work/demo", "check status"))

    def test_pairing_and_command_routing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            cfg = BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                pairing_code="654321",
            )
            cfg.save(cfg_path)
            app = FeishuBridgeApp(config_path=cfg_path)
            replies = []
            chats = []
            patched = []
            rep_seq = {"n": 0}

            def _fake_reply_with_id(mid, mt, content, fallback_chat_id=""):
                rep_seq["n"] += 1
                replies.append((mt, content))
                return True, f"om_rep_{rep_seq['n']}"

            def _fake_chat_with_id(cid, mt, content):
                chats.append((cid, mt, content))
                return True, f"om_chat_{len(chats)}"

            app._reply_message_with_id = _fake_reply_with_id
            app._reply_message = lambda mid, mt, content, fallback_chat_id="": replies.append((mt, content)) or True
            app._send_to_chat_with_id = _fake_chat_with_id
            app._send_to_chat = lambda cid, mt, content: chats.append((cid, mt, content)) or True
            app._patch_card = lambda mid, card: patched.append((mid, card)) or True

            # Unpaired rejection
            app._handle_message_async("ou_stranger", "oc_1", "om_1", "text", "状态")
            self.assertIn("未绑定", replies[-1][1]["text"])

            # Pairing succeeds
            fake_sess = {
                "short_id": 1,
                "session_key": "iterm:U1",
                "project": "demo",
                "cwd": "/tmp/demo",
                "tty": "/dev/ttys001",
                "conversation_id": "11111111-1111-1111-1111-111111111111",
                "status": "idle",
            }
            with patch.object(app.sessions, "get_active_sessions", return_value=[fake_sess]):
                app._handle_message_async("ou_owner", "oc_1", "om_2", "text", "/pair 654321")
            self.assertIn("配对成功", replies[-1][1]["text"])
            self.assertIn("ou_owner", app.config.allowed_open_ids)
            # H-02: Pairing code MUST rotate immediately after successful /pair so it cannot be replayed
            self.assertNotEqual(app.config.pairing_code, "654321")
            self.assertEqual(app.config.masked_dict()["pairing_code"], "***")
            self.assertEqual(chats[-1][1], "interactive")

            # Replaying old code from another open_id fails, and 5 failed attempts trigger rate-limit lockout
            for attempt in range(6):
                app._handle_message_async("ou_attacker", "oc_atk", f"om_atk_{attempt}", "text", "/pair 654321")
            self.assertNotIn("ou_attacker", app.config.allowed_open_ids)
            self.assertIn("锁定", replies[-1][1]["text"])

            # Unknown slash command is NOT injected blindly
            app._handle_message_async("ou_owner", "oc_1", "om_3", "text", "/unknowncmd")
            self.assertIn("未识别的命令", replies[-1][1]["text"])

            # /use + natural non-command plain text emits ONE bottom Cockpit card (0 extra text chatter)
            with patch.object(app.sessions, "get_session_by_id", return_value=fake_sess), patch.object(
                app.sessions, "fetch_live_tail", return_value=(True, "ready prompt\n")
            ), patch(
                "bridge_lib.daemon.send_text_and_enter", return_value=(True, "ok")
            ) as mock_send:
                app._handle_message_async("ou_owner", "oc_1", "om_4", "text", "/use #1")
                self.assertEqual(app._get_focus_id("ou_owner"), 1)
                self.assertEqual(replies[-1][0], "interactive")
                self.assertIn("已将默认焦点切换", json.dumps(replies[-1][1], ensure_ascii=False))

                chat_count_before = len(chats)
                app._handle_message_async("ou_owner", "oc_1", "om_5", "text", "看一下为什么单元测试报错")
                mock_send.assert_called_once_with(fake_sess, "看一下为什么单元测试报错")
                self.assertEqual(replies[-1][0], "interactive")
                dumped_send = json.dumps(replies[-1][1], ensure_ascii=False)
                self.assertIn("已下发至", dumped_send)
                self.assertIn("#1 [demo]", dumped_send)
                self.assertEqual(len(chats), chat_count_before)

            # /remote restart & "重启remote" emit bottom Cockpit ops card then patch in place
            fake_rc_res = {
                "ok": True,
                "fallback": False,
                "message": "已强力重连",
                "remote_control": {"running": True, "cloud_connected": True, "pid": 999, "instance_name": "mac", "outbound_conns": 1, "auto_reconnect": {"enabled": True, "circuit_open": False, "consecutive_failures": 0, "total_reconnects": 1}},
            }
            with patch("bridge_lib.daemon.force_restart_remote_control", return_value=fake_rc_res) as mock_rc:
                app._handle_message_async("ou_owner", "oc_1", "om_6", "text", "重启remote")
                mock_rc.assert_called_once()
                self.assertEqual(replies[-1][0], "interactive")
                self.assertEqual(patched[-1][0], f"om_rep_{rep_seq['n']}")
                self.assertIn("Remote", patched[-1][1]["header"]["title"]["content"])

            # On-Demand text / voice aliases: 连接remote (/remote on), 断开remote (/remote off), bare /remote (status only)
            with patch("bridge_lib.daemon.connect_remote_control", return_value=fake_rc_res) as mock_conn:
                app._handle_message_async("ou_owner", "oc_1", "om_6b", "text", "连接remote")
                app._handle_message_async("ou_owner", "oc_1", "om_6c", "text", "/remote on")
                self.assertEqual(mock_conn.call_count, 2)
                self.assertIn("打开网页端", json.dumps(patched[-1][1], ensure_ascii=False))

            fake_rc_off = {
                "ok": True,
                "fallback": False,
                "message": "🔌 已断开并停止 Remote Control",
                "remote_control": {"running": False, "status": "stopped", "cloud_connected": None, "auto_reconnect": {"enabled": False, "circuit_open": False}},
            }
            with patch("bridge_lib.daemon.stop_remote_control", return_value=fake_rc_off) as mock_stop:
                app._handle_message_async("ou_owner", "oc_1", "om_6d", "text", "断开remote")
                app._handle_message_async("ou_owner", "oc_1", "om_6e", "text", "/remote off")
                self.assertEqual(mock_stop.call_count, 2)
                self.assertIn("连接 Remote", json.dumps(replies[-1][1], ensure_ascii=False))

            with patch("bridge_lib.daemon.get_remote_control_status", return_value=fake_rc_off) as mock_stat:
                app._handle_message_async("ou_owner", "oc_1", "om_6f", "text", "/remote")
                mock_stat.assert_called_once_with(refresh=True)
                self.assertIn("按需待命", json.dumps(replies[-1][1], ensure_ascii=False))

            # /away on and /away off sync _away_mode_active and reply with Cockpit ops card
            with patch(
                "bridge_lib.daemon.away_mode_command",
                return_value={"ok": True, "fallback": False, "message": "已开启", "away_mode": {"enabled": True, "active_duration_sec": 1, "checklist": {"overall": "ok", "checks": []}, "stats": {}}},
            ) as mock_aw:
                app._handle_message_async("ou_owner", "oc_1", "om_7", "text", "开启离开模式")
                mock_aw.assert_called_once_with("enter", away_state_path=app._away_state_path)
                self.assertTrue(app._away_mode_active)
                self.assertEqual(replies[-1][0], "interactive")
                self.assertIn("离开:开启", replies[-1][1]["header"]["title"]["content"])
            with patch(
                "bridge_lib.daemon.away_mode_command",
                return_value={"ok": True, "fallback": False, "message": "已退出", "away_mode": {"enabled": False, "active_duration_sec": 0, "checklist": {"overall": "idle", "checks": []}, "stats": {}}},
            ) as mock_aw_off:
                app._handle_message_async("ou_owner", "oc_1", "om_8", "text", "/away off")
                mock_aw_off.assert_called_once_with("exit", away_state_path=app._away_state_path)
                self.assertFalse(app._away_mode_active)
                self.assertIn("离开:关闭", replies[-1][1]["header"]["title"]["content"])

            # /ctx #1 T1 builds Cockpit ctx card and /raw #1 builds Cockpit raw card; card clicks patch in place
            fake_conv_view = {
                "conversation_id": fake_sess["conversation_id"],
                "turn_count": 2,
                "window_start": 0,
                "window_end": 2,
                "page_size": 5,
                "window_turns": [
                    {"turn_no": 1, "time_label": "09:00", "mini_label": "第一轮", "status": "done", "tool_count": 0},
                    {"turn_no": 2, "time_label": "09:05", "mini_label": "第二轮", "status": "done", "tool_count": 1},
                ],
                "selected_turn": {
                    "turn_no": 1,
                    "time_label": "09:00",
                    "status": "done",
                    "user_prompt": "第一轮指令",
                    "steps": [],
                    "edited_files": [],
                    "assistant_reply": "第一轮回复",
                    "thinking_preview": "",
                    "error_text": "",
                    "tool_count": 0,
                },
            }
            with patch.object(app.sessions, "get_session_by_id", return_value=fake_sess), patch.object(
                app.sessions, "fetch_live_tail", return_value=(True, "terminal line")
            ), patch(
                "bridge_lib.daemon.load_conversation_view", return_value=fake_conv_view
            ) as mock_cv:
                app._handle_message_async("ou_owner", "oc_1", "om_9", "text", "/ctx #1 T1")
                mock_cv.assert_called_once()
                self.assertIn("T1/2", replies[-1][1]["header"]["title"]["content"])

                # Card click Mini-Map Turn 1 patches original card in place
                app._handle_card_action_async("ou_owner", "oc_1", "om_card_1", {"cmd": "ctx", "sid": 1, "turn": 1, "p": 0, "patch": 1})
                self.assertEqual(patched[-1][0], "om_card_1")
                self.assertIn("对话上下文", patched[-1][1]["header"]["title"]["content"])

            with patch.object(app.sessions, "get_session_by_id", return_value=fake_sess), patch.object(
                app.sessions, "fetch_live_tail", return_value=(True, "terminal line")
            ):
                app._handle_message_async("ou_owner", "oc_1", "om_10", "text", "/raw #1")
                self.assertIn("实时终端画面", replies[-1][1]["header"]["title"]["content"])

    def test_hook_stop_nonblocking_fast(self) -> None:
        t0 = time.monotonic()
        proc = subprocess.run(
            [sys.executable, os.path.join(_RUNTIME_DIR, "hook_stop.py")],
            input="{}",
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "{}")
        self.assertLess(elapsed, 0.5)

    def test_mobile_beautify_latex_tables_and_fences(self) -> None:
        raw = (
            "结论：对于 $x \\in \\mathbb{R}^{n}$，损失函数满足\n"
            "$$\\frac{\\alpha + \\beta}{\\sqrt{n}} = \\sum_{i=1}^k x_i^2 \\le \\infty$$\n"
            "预算范围 $12.50 到 $50 保持原样，内联代码 `$x^2$` 不转义。\n\n"
            "| 模块 | 状态 | 耗时 |\n"
            "| :--- | :--- | ---: |\n"
            "| 网关 | OK | 12ms |\n"
            "| 卡片 | READY | 8ms |\n\n"
            "```python\n"
            "val = '$x^2$'\n"
            "def f(a):\n"
            "    return a + 1"
        )
        pretty = beautify_mobile_markdown(raw)
        self.assertIn("x ∈ ℝⁿ", pretty)
        self.assertIn("(α + β)/(√n) = ∑ᵢ₌₁ᵏ xᵢ² ≤ ∞", pretty)
        self.assertIn("$12.50", pretty)
        self.assertIn("$50", pretty)
        self.assertIn("`$x^2$`", pretty)
        self.assertIn("• **模块:** 网关  ·  **状态:** OK  ·  **耗时:** 12ms", pretty)
        self.assertIn("• **模块:** 卡片  ·  **状态:** READY  ·  **耗时:** 8ms", pretty)
        # Auto-closes unclosed trailing fence and keeps code verbatim inside fence
        self.assertIn("val = '$x^2$'", pretty)
        self.assertTrue(pretty.rstrip().endswith("```"))

        # Clipped markdown must also auto-close broken fences
        long_code = "说明\n```python\n" + ("print('hello')\n" * 30) + "```"
        clipped = clip_markdown_preserving_fences(long_code, 90)
        fence_lines = [ln for ln in clipped.splitlines() if ln.lstrip().startswith("```")]
        self.assertEqual(len(fence_lines) % 2, 0)

    def test_status_report_and_watch_command_routing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            cfg = BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                allowed_open_ids=["ou_owner"],
                owner_chat_id="oc_1",
                focus_session_id=2,
            )
            cfg.save(cfg_path)
            app = FeishuBridgeApp(config_path=cfg_path)
            replies = []
            chats = []
            patched = []
            app._reply_message = lambda mid, mt, content, fallback_chat_id="": replies.append((mt, content)) or True
            app._send_to_chat = lambda cid, mt, content: chats.append((cid, mt, content)) or True
            app._patch_card = lambda mid, card: patched.append((mid, card)) or True

            s_wait = {
                "short_id": 1,
                "session_key": "iterm:U1",
                "project": "proj-alpha",
                "cwd": "/tmp/alpha",
                "conversation_id": "11111111-1111-1111-1111-111111111111",
                "status": "waiting_approval",
                "approval_hint": "run_command",
            }
            s_run = {
                "short_id": 2,
                "session_key": "iterm:U2",
                "project": "proj-beta",
                "cwd": "/tmp/beta",
                "conversation_id": "22222222-2222-2222-2222-222222222222",
                "status": "running",
            }
            s_idle = {
                "short_id": 3,
                "session_key": "iterm:U3",
                "project": "proj-gamma",
                "cwd": "/tmp/gamma",
                "conversation_id": "33333333-3333-3333-3333-333333333333",
                "status": "idle",
            }

            snaps = {
                s_wait["conversation_id"]: {
                    "turn_count": 3,
                    "turn_no": 3,
                    "intent": "执行数据库迁移",
                    "latest_step": "⚡ 运行命令 `alembic upgrade`",
                    "edited_files": ["db.py"],
                    "outcome": "",
                },
                s_run["conversation_id"]: {
                    "turn_count": 5,
                    "turn_no": 5,
                    "intent": "优化损失函数 $\\alpha + \\beta$",
                    "latest_step": "✏️ 修改 `train.py`",
                    "edited_files": ["train.py"],
                    "outcome": "",
                    "thinking_preview": "正在运行第 4 轮验证",
                },
                s_idle["conversation_id"]: {
                    "turn_count": 2,
                    "turn_no": 2,
                    "intent": "补充 README",
                    "latest_step": "",
                    "edited_files": ["README.md"],
                    "outcome": "已完成文档更新 $\\checkmark$",
                },
            }

            with patch.object(app.sessions, "get_active_sessions", return_value=[s_idle, s_run, s_wait]), patch(
                "bridge_lib.daemon.extract_agent_progress_snapshot",
                side_effect=lambda cid, **kw: snaps.get(cid, {}),
            ):
                app._handle_message_async("ou_owner", "oc_1", "om_rep", "text", "汇报状态")
                self.assertEqual(replies[-1][0], "interactive")
                card = replies[-1][1]
                self.assertIn("AGY 全局进展汇报", card["header"]["title"]["content"])
                dumped = json.dumps(card, ensure_ascii=False)
                # Urgency order: #1 waiting_approval appears before #2 running before #3 idle
                self.assertLess(dumped.index("#1 [proj-alpha]"), dumped.index("#2 [proj-beta]"))
                self.assertLess(dumped.index("#2 [proj-beta]"), dumped.index("#3 [proj-gamma]"))
                self.assertIn("α + β", dumped)
                self.assertIn("train.py", dumped)

                # Voice aliases "汇报进展" and "汇报状况" route to Progress Briefing too
                app._handle_message_async("ou_owner", "oc_1", "om_rep_v1", "text", "汇报进展")
                self.assertIn("AGY 全局进展汇报", replies[-1][1]["header"]["title"]["content"])
                app._handle_message_async("ou_owner", "oc_1", "om_rep_v2", "text", "汇报状况")
                self.assertIn("AGY 全局进展汇报", replies[-1][1]["header"]["title"]["content"])

                # Card button report + patch=1 updates existing message
                app._handle_card_action_async("ou_owner", "oc_1", "om_rep_card", {"cmd": "report", "patch": 1})
                self.assertEqual(patched[-1][0], "om_rep_card")
                self.assertIn("AGY 全局进展汇报", patched[-1][1]["header"]["title"]["content"])

            # /watch off, status, on + card action watch_toggle (all Cockpit cards, 0 extra plain text)
            self.assertTrue(app._watch_enabled)
            app._handle_message_async("ou_owner", "oc_1", "om_w1", "text", "/watch off")
            self.assertFalse(app._watch_enabled)
            self.assertEqual(replies[-1][0], "interactive")
            self.assertIn("关闭", json.dumps(replies[-1][1], ensure_ascii=False))

            app._handle_message_async("ou_owner", "oc_1", "om_w2", "text", "/watch status")
            self.assertEqual(replies[-1][0], "interactive")
            self.assertIn("关闭", json.dumps(replies[-1][1], ensure_ascii=False))

            app._handle_message_async("ou_owner", "oc_1", "om_w3", "text", "/watch on")
            self.assertTrue(app._watch_enabled)
            self.assertEqual(replies[-1][0], "interactive")
            self.assertIn("开启", json.dumps(replies[-1][1], ensure_ascii=False))

            chat_before_toggle = len(chats)
            app._handle_card_action_async("ou_owner", "oc_1", "om_wcard", {"cmd": "watch_toggle", "patch": 1})
            self.assertFalse(app._watch_enabled)
            self.assertEqual(patched[-1][0], "om_wcard")
            self.assertEqual(len(chats), chat_before_toggle)

    def test_focus_live_stream_patch_and_stop_dedup(self) -> None:
        cid = "44444444-5555-6666-7777-888888888888"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            queue_dir = os.path.join(td, "queue")
            logs_dir = os.path.join(td, "brain", cid, ".system_generated", "logs")
            os.makedirs(queue_dir, exist_ok=True)
            os.makedirs(logs_dir, exist_ok=True)
            tp = os.path.join(logs_dir, "transcript.jsonl")

            # Initial baseline turn
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-05T02:00:00Z", "content": "<USER_REQUEST>初始化</USER_REQUEST>"}) + "\n")
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "status": "DONE", "created_at": "2026-12-05T02:00:05Z", "content": "已就绪"}) + "\n")

            cfg = BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                allowed_open_ids=["ou_owner"],
                owner_chat_id="oc_1",
                focus_session_id=1,
            )
            cfg.save(cfg_path)
            app = FeishuBridgeApp(config_path=cfg_path)
            app._watch_enabled = True

            replies = []
            sent_with_id = []
            patched = []
            sent_plain = []
            app._reply_message_with_id = lambda mid, mt, content, fallback_chat_id="": (replies.append((mid, mt, content)) is None, "om_live_1") and (True, "om_live_1")
            app._send_to_chat_with_id = lambda chat_id, mt, content: (sent_with_id.append((chat_id, mt, content)) is None, "om_chat_extra") and (True, "om_chat_extra")
            app._patch_card = lambda mid, card: patched.append((mid, card)) or True
            app._send_to_chat = lambda chat_id, mt, content: sent_plain.append((chat_id, mt, content)) or True

            sess = {
                "short_id": 1,
                "session_key": "iterm:F1",
                "project": "demo-live",
                "cwd": "/tmp/demo-live",
                "tty": "/dev/ttys009",
                "conversation_id": cid,
                "status": "idle",
            }

            orig_extract = extract_agent_progress_snapshot
            with patch.object(app.sessions, "get_session_by_id", return_value=sess), patch(
                "bridge_lib.daemon.send_text_and_enter", return_value=(True, "ok")
            ), patch(
                "bridge_lib.daemon.extract_agent_progress_snapshot",
                side_effect=lambda c, **kw: orig_extract(c, cli_dir=td, desktop_dir="", **kw),
            ), patch(
                "bridge_lib.daemon.resolve_transcript_paths",
                return_value=(tp, ""),
            ):
                # 1. Dispatch plain text to Focus #1 -> emits ONE bottom Cockpit card (id=om_live_1, 0 extra chatter)
                app._handle_message_async("ou_owner", "oc_1", "om_msg1", "text", "验证 $\\alpha^2 + \\beta^2$")
                self.assertEqual(len(replies), 1)
                self.assertEqual(len(sent_with_id), 0)
                self.assertEqual(replies[0][1], "interactive")
                self.assertIn("Focus 实时执行中", replies[0][2]["header"]["title"]["content"])
                self.assertIn("已下发至", json.dumps(replies[0][2], ensure_ascii=False))

                # 2. Append tool step + math progress to transcript & simulate terminal running
                with open(tp, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "USER_INPUT", "step_index": 2, "created_at": "2026-12-05T02:01:00Z", "content": "<USER_REQUEST>验证 $\\alpha^2 + \\beta^2$</USER_REQUEST>"}) + "\n")
                    f.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 3, "status": "RUNNING", "created_at": "2026-12-05T02:01:03Z", "tool_calls": [{"name": "edit_file", "args": {"Path": '"/tmp/demo-live/math.py"'}}], "content": "正在计算 $\\frac{x^2}{2}$"}) + "\n")

                with patch.object(app.sessions, "fetch_live_tail", return_value=(True, "⠋ Running checks (ctrl+c to interrupt)\n")):
                    ok_patch = app._refresh_focus_tracker_once(force_patch=True)
                self.assertTrue(ok_patch)
                self.assertEqual(patched[-1][0], "om_live_1")
                dumped_patch = json.dumps(patched[-1][1], ensure_ascii=False)
                self.assertIn("math.py", dumped_patch)
                self.assertIn("(x²)/2", dumped_patch)
                self.assertIn("终端实时片段", dumped_patch)

                # 2b. Switch om_live_1 manually to `raw` tab -> non-forced Focus tick MUST NOT clobber user's tab!
                with patch.object(app.sessions, "fetch_live_tail", return_value=(True, "raw screen output\n")):
                    app._handle_card_action_async("ou_owner", "oc_1", "om_live_1", {"cmd": "cockpit", "tab": "raw", "sid": 1, "patch": 1})
                self.assertIn("实时终端画面", patched[-1][1]["header"]["title"]["content"])
                with patch.object(app.sessions, "fetch_live_tail", return_value=(True, "⠋ Running checks (ctrl+c to interrupt)\n")):
                    self.assertFalse(app._refresh_focus_tracker_once(force_patch=False))

                # Switch back to `focus` tab so live tracker resumes seamlessly
                with patch.object(app.sessions, "fetch_live_tail", return_value=(True, "⠋ Running checks (ctrl+c to interrupt)\n")):
                    app._handle_card_action_async("ou_owner", "oc_1", "om_live_1", {"cmd": "cockpit", "tab": "focus", "sid": 1, "patch": 1})

                # 3. Terminal hits waiting_approval -> patches card orange with Approve/Deny buttons
                with patch.object(app.sessions, "fetch_live_tail", return_value=(True, "Allow?\n❯ 1. Allow once\n  2. Deny\n")):
                    app._refresh_focus_tracker_once(force_patch=True)
                self.assertEqual(patched[-1][1]["header"]["template"], "orange")
                self.assertIn("Focus 等待审批", patched[-1][1]["header"]["title"]["content"])

                # 4. Stop hook arrives -> patches om_live_1 in place as finalized AND emits NO duplicate stop card
                with open(tp, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 4, "status": "DONE", "created_at": "2026-12-05T02:01:09Z", "content": "公式 $\\alpha^2 + \\beta^2$ 验证完成"}) + "\n")
                stop_file = os.path.join(queue_dir, "stop_001.json")
                with open(stop_file, "w", encoding="utf-8") as f:
                    json.dump({"conversation_id": cid, "reason": "NO_TOOL_CALL", "end_step_index": 4}, f)

                stop_payload = {
                    "session": dict(sess, status="idle", hook_updated_at=int(time.time())),
                    "conversation_id": cid,
                    "reason": "NO_TOOL_CALL",
                    "end_step_index": 4,
                    "is_error": False,
                    "intent": "验证 $\\alpha^2 + \\beta^2$",
                    "actions_summary": "1 edit",
                    "outcome": "公式 $\\alpha^2 + \\beta^2$ 验证完成",
                }
                count_before = len(sent_plain)
                with patch("bridge_lib.daemon.QUEUE_DIR", queue_dir), patch.object(
                    app.sessions, "ingest_stop_hook_event", return_value=stop_payload
                ), patch.object(
                    app.sessions, "fetch_live_tail", return_value=(True, "Done.\n> \n")
                ):
                    app._drain_stop_queue()
                self.assertEqual(patched[-1][0], "om_live_1")
                self.assertIn("Focus 执行完成", patched[-1][1]["header"]["title"]["content"])
                # Deduplicated: no separate build_stop_done_card pushed via _send_to_chat
                self.assertEqual(len(sent_plain), count_before)

    def test_away_mode_multi_agent_batch_summary_and_watchdog_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            queue_dir = os.path.join(td, "queue")
            os.makedirs(queue_dir, exist_ok=True)
            cfg = BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                allowed_open_ids=["ou_owner"],
                owner_chat_id="oc_1",
            )
            cfg.save(cfg_path)
            app = FeishuBridgeApp(config_path=cfg_path)
            app._set_away_mode_active(True)
            app._away_enabled_at = time.time() - 120.0

            sent = []
            app._send_to_chat = lambda cid, mt, content: sent.append((cid, mt, content)) or True
            app._patch_card = lambda mid, card: True

            s1 = {
                "short_id": 1,
                "session_key": "iterm:A1",
                "project": "repo-one",
                "cwd": "/tmp/one",
                "conversation_id": "aaaa1111-1111-1111-1111-111111111111",
                "status": "idle",
                "hook_updated_at": int(time.time()),
            }
            s2_running = {
                "short_id": 2,
                "session_key": "iterm:A2",
                "project": "repo-two",
                "cwd": "/tmp/two",
                "conversation_id": "bbbb2222-2222-2222-2222-222222222222",
                "status": "running",
                "hook_updated_at": 0,
            }
            stop_s1 = {
                "session": s1,
                "conversation_id": s1["conversation_id"],
                "reason": "NO_TOOL_CALL",
                "end_step_index": 2,
                "is_error": False,
                "intent": "完成后端接口",
                "actions_summary": "2 edits",
                "outcome": "后端 46/46 测试通过",
            }
            with open(os.path.join(queue_dir, "stop_1.json"), "w", encoding="utf-8") as f:
                json.dump({"conversation_id": s1["conversation_id"]}, f)

            # While #2 is still running, #1 finishing MUST NOT flush Away summary yet
            with patch("bridge_lib.daemon.QUEUE_DIR", queue_dir), patch.object(
                app.sessions, "ingest_stop_hook_event", return_value=stop_s1
            ), patch.object(
                app.sessions, "scan_and_refresh", return_value=([s1, s2_running], [])
            ), patch(
                "bridge_lib.daemon.extract_agent_progress_snapshot",
                return_value={"turn_no": 1, "intent": "完成后端接口", "edited_files": ["api.py"], "outcome": "通过"},
            ):
                app._drain_stop_queue()

            away_cards = [c for (_, mt, c) in sent if mt == "interactive" and "离开模式总汇报" in c.get("header", {}).get("title", {}).get("content", "")]
            self.assertEqual(len(away_cards), 0)

            # Next, watchdog sees #2 transition running -> idle without a recent hook -> records #2 and flushes ONCE
            app._prev_agent_states["iterm:A2"] = "running"
            s2_idle = dict(s2_running, status="idle", last_summary="前端构建成功")
            # Simulate watchdog transition block logic deterministically
            app._record_away_completion(s2_idle, stop_info=None)
            flushed = app._maybe_flush_away_summary([s1, s2_idle])
            self.assertTrue(flushed)

            away_cards = [c for (_, mt, c) in sent if mt == "interactive" and "离开模式总汇报" in c.get("header", {}).get("title", {}).get("content", "")]
            self.assertEqual(len(away_cards), 1)
            dumped = json.dumps(away_cards[0], ensure_ascii=False)
            self.assertIn("2 个 Agent 全部完成", dumped)
            self.assertIn("#1 [repo-one]", dumped)
            self.assertIn("#2 [repo-two]", dumped)
            # Subsequent flush call with empty batch does not duplicate
            self.assertFalse(app._maybe_flush_away_summary([s1, s2_idle]))

    def test_running_state_detection_transcript_and_box_borders(self) -> None:
        # 1. TUI screen with spinner above tall Ink box borders & multi-line footer MUST classify as running
        tall_tail = (
            "│ ⠋ Executing verification script (12s · esc to interrupt)\n"
            + "\n".join(f"│ line {i}" for i in range(6))
            + "\n╰──────────────────────────────────────╯\n"
            + "│ >  Type your message...             │\n"
            + "╰──────────────────────────────────────╯\n"
            + "agy-dashboard | Gemini 3 | Ctx: 22%\n"
            + "Quota[auto: 95%]\n"
            + "shift+tab to cycle · ctrl+o to expand · ? for shortcuts\n"
        )
        st_cls, _, _ = _classify_screen_state(tall_tail, None)
        self.assertEqual(st_cls, "running")

        # 2. Transcript probe catches running turn when PLANNER_RESPONSE has tool_calls & status="DONE"
        cid = "55555555-6666-7777-8888-999999999999"
        with tempfile.TemporaryDirectory() as td:
            logs_dir = os.path.join(td, "brain", cid, ".system_generated", "logs")
            os.makedirs(logs_dir, exist_ok=True)
            tp = os.path.join(logs_dir, "transcript.jsonl")

            # Model emitted tool_calls (status="DONE") and tool hasn't finished yet -> running!
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "USER_INPUT", "step_index": 0, "content": "<USER_REQUEST>run</USER_REQUEST>"}) + "\n")
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "step_index": 1,
                    "status": "DONE",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "sleep 10"}}],
                }) + "\n")
            is_run, is_err, hint = _probe_transcript_activity(cid, hook_updated_at=0, cli_dir=td)
            self.assertTrue(is_run)
            self.assertFalse(is_err)
            self.assertIn("run_command", hint)

            # Once final non-tool assistant reply arrives -> idle!
            with open(tp, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 2, "status": "DONE", "content": "全部完成。"}) + "\n")
            is_run2, is_err2, _ = _probe_transcript_activity(cid, hook_updated_at=0, cli_dir=td)
            self.assertFalse(is_run2)
            self.assertFalse(is_err2)

            # Canceled turn -> NOT running!
            with open(tp, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "USER_INPUT", "step_index": 3, "content": "<USER_REQUEST>abort</USER_REQUEST>"}) + "\n")
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 4, "status": "CANCELED", "content": ""}) + "\n")
            is_run3, _, _ = _probe_transcript_activity(cid, hook_updated_at=0, cli_dir=td)
            self.assertFalse(is_run3)

            # SessionManager.mark_dispatched + refresh_session_live corroborates running state
            sess_dir = os.path.join(td, "sessions")
            reg_path = os.path.join(sess_dir, "registry.json")
            os.makedirs(sess_dir, exist_ok=True)
            with patch("bridge_lib.session_manager.SESSIONS_DIR", sess_dir), patch(
                "bridge_lib.session_manager.REGISTRY_PATH", reg_path
            ):
                mgr = SessionManager(stable_sec=15)
                mgr._cli_dir = td
                with mgr._lock:
                    mgr._sessions[1] = {
                        "short_id": 1,
                        "session_key": "iterm:M1",
                        "project": "demo",
                        "cwd": td,
                        "tty": "/dev/ttys001",
                        "conversation_id": cid,
                        "status": "idle",
                        "active": True,
                        "hook_updated_at": 0,
                    }
                mgr.mark_dispatched(1)
                with patch.object(mgr, "fetch_live_tail", return_value=(True, "│ > \n")):
                    live = mgr.refresh_session_live(1)
                assert live is not None
                self.assertEqual(live["status"], "running")

                # Also verify scan_and_refresh catches active transcript turn even after Stop-hook clear of dispatch grace
                mgr.ingest_stop_hook_event({"conversation_id": cid, "reason": "NO_TOOL_CALL"})
                with open(tp, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "USER_INPUT", "step_index": 5, "content": "<USER_REQUEST>step</USER_REQUEST>"}) + "\n")
                    f.write(json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "step_index": 6,
                        "status": "DONE",
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
                    }) + "\n")
                # Force hook_updated_at = 0 so transcript mtime is newer than last Stop hook
                with mgr._lock:
                    mgr._sessions[1]["hook_updated_at"] = 0
                procs = [{"pid": 9001, "ppid": 1, "tty": "/dev/ttys001", "etime": "00:30", "stat": "S+", "command": "agy", "cwd": td, "conversation_id": cid}]
                iterm_sess = ([{"unique_id": "M1", "tty": "/dev/ttys001", "name": "agy"}], "M1")
                with patch("bridge_lib.session_manager.discover_agy_processes", return_value=procs), patch(
                    "bridge_lib.session_manager.list_tmux_panes", return_value=[]
                ), patch(
                    "bridge_lib.session_manager.list_iterm_sessions", return_value=iterm_sess
                ), patch.object(
                    mgr, "fetch_live_tail", return_value=(True, "│ > \n")
                ):
                    active_list, _ = mgr.scan_and_refresh(fetch_tails=True)
                self.assertEqual(len(active_list), 1)
                self.assertEqual(active_list[0]["status"], "running")

    def test_cockpit_card_all_tabs_and_single_living_card_actions(self) -> None:
        s1 = {
            "short_id": 1,
            "session_key": "iterm:C1",
            "project": "alpha",
            "cwd": "/tmp/alpha",
            "tty": "/dev/ttys001",
            "conversation_id": "11111111-1111-1111-1111-111111111111",
            "status": "running",
        }
        s2 = {
            "short_id": 2,
            "session_key": "iterm:C2",
            "project": "beta",
            "cwd": "/tmp/beta",
            "tty": "/dev/ttys002",
            "conversation_id": "22222222-2222-2222-2222-222222222222",
            "status": "waiting_approval",
            "approval_hint": "run_command",
        }
        global_ops = {
            "away_mode": {"enabled": True, "active_duration_sec": 125, "checklist": {"overall": "ok", "checks": []}},
            "remote_control": {"running": True, "cloud_connected": True, "pid": 321, "instance_name": "mac"},
        }
        conv_view = {
            "conversation_id": s1["conversation_id"],
            "turn_count": 2,
            "window_start": 0,
            "window_end": 2,
            "page_size": 5,
            "window_turns": [
                {"turn_no": 1, "time_label": "10:00", "mini_label": "第一步", "status": "done", "tool_count": 1},
                {"turn_no": 2, "time_label": "10:05", "mini_label": "第二步", "status": "running", "tool_count": 1},
            ],
            "selected_turn": {
                "turn_no": 2,
                "time_label": "10:05",
                "status": "running",
                "user_prompt": "检查测试",
                "steps": [],
                "edited_files": ["app.py"],
                "assistant_reply": "正在执行",
                "thinking_preview": "",
                "error_text": "",
                "tool_count": 1,
            },
        }
        for tab in ("live", "global", "focus", "ctx", "raw", "ops"):
            c = build_cockpit_card(
                tab=tab,
                sessions=[s1, s2],
                focus_id=1,
                selected_session=s1,
                global_ops=global_ops,
                watch_enabled=True,
                feedback="测试反馈",
                focus_progress={"turn_no": 2, "turn_count": 2, "reply_full": "输出结果 $x^2$", "tool_count": 1, "steps": []},
                tail_text="tail output",
                conv_view=conv_view,
                reports=[dict(s2, turn_no=1, turn_count=1, intent="迁移"), dict(s1, turn_no=2, turn_count=2, intent="单测")],
            )
            dumped = json.dumps(c, ensure_ascii=False)
            self.assertIn("离开:**开启**", dumped)
            self.assertIn("Remote:**在线**", dumped)
            self.assertIn("跨实例提醒", dumped)
            self.assertIn("操作反馈", dumped)
            self.assertIn('"remote_stop"', dumped)

        # Also verify every tab with stopped On-Demand Remote & empty sessions renders calm standby + 🔗 连接 Remote
        for tab in ("live", "global", "focus", "ctx", "raw", "ops"):
            c_empty = build_cockpit_card(
                tab=tab,
                sessions=[],
                focus_id=None,
                selected_session=None,
                global_ops={"away_mode": {"enabled": False}, "remote_control": {"running": False, "status": "stopped"}},
            )
            dumped_e = json.dumps(c_empty, ensure_ascii=False)
            self.assertIn('"remote_connect"', dumped_e)
            self.assertNotIn("Remote:**断连**", dumped_e)

        # Verify Single Living Card button clicks NEVER emit extra plain text messages
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            cfg = BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                allowed_open_ids=["ou_owner"],
                owner_chat_id="oc_1",
                focus_session_id=1,
            )
            cfg.save(cfg_path)
            app = FeishuBridgeApp(config_path=cfg_path)
            patched = []
            chats = []
            replies = []
            app._patch_card = lambda mid, card: patched.append((mid, card)) or True
            app._send_to_chat = lambda cid, mt, content: chats.append((cid, mt, content)) or True
            app._reply_message_with_id = lambda mid, mt, content, fallback_chat_id="": (replies.append((mid, mt, content)) is None, "om_rep") and (True, "om_rep")

            with patch.object(app.sessions, "list_cached_active_sessions", return_value=[s1, s2]), patch.object(
                app.sessions, "get_active_sessions", return_value=[s1, s2]
            ), patch.object(
                app.sessions, "get_session_by_id", side_effect=lambda sid, **kw: s2 if int(sid) == 2 else s1
            ), patch.object(
                app.sessions, "refresh_session_live", side_effect=lambda sid: s2 if int(sid) == 2 else s1
            ), patch.object(
                app.sessions, "fetch_live_tail", return_value=(True, "live screen\n")
            ), patch(
                "bridge_lib.daemon.load_conversation_view", return_value=conv_view
            ), patch(
                "bridge_lib.daemon.away_mode_command",
                return_value={"ok": True, "fallback": False, "message": "已开启离开模式", "away_mode": {"enabled": True, "active_duration_sec": 1, "checklist": {"overall": "ok", "checks": []}, "stats": {}}},
            ), patch(
                "bridge_lib.daemon.send_approve", return_value=(True, "Enter")
            ), patch(
                "bridge_lib.daemon.send_reject", return_value=(True, "Esc")
            ), patch(
                "bridge_lib.daemon.send_interrupt", return_value=(True, "Esc")
            ), patch(
                "bridge_lib.daemon.connect_remote_control",
                return_value={"ok": True, "fallback": False, "message": "🟢 Remote 已连接", "remote_control": {"running": True, "cloud_connected": True, "status": "running", "portal_url": "https://antigravity.google.com/remote"}},
            ), patch(
                "bridge_lib.daemon.stop_remote_control",
                return_value={"ok": True, "fallback": False, "message": "🔌 已断开并停止 Remote Control", "remote_control": {"running": False, "status": "stopped", "cloud_connected": None}},
            ):
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "cockpit", "tab": "global", "sid": 1, "patch": 1})
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "use", "sid": 2, "patch": 1})
                self.assertEqual(app._get_focus_id("ou_owner"), 2)
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "away_enter", "patch": 1})
                self.assertTrue(app._away_mode_active)
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "watch_toggle", "patch": 1})
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "ok", "sid": 2, "patch": 1})
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "no", "sid": 2, "patch": 1})
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "stop", "sid": 1, "patch": 1})
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "remote_connect", "patch": 1})
                self.assertIn("打开网页端", json.dumps(patched[-1][1], ensure_ascii=False))
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "remote_stop", "patch": 1})
                self.assertIn('"remote_connect"', json.dumps(patched[-1][1], ensure_ascii=False))
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "cockpit", "tab": "ctx", "sid": 1, "patch": 1})
                app._handle_card_action_async("ou_owner", "oc_1", "om_cockpit", {"cmd": "cockpit", "tab": "raw", "sid": 1, "patch": 1})

            # 1+1+1+1+1+1+1+1 + 2 (prep+done for remote_connect) + 1 (remote_stop) + 2 = 12 patches, 0 new messages
            self.assertEqual(len(patched), 12)
            self.assertTrue(all(mid == "om_cockpit" for (mid, _) in patched))
            self.assertEqual(len(chats), 0)
            self.assertEqual(len(replies), 0)

    def test_survey_banner_transient_retry_and_trivial_turn_summaries(self) -> None:
        # 1. Running spinner hidden behind /feedback banner + Tip MUST classify as running with non-banner snippet
        survey_tail = (
            "│ ⢿ 4/7 steps · Running local verification tests...\n"
            + "│ How's the CLI experience so far? Help us improve:\n"
            + "│ [1] Good  [2] Fine  [3] Bad  [0] Skip\n"
            + "│ Tip: Use /feedback anytime\n"
            + "╰──────────────────────────────────────╯\n"
            + "│ >  Type your message...\n"
            + "╰──────────────────────────────────────╯\n"
            + "demo-service | Gemini 3 | Ctx: 18%\n"
        )
        st, snip, _ = _classify_screen_state(survey_tail, None)
        self.assertEqual(st, "running")
        self.assertIn("Running local verification tests", snip)
        self.assertNotIn("CLI experience", snip)

        # 2. Transient ERROR_MESSAGE followed by PLANNER_RESPONSE recovers cleanly in probe & snapshot
        with tempfile.TemporaryDirectory() as td:
            cid_rec = "66666666-1111-2222-3333-444444444444"
            logs1 = os.path.join(td, "brain", cid_rec, ".system_generated", "logs")
            os.makedirs(logs1, exist_ok=True)
            tp1 = os.path.join(logs1, "transcript.jsonl")
            with open(tp1, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-05T03:00:00Z", "content": "<USER_REQUEST>修复 main.tex 与 fig1 排版</USER_REQUEST>"}) + "\n")
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "status": "DONE", "created_at": "2026-12-05T03:00:10Z", "content": "准备好了，等待确认。"}) + "\n")
                f.write(json.dumps({"type": "USER_INPUT", "step_index": 2, "created_at": "2026-12-05T03:01:00Z", "content": "<USER_REQUEST>可以</USER_REQUEST>"}) + "\n")
                f.write(json.dumps({"type": "ERROR_MESSAGE", "step_index": 3, "content": "API error (attempt 1): stream idle timeout"}) + "\n")
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "step_index": 4,
                    "status": "DONE",
                    "created_at": "2026-12-05T03:01:20Z",
                    "tool_calls": [{"name": "edit_file", "args": {"Path": '"/tmp/main.tex"'}}],
                }) + "\n")

            is_run, is_err, _ = _probe_transcript_activity(cid_rec, hook_updated_at=0, cli_dir=td)
            self.assertTrue(is_run)
            self.assertFalse(is_err)

            with open(tp1, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 5, "status": "DONE", "created_at": "2026-12-05T03:01:40Z", "content": "已完成 main.tex 修改，排版对齐通过。"}) + "\n")
            snap = extract_agent_progress_snapshot(cid_rec, is_running=False, cli_dir=td, desktop_dir="")
            self.assertIn("修复 main.tex 与 fig1 排版", snap["intent"])
            self.assertIn("确认：可以", snap["intent"])
            self.assertEqual(snap["error_text"], "")
            self.assertIn("main.tex", snap["brief_summary"])
            self.assertIn("已恢复", "\n".join(s["text"] for s in snap["steps"]))

            # 3. Trailing empty `exit` CLI turn falls back cleanly to prior substantive turn
            cid_exit = "77777777-1111-2222-3333-444444444444"
            logs2 = os.path.join(td, "brain", cid_exit, ".system_generated", "logs")
            os.makedirs(logs2, exist_ok=True)
            tp2 = os.path.join(logs2, "transcript.jsonl")
            with open(tp2, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-05T04:00:00Z", "content": "<USER_REQUEST>完成架构拆分并跑全量测试</USER_REQUEST>"}) + "\n")
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "status": "DONE", "created_at": "2026-12-05T04:00:30Z", "content": "已拆分模块并全部通过。"}) + "\n")
                f.write(json.dumps({"type": "USER_INPUT", "step_index": 2, "created_at": "2026-12-05T04:01:00Z", "content": "<USER_REQUEST>exit</USER_REQUEST>"}) + "\n")
            snap_exit = extract_agent_progress_snapshot(cid_exit, is_running=False, cli_dir=td, desktop_dir="")
            self.assertEqual(snap_exit["turn_count"], 2)
            self.assertEqual(snap_exit["turn_no"], 1)
            self.assertIn("完成架构拆分", snap_exit["intent"])
            self.assertIn("已拆分模块", snap_exit["outcome"])

            conv_view = load_conversation_view(cid_rec, is_session_running=False, cli_dir=td, desktop_dir="")
            assert conv_view is not None
            self.assertIn("已完成 main.tex 修改", conv_view["selected_turn"]["brief_summary"])

    def test_focus_auto_attach_and_12_agent_briefing_navigation(self) -> None:
        # 1. 12-agent Progress Briefing renders #9..#12 and click-into detail shows summary + back button
        sessions12 = [
            {
                "short_id": i,
                "session_key": f"iterm:S{i}",
                "project": f"proj-{i}",
                "cwd": f"/tmp/p{i}",
                "status": "running" if i == 9 else "idle",
                "conversation_id": f"{i:08d}-1111-2222-3333-444444444444",
                "turn_no": i,
                "turn_count": i,
                "intent": f"任务 #{i}",
                "brief_summary": f"总结 #{i}",
            }
            for i in range(1, 13)
        ]
        g_card = build_cockpit_card(
            tab="global",
            sessions=sessions12,
            focus_id=3,
            reports=sessions12,
            global_ops={"away_mode": {"enabled": False}, "remote_control": {"running": False, "status": "stopped"}},
        )
        dumped_g = json.dumps(g_card, ensure_ascii=False)
        self.assertIn("#9 [proj-9]", dumped_g)
        self.assertIn("#12 [proj-12]", dumped_g)
        self.assertIn("📋 详情总结", dumped_g)
        self.assertIn("🛡️ 离开/远程", dumped_g)

        ops_card = build_cockpit_card(
            tab="ops",
            sessions=sessions12[:1],
            focus_id=1,
            global_ops={"away_mode": {"enabled": False}, "remote_control": {"running": False, "status": "stopped"}},
        )
        dumped_ops = json.dumps(ops_card, ensure_ascii=False)
        self.assertIn("🔍 检查防休眠", dumped_ops)
        self.assertIn("📊 汇报进展", dumped_ops)

        ctx_card = build_cockpit_card(
            tab="ctx",
            sessions=sessions12[:1],
            focus_id=1,
            conv_view={
                "conversation_id": sessions12[0]["conversation_id"],
                "turn_count": 1,
                "window_start": 0,
                "window_end": 1,
                "page_size": 5,
                "window_turns": [{"turn_no": 1, "time_label": "10:00", "mini_label": "任务", "status": "done", "tool_count": 1}],
                "selected_turn": {
                    "turn_no": 1,
                    "time_label": "10:00",
                    "status": "done",
                    "user_prompt": "检查全部测试",
                    "brief_summary": "✅ 结果：全部测试通过。",
                    "steps": [],
                    "edited_files": [],
                    "assistant_reply": "ok",
                    "thinking_preview": "",
                    "error_text": "",
                    "tool_count": 1,
                },
            },
            global_ops={"away_mode": {"enabled": False}, "remote_control": {"running": False, "status": "stopped"}},
        )
        dumped_ctx = json.dumps(ctx_card, ensure_ascii=False)
        self.assertIn("本轮简要总结", dumped_ctx)
        self.assertIn("⬅️ 返回汇报", dumped_ctx)

        # 2. Viewing running session in Focus auto-attaches tracker; settled_done respects baseline_turns
        cid = "88888888-1111-2222-3333-444444444444"
        with tempfile.TemporaryDirectory() as td:
            logs_dir = os.path.join(td, "brain", cid, ".system_generated", "logs")
            os.makedirs(logs_dir, exist_ok=True)
            tp = os.path.join(logs_dir, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-05T05:00:00Z", "content": "<USER_REQUEST>旧轮次</USER_REQUEST>"}) + "\n")
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "status": "DONE", "created_at": "2026-12-05T05:00:05Z", "content": "旧回复"}) + "\n")

            cfg_path = os.path.join(td, "config.json")
            BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                allowed_open_ids=["ou_owner"],
                owner_chat_id="oc_1",
                focus_session_id=7,
            ).save(cfg_path)
            app = FeishuBridgeApp(config_path=cfg_path)
            patched = []
            app._patch_card = lambda mid, card: patched.append((mid, card)) or True
            app._send_to_chat_with_id = lambda chat_id, mt, content: (True, "om_c1")
            app._reply_message_with_id = lambda mid, mt, content, fallback_chat_id="": (True, "om_r1")

            run_sess = {
                "short_id": 7,
                "session_key": "iterm:R7",
                "project": "demo-service",
                "cwd": "/tmp/demo-service",
                "tty": "/dev/ttys007",
                "conversation_id": cid,
                "status": "running",
            }
            orig_extract = extract_agent_progress_snapshot
            with patch.object(app.sessions, "get_active_sessions", return_value=[run_sess]), patch.object(
                app.sessions, "list_cached_active_sessions", return_value=[run_sess]
            ), patch.object(
                app.sessions, "get_session_by_id", return_value=run_sess
            ), patch.object(
                app.sessions, "refresh_session_live", return_value=run_sess
            ), patch.object(
                app.sessions, "fetch_live_tail", return_value=(True, "⢿ Running step 4/7\n")
            ), patch(
                "bridge_lib.daemon.extract_agent_progress_snapshot",
                side_effect=lambda c, **kw: orig_extract(c, cli_dir=td, desktop_dir="", **kw),
            ), patch(
                "bridge_lib.daemon.resolve_transcript_paths",
                return_value=(tp, ""),
            ):
                app._handle_card_action_async("ou_owner", "oc_1", "om_live7", {"cmd": "cockpit", "tab": "focus", "sid": 7, "patch": 1})
                self.assertIsNotNone(app._focus_tracker)
                self.assertEqual(app._focus_tracker["short_id"], 7)
                self.assertTrue(app._focus_tracker["attached_running"])
                self.assertFalse(app._focus_tracker["finalized"])

                # Toggling watch OFF immediately finalizes tracker; toggling ON re-attaches
                app._handle_card_action_async("ou_owner", "oc_1", "om_live7", {"cmd": "watch_toggle", "patch": 1})
                self.assertFalse(app._watch_enabled)
                self.assertTrue(app._focus_tracker["finalized"])
                app._handle_card_action_async("ou_owner", "oc_1", "om_live7", {"cmd": "watch_toggle", "patch": 1})
                self.assertTrue(app._watch_enabled)
                self.assertFalse(app._focus_tracker["finalized"])

                # Dispatched new prompt (attached_running=False, baseline_turns=1) MUST NOT finalize on Turn 1 old reply
                app._start_focus_stream(run_sess, "新指令", "oc_1", open_id="ou_owner", card_msg_id="om_live7", attached_running=False)
                app._focus_tracker["started_at"] = time.time() - 30.0
                app._focus_tracker["idle_ticks"] = 5
                idle_sess = dict(run_sess, status="idle")
                with patch.object(app.sessions, "get_session_by_id", return_value=idle_sess), patch.object(
                    app.sessions, "fetch_live_tail", return_value=(True, "> \n")
                ):
                    app._refresh_focus_tracker_once(force_patch=False)
                self.assertFalse(app._focus_tracker["finalized"])
                self.assertEqual(app._focus_tracker["idle_ticks"], 0)

    def test_global_live_monitor_periodic_and_full_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                allowed_open_ids=["ou_owner"],
                owner_chat_id="oc_1",
                focus_session_id=1,
            ).save(cfg_path)
            app = FeishuBridgeApp(config_path=cfg_path)
            patched = []
            chats = []
            replies = []
            app._patch_card = lambda mid, card: patched.append((mid, card)) or True
            app._send_to_chat_with_id = lambda cid, mt, content: (chats.append((cid, mt, content)) is None, f"om_chat_{len(chats)}") and (True, f"om_chat_{len(chats)}")
            app._reply_message_with_id = lambda mid, mt, content, fallback_chat_id="": (replies.append((mid, mt, content)) is None, f"om_rep_{len(replies)}") and (True, f"om_rep_{len(replies)}")

            s_idle1 = {
                "short_id": 1,
                "session_key": "iterm:L1",
                "project": "paper-tex",
                "cwd": "/tmp/paper",
                "tty": "/dev/ttys001",
                "conversation_id": "1111aaaa-1111-1111-1111-111111111111",
                "status": "idle",
            }
            s_run3 = {
                "short_id": 3,
                "session_key": "iterm:L3",
                "project": "trainer-gpu",
                "cwd": "/tmp/trainer",
                "tty": "/dev/ttys003",
                "conversation_id": "3333cccc-3333-3333-3333-333333333333",
                "status": "running",
                "screen_snippet": "⠧ Step 12/40",
            }
            s_run7 = {
                "short_id": 7,
                "session_key": "iterm:L7",
                "project": "eval-suite",
                "cwd": "/tmp/eval",
                "tty": "/dev/ttys007",
                "conversation_id": "7777eeee-7777-7777-7777-777777777777",
                "status": "running",
                "screen_snippet": "⠋ Running benchmark",
            }
            snaps = {
                s_idle1["conversation_id"]: {
                    "turn_count": 2,
                    "turn_no": 2,
                    "turn_status": "done",
                    "tool_count": 1,
                    "intent": "生成实验图表",
                    "outcome": "图表已输出至 fig1.pdf",
                },
                s_run3["conversation_id"]: {
                    "turn_count": 4,
                    "turn_no": 4,
                    "turn_status": "running",
                    "tool_count": 3,
                    "intent": "训练消融实验",
                    "latest_step": "⚡ 运行命令 `python train.py`",
                    "outcome": "",
                },
                s_run7["conversation_id"]: {
                    "turn_count": 3,
                    "turn_no": 3,
                    "turn_status": "running",
                    "tool_count": 2,
                    "intent": "跑全量评估",
                    "latest_step": "🔍 读取 `metrics.py`",
                    "outcome": "",
                },
            }

            with patch.object(app.sessions, "get_active_sessions", return_value=[s_idle1, s_run3, s_run7]), patch(
                "bridge_lib.daemon.extract_agent_progress_snapshot",
                side_effect=lambda cid, **kw: dict(snaps.get(cid, {})),
            ):
                # 1. User says "实时" -> Global Live monitors BOTH running #3 & #7 simultaneously while #1 stays in idle footer
                app._handle_message_async("ou_owner", "oc_1", "om_u1", "text", "实时")
                self.assertEqual(len(replies), 1)
                card1 = replies[-1][2]
                dumped1 = json.dumps(card1, ensure_ascii=False)
                self.assertIn("全局实时监控", card1["header"]["title"]["content"])
                self.assertIn("#3 [trainer-gpu]", dumped1)
                self.assertIn("#7 [eval-suite]", dumped1)
                self.assertIn("空闲待命 (1 个 · 未计入实时播报)", dumped1)
                self.assertNotIn("图表已输出至 fig1.pdf", dumped1)

                # Advance #3 & #7 steps -> in-place global live refresh patches BOTH running CLIs!
                snaps[s_run3["conversation_id"]]["tool_count"] = 4
                snaps[s_run3["conversation_id"]]["latest_step"] = "✏️ 修改 `loss.py`"
                snaps[s_run7["conversation_id"]]["tool_count"] = 3
                snaps[s_run7["conversation_id"]]["latest_step"] = "✅ 测试 18/18 通过"
                with app._live_global_lock:
                    app._live_global_last_scan_at = 0.0
                    app._live_global_last_patch_at = 0.0
                self.assertTrue(app._refresh_global_live_once(force_patch=False))
                self.assertEqual(patched[-1][0], "om_rep_1")
                dumped_patch = json.dumps(patched[-1][1], ensure_ascii=False)
                self.assertIn("loss.py", dumped_patch)
                self.assertIn("18/18", dumped_patch)

            # 2. When #3 & #7 transition running -> idle while watching, Global Live briefly flags them with ✅
            s_done3 = dict(s_run3, status="idle", screen_snippet="")
            s_done7 = dict(s_run7, status="idle", screen_snippet="")
            snaps[s_done3["conversation_id"]]["turn_status"] = "done"
            snaps[s_done3["conversation_id"]]["outcome"] = "消融收敛，Acc=92.4%"
            snaps[s_done7["conversation_id"]]["turn_status"] = "done"
            snaps[s_done7["conversation_id"]]["outcome"] = "18/18 评估全通过"

            with patch.object(app.sessions, "get_active_sessions", return_value=[s_idle1, s_done3, s_done7]), patch(
                "bridge_lib.daemon.extract_agent_progress_snapshot",
                side_effect=lambda cid, **kw: dict(snaps.get(cid, {})),
            ):
                with app._live_global_lock:
                    app._live_global_last_scan_at = 0.0
                    app._live_global_last_patch_at = 0.0
                self.assertTrue(app._refresh_global_live_once(force_patch=False))
                dumped_fin = json.dumps(patched[-1][1], ensure_ascii=False)
                self.assertIn("刚刚完成", dumped_fin)
                self.assertIn("Acc=92.4%", dumped_fin)

                # 3. `汇报` ALWAYS unconditionally reports ALL active CLIs (#1, #3, #7) — zero folding, every click reports every CLI
                app._handle_message_async("ou_owner", "oc_1", "om_u2", "text", "汇报")
                dumped_rep1 = json.dumps(replies[-1][2], ensure_ascii=False)
                self.assertIn("图表已输出至 fig1.pdf", dumped_rep1)
                self.assertIn("Acc=92.4%", dumped_rep1)
                self.assertIn("18/18 评估全通过", dumped_rep1)
                self.assertNotIn("已停且已汇报", dumped_rep1)
                self.assertNotIn("folded_reps", dumped_rep1)

                # Repeating `汇报` immediately still reports all 3 unconditionally
                app._handle_message_async("ou_owner", "oc_1", "om_u3", "text", "汇报")
                dumped_rep2 = json.dumps(replies[-1][2], ensure_ascii=False)
                self.assertIn("图表已输出至 fig1.pdf", dumped_rep2)
                self.assertIn("Acc=92.4%", dumped_rep2)
                self.assertIn("18/18 评估全通过", dumped_rep2)

                # Refreshing report tab via button also reports all 3
                app._handle_card_action_async("ou_owner", "oc_1", "om_rep_3", {"cmd": "cockpit", "tab": "global", "patch": 1})
                dumped_all = json.dumps(patched[-1][1], ensure_ascii=False)
                self.assertIn("图表已输出至 fig1.pdf", dumped_all)
                self.assertIn("Acc=92.4%", dumped_all)
                self.assertIn("18/18 评估全通过", dumped_all)

                # 4. Periodic push (`/live 60s`): silent (0 msgs) when all idle; pushes ONLY when >= 1 CLI is running/waiting!
                app._handle_message_async("ou_owner", "oc_1", "om_u5", "text", "/live 60s")
                self.assertEqual(app._periodic_broadcast_sec, 60)
                chats_before = len(chats)
                app._last_periodic_broadcast_at = time.monotonic() - 120.0
                self.assertFalse(app._maybe_emit_periodic_global_live([s_idle1, s_done3, s_done7]))
                self.assertEqual(len(chats), chats_before)

                app._last_periodic_broadcast_at = time.monotonic() - 120.0
                self.assertTrue(app._maybe_emit_periodic_global_live([s_idle1, s_run3, s_done7]))
                self.assertEqual(len(chats), chats_before + 1)
                dumped_per = json.dumps(chats[-1][2], ensure_ascii=False)
                self.assertIn("定时全局进展汇报", dumped_per)
                self.assertIn("#3 [trainer-gpu]", dumped_per)

                # Button periodic_toggle turns periodic off cleanly
                app._handle_card_action_async("ou_owner", "oc_1", "om_chat_1", {"cmd": "periodic_toggle", "patch": 1})
                self.assertEqual(app._periodic_broadcast_sec, 0)

    def test_card_payload_budget_caps_bytes_and_elements(self) -> None:
        verbose_reports = []
        verbose_sessions = []
        long_code = "```python\n" + ("print('检查上下文过长场景测试')\n" * 45) + "```"
        for i in range(1, 16):
            st = "running" if i <= 11 else "idle"
            s = {
                "short_id": i,
                "session_key": f"iterm:V{i}",
                "project": f"超长项目名称测试_{i}",
                "cwd": f"/Users/devuser/Work/very_long_workspace_segment_number_{i}/subdir",
                "tty": f"/dev/ttys{i:03d}",
                "conversation_id": f"{i:08x}-1111-1111-1111-111111111111",
                "status": st,
                "screen_snippet": f"⠧ 正在执行超长命令第{i}号 " + ("测试输出" * 25),
            }
            verbose_sessions.append(s)
            verbose_reports.append(
                {
                    **s,
                    "turn_count": 20,
                    "turn_no": 20,
                    "tool_count": 12,
                    "intent": f"任务{i}：" + ("优化梯度计算与长文本结构验证" * 5),
                    "latest_step": f"⚡ 执行测试第{i}轮 " + ("参数输出" * 8),
                    "thinking_preview": "正在分析大量候选特征与交叉熵损失变化 " * 4,
                    "outcome": f"已完成任务{i}\n{long_code}",
                    "brief_summary": "完成全链路排查与长响应输出测试 " * 4,
                    "edited_files": [f"file_{i}_a.py", f"file_{i}_b.py", f"file_{i}_c.py", f"file_{i}_d.py"],
                    "live_just_finished": (i == 12),
                }
            )

        for card in (
            build_cockpit_card(
                tab="global",
                sessions=verbose_sessions,
                focus_id=1,
                reports=verbose_reports,
            ),
            build_cockpit_card(
                tab="live",
                sessions=verbose_sessions,
                focus_id=1,
                reports=verbose_reports,
            ),
            build_status_report_card(verbose_reports, focus_id=1, away_enabled=False),
        ):
            raw = json.dumps(card, ensure_ascii=False)
            self.assertLessEqual(len(raw.encode("utf-8")), 26000)
            self.assertLessEqual(len(card["elements"]), 44)
            # Every markdown block keeps balanced fenced code blocks
            for el in card["elements"]:
                if el.get("tag") == "markdown":
                    fences = [ln for ln in str(el.get("content") or "").splitlines() if ln.lstrip().startswith("```")]
                    self.assertEqual(len(fences) % 2, 0)
            # Footer note & header intact
            self.assertEqual(card["elements"][-1]["tag"], "note")
            self.assertIn("title", card["header"])

    def test_terminal_ctl_max_chars_and_bounded_send_locks(self) -> None:
        import bridge_lib.terminal_ctl as tctl

        seen_cmds = []

        def fake_run_cmd(argv, timeout=5.0):
            seen_cmds.append(list(argv))
            if len(argv) >= 5 and argv[3:] == ["2345", "UID1", "UID2"]:
                return 0, "UID1\x1eline a\n\x1dUID2\x1eline b\n", ""
            if len(argv) >= 5 and argv[3:] == ["UID1", "3456"]:
                return 0, "FOUND\x1esingle tail\n", ""
            return 0, "", ""

        with patch.object(tctl, "_iterm_running", return_value=True), patch.object(tctl, "_run_cmd", side_effect=fake_run_cmd):
            batch = tctl.get_iterm_tails_batch(["UID1", "UID2"], max_chars=2345, max_lines=10)
            self.assertEqual(batch, {"UID1": "line a", "UID2": "line b"})
            ok_s, single = tctl.get_iterm_session_tail("UID1", max_lines=10, max_chars=3456)
            self.assertTrue(ok_s)
            self.assertEqual(single, "single tail")

        self.assertEqual(seen_cmds[0][3:], ["2345", "UID1", "UID2"])
        self.assertEqual(seen_cmds[1][3:], ["UID1", "3456"])

        with tctl._SEND_LOCKS_GUARD:
            tctl._SEND_LOCKS.clear()
        held = tctl._get_send_lock("pinned-held")
        held.acquire()
        try:
            for i in range(200):
                tctl._get_send_lock(f"sess:{i}")
            with tctl._SEND_LOCKS_GUARD:
                self.assertLessEqual(len(tctl._SEND_LOCKS), tctl._SEND_LOCKS_MAX)
                self.assertIn("pinned-held", tctl._SEND_LOCKS)
        finally:
            held.release()
            with tctl._SEND_LOCKS_GUARD:
                tctl._SEND_LOCKS.clear()

    def test_clilog_parse_cache_and_exited_session_pruning(self) -> None:
        import builtins
        import bridge_lib.session_manager as sm

        cid = "9999aaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        with tempfile.TemporaryDirectory() as td:
            log_dir = os.path.join(td, "log")
            sess_dir = os.path.join(td, "sessions")
            reg_path = os.path.join(sess_dir, "registry.json")
            os.makedirs(log_dir, exist_ok=True)
            os.makedirs(sess_dir, exist_ok=True)
            log_path = os.path.join(log_dir, "cli-test.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(f"Loaded conversation {cid}\n")
                f.write("Surfacing tool confirmation: run_command (step 7)\n")

            with sm._CLILOG_CACHE_LOCK:
                sm._CLILOG_PARSE_CACHE.clear()

            with patch.object(sm, "_CLI_DIR", td):
                first = sm._scan_cli_log_confirmations({cid})
                self.assertIn(cid, first)
                self.assertEqual(first[cid]["tool_name"], "run_command")

                # Unchanged mtime/size must hit parse cache and avoid opening the log file again
                real_open = builtins.open
                opened = []

                def tracked_open(file, *args, **kwargs):
                    if str(file) == log_path:
                        opened.append(file)
                    return real_open(file, *args, **kwargs)

                with patch("builtins.open", side_effect=tracked_open):
                    second = sm._scan_cli_log_confirmations({cid})
                self.assertEqual(second, first)
                self.assertEqual(opened, [])

                # Appending confirmation resolution invalidates cache immediately
                time.sleep(0.01)
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"Responding to tool confirmation: conversation {cid} step 7\n")
                third = sm._scan_cli_log_confirmations({cid})
                self.assertEqual(third, {})

            # Exited session prunes _tail_cache, _watchdog_state, and stale _dispatched_at
            with patch.object(sm, "SESSIONS_DIR", sess_dir), patch.object(sm, "REGISTRY_PATH", reg_path), patch.object(
                sm, "_CLI_DIR", td
            ), patch.object(sm, "discover_agy_processes", return_value=[]), patch.object(
                sm, "list_tmux_panes", return_value=[]
            ), patch.object(sm, "list_iterm_sessions", return_value=([], "")):
                mgr = sm.SessionManager(stable_sec=15)
                with mgr._lock:
                    mgr._sessions[1] = {
                        "short_id": 1,
                        "session_key": "iterm:GONE",
                        "active": True,
                        "status": "running",
                    }
                    mgr._tail_cache[1] = "old screen tail"
                    mgr._watchdog_state[1] = {"tail_hash": "abc", "changed_at": 1, "alerted_hash": ""}
                    mgr._dispatched_at[1] = time.time() - 1200.0
                mgr.scan_and_refresh(fetch_tails=False)
                self.assertEqual(mgr._tail_cache.get(1), None)
                self.assertEqual(mgr._watchdog_state.get(1), None)
                self.assertEqual(mgr.get_dispatched_at(1), 0.0)

    def test_queue_loop_wake_socket_and_clean_stop(self) -> None:
        import bridge_lib.daemon as dm

        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            cfg_path = os.path.join(td, "config.json")
            queue_dir = os.path.join(td, "q")
            wake_sock = os.path.join(td, "wake.sock")
            os.makedirs(queue_dir, exist_ok=True)
            BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                allowed_open_ids=["ou_owner"],
                owner_chat_id="oc_1",
            ).save(cfg_path)
            app = dm.FeishuBridgeApp(config_path=cfg_path)
            sent = []
            app._send_to_chat = lambda cid, mt, content: sent.append((cid, mt, content)) or True

            with open(os.path.join(queue_dir, "notify_test.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema": "agy_system_notice_v1",
                        "ts": int(time.time()),
                        "kind": "unit_test_notice",
                        "severity": "info",
                        "title": "队列测试",
                        "summary": "验证 wake socket 消费与退出",
                    },
                    f,
                )

            with patch.object(dm, "QUEUE_DIR", queue_dir), patch.object(dm, "WAKE_SOCK_PATH", wake_sock):
                t = threading.Thread(target=app._queue_loop, daemon=True)
                t.start()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not sent:
                    time.sleep(0.05)
                app._stop_event.set()
                t.join(timeout=2.5)
                self.assertFalse(t.is_alive())
            self.assertEqual(len(sent), 1)

    def test_cli_switcher_report_divider_and_bot_menu(self) -> None:
        from lark_oapi.api.application.v6.model.p2_application_bot_menu_v6 import P2ApplicationBotMenuV6
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

        s1 = {"short_id": 1, "session_key": "iterm:S1", "project": "proj-one", "cwd": "/tmp/p1", "tty": "/dev/ttys001", "status": "idle", "conversation_id": "11111111-1111-1111-1111-111111111111"}
        s2 = {"short_id": 2, "session_key": "iterm:S2", "project": "proj-two", "cwd": "/tmp/p2", "tty": "/dev/ttys002", "status": "running", "conversation_id": "22222222-2222-2222-2222-222222222222"}
        s3 = {"short_id": 7, "session_key": "iterm:S3", "project": "proj-seven", "cwd": "/tmp/p7", "tty": "/dev/ttys007", "status": "idle", "conversation_id": "77777777-7777-7777-7777-777777777777"}
        sess_all = [s1, s2, s3]
        reports = [
            {**s1, "intent": "任务1", "outcome": "完成1", "turn_count": 1, "turn_no": 1},
            {**s2, "intent": "任务2", "latest_step": "⚙️ 编译", "turn_count": 2, "turn_no": 2},
            {**s3, "intent": "任务7", "outcome": "完成7", "turn_count": 1, "turn_no": 1},
        ]

        # 1. Global report card: top tab shows `汇报进展(3)`, divider + `🌐 全局控制栏` separates per-CLI & footer buttons,
        #    and sub-tabs (`ops`, `raw`) do NOT contain duplicate `📊 汇报进展` buttons at the bottom.
        rep_card = build_cockpit_card(tab="global", sessions=sess_all, focus_id=1, reports=reports)
        rep_els = rep_card["elements"]
        rep_dump = json.dumps(rep_card, ensure_ascii=False)
        self.assertIn("📊 汇报进展(3)", rep_dump)
        self.assertIn("**🌐 全局控制栏**", rep_dump)
        ctrl_idx = next(i for i, e in enumerate(rep_els) if e.get("tag") == "markdown" and "**🌐 全局控制栏**" in str(e.get("content") or ""))
        self.assertEqual(rep_els[ctrl_idx - 1].get("tag"), "hr")
        self.assertEqual(rep_els[ctrl_idx + 1].get("tag"), "action")

        # No double <hr> in global / live / status_report cards
        for card_chk in (
            rep_card,
            build_cockpit_card(tab="live", sessions=sess_all, focus_id=1, reports=reports),
            build_status_report_card(reports, focus_id=1, away_enabled=False),
        ):
            tags = [e.get("tag") for e in card_chk["elements"]]
            for a, b in zip(tags, tags[1:]):
                self.assertFalse(a == "hr" and b == "hr", f"double hr found in {tags}")

        ops_card = build_cockpit_card(tab="ops", sessions=sess_all, focus_id=1)
        ops_last_action = [e for e in ops_card["elements"] if e.get("tag") == "action"][-1]
        ops_labels = [btn["text"]["content"] for btn in ops_last_action["actions"]]
        self.assertNotIn("📊 汇报进展", ops_labels)

        # 2. Single-agent cards (`focus`, `ctx`, `raw`) include inline `select_static` + `下一个 CLI` + `全部 CLI`
        for tab_name in ("focus", "ctx", "raw"):
            sc = build_cockpit_card(tab=tab_name, sessions=sess_all, focus_id=1, selected_session=s1, tail_text="tail line\n")
            sc_dump = json.dumps(sc, ensure_ascii=False)
            self.assertIn('"select_static"', sc_dump)
            self.assertIn('"switch_select"', sc_dump)
            self.assertIn("⏭️ 下一个 CLI", sc_dump)
            self.assertIn("📋 全部 CLI", sc_dump)

        # 3. Real P2CardActionTrigger `select_static` (`action.option`) + `switch_next` + P2ApplicationBotMenuV6 handling
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                allowed_open_ids=["ou_owner"],
                owner_chat_id="oc_1",
                focus_session_id=1,
            ).save(cfg_path)
            app = FeishuBridgeApp(config_path=cfg_path)
            patched = []
            chats = []
            open_sent = []
            app._patch_card = lambda mid, card: patched.append((mid, card)) or True
            app._send_to_chat_with_id = lambda cid, mt, card: chats.append((cid, mt, card)) or (True, f"om_c_{len(chats)}")
            app._send_to_open_id_with_id = lambda oid, mt, card: open_sent.append((oid, mt, card)) or (True, f"om_o_{len(open_sent)}")

            by_id = {1: s1, 2: s2, 7: s3}
            conv_view = {
                "conversation_id": s1["conversation_id"],
                "turn_count": 1,
                "window_start": 0,
                "window_end": 1,
                "page_size": 5,
                "window_turns": [{"turn_no": 1, "time_label": "10:00", "mini_label": "t", "status": "done", "tool_count": 1}],
                "selected_turn": {"turn_no": 1, "time_label": "10:00", "status": "done", "user_prompt": "hi", "brief_summary": "ok", "steps": [], "edited_files": [], "assistant_reply": "done", "thinking_preview": "", "error_text": "", "tool_count": 1},
            }
            with patch.object(app.sessions, "get_active_sessions", return_value=sess_all), patch.object(
                app.sessions, "list_cached_active_sessions", return_value=sess_all
            ), patch.object(
                app.sessions, "get_session_by_id", side_effect=lambda sid, **kw: by_id.get(int(sid))
            ), patch.object(
                app.sessions, "refresh_session_live", side_effect=lambda sid: by_id.get(int(sid))
            ), patch.object(
                app.sessions, "fetch_live_tail", return_value=(True, "output\n")
            ), patch(
                "bridge_lib.daemon.load_conversation_view", return_value=conv_view
            ), patch(
                "bridge_lib.daemon.away_mode_command",
                return_value={"ok": True, "message": "已开启离开模式", "away_mode": {"enabled": True, "checklist": {"overall": "ok", "checks": []}}},
            ), patch(
                "bridge_lib.daemon.connect_remote_control",
                return_value={"ok": True, "message": "已连接 Remote", "remote_control": {"running": True, "cloud_connected": True, "status": "running", "portal_url": "https://antigravity.google.com/remote"}},
            ):
                # Trigger select_static via real P2CardActionTrigger -> chooses #2 (running)
                trig = P2CardActionTrigger({
                    "header": {"event_id": "ev_sel_1"},
                    "event": {
                        "operator": {"open_id": "ou_owner"},
                        "action": {"tag": "select_static", "option": "2", "value": {"cmd": "switch_select", "tab": "focus", "patch": 1}},
                        "context": {"open_message_id": "om_card_1", "open_chat_id": "oc_1"},
                    },
                })
                submitted = []
                with patch.object(app._executor, "submit", side_effect=lambda fn, *a: submitted.append((fn, a))):
                    app.on_card_action(trig)
                self.assertEqual(len(submitted), 1)
                submitted[0][0](*submitted[0][1])
                self.assertEqual(app._get_focus_id("ou_owner"), 2)
                self.assertEqual(patched[-1][0], "om_card_1")
                self.assertIn("#2 [proj-two]", patched[-1][1]["header"]["title"]["content"])
                self.assertIsNotNone(app._focus_tracker)
                self.assertEqual(app._focus_tracker["short_id"], 2)

                # switch_next wraps 2 -> 7 -> 1
                app._handle_card_action_async("ou_owner", "oc_1", "om_card_1", {"cmd": "switch_next", "sid": 2, "tab": "ctx", "patch": 1})
                self.assertEqual(app._get_focus_id("ou_owner"), 7)
                self.assertIn("#7 [proj-seven]", patched[-1][1]["header"]["title"]["content"])
                app._handle_card_action_async("ou_owner", "oc_1", "om_card_1", {"cmd": "switch_next", "sid": 7, "tab": "raw", "patch": 1})
                self.assertEqual(app._get_focus_id("ou_owner"), 1)
                self.assertIn("#1 [proj-one]", patched[-1][1]["header"]["title"]["content"])

                # Real P2ApplicationBotMenuV6 callback (`report`, `next_cli`, `away_toggle`, `remote_toggle`, `help`)
                menu_submits = []
                with patch.object(app._executor, "submit", side_effect=lambda fn, *a: menu_submits.append((fn, a))):
                    m_report = P2ApplicationBotMenuV6({
                        "header": {"event_id": "ev_menu_1"},
                        "event": {"operator": {"operator_id": {"open_id": "ou_owner"}}, "event_key": "agy_report", "timestamp": 1},
                    })
                    app.on_bot_menu(m_report)
                    app.on_bot_menu(m_report)  # duplicate event_id ignored
                    m_unauth = P2ApplicationBotMenuV6({
                        "header": {"event_id": "ev_menu_unauth"},
                        "event": {"operator": {"operator_id": {"open_id": "ou_stranger"}}, "event_key": "report", "timestamp": 2},
                    })
                    app.on_bot_menu(m_unauth)
                self.assertEqual(len(menu_submits), 1)
                menu_submits[0][0](*menu_submits[0][1])
                self.assertIn("📊 AGY 全局进展汇报", chats[-1][2]["header"]["title"]["content"])

                for ek in ("live", "focus", "next_cli", "ctx", "raw", "ops", "away_toggle", "remote_toggle", "help", "unknown_xyz"):
                    app._handle_bot_menu_async("ou_owner", ek)
                self.assertGreaterEqual(len(chats), 10)

                # When owner_chat_id fails or is empty, Bot Menu falls back cleanly to open_id
                with app._cfg_lock:
                    app.config.owner_chat_id = ""
                open_before = len(open_sent)
                app._handle_bot_menu_async("ou_owner", "report")
                self.assertEqual(len(open_sent), open_before + 1)
                self.assertEqual(open_sent[-1][0], "ou_owner")

                # Multi-prefix & Chinese event_key + full EventDispatcherHandler dispatch + logs + open_id retry on chat failure
                import lark_oapi as lark
                with app._cfg_lock:
                    app.config.owner_chat_id = "oc_broken"
                app._send_to_chat_with_id = lambda cid, mt, card: (False, "")
                handler = lark.EventDispatcherHandler.builder("", "").register_p2_application_bot_menu_v6(app.on_bot_menu).build()
                ws_menu_payload = json.dumps({
                    "schema": "2.0",
                    "header": {"event_id": "ev_menu_real_ws", "event_type": "application.bot.menu_v6", "token": "t"},
                    "event": {
                        "operator": {"operator_id": {"open_id": "ou_owner", "user_id": "u1"}, "tenant_key": "tk"},
                        "event_key": "menu_agy_report",
                        "timestamp": "1764933000",
                    },
                }).encode("utf-8")
                with self.assertLogs("agy-feishu", level="INFO") as cm, patch.object(
                    app._executor, "submit", side_effect=lambda fn, *a: fn(*a)
                ):
                    handler._do_without_validation(ws_menu_payload)
                joined_logs = "\n".join(cm.output)
                self.assertIn("Received Feishu bot menu", joined_logs)
                self.assertIn("Handling bot menu", joined_logs)
                self.assertEqual(open_sent[-1][0], "ou_owner")
                self.assertIn("📊 AGY 全局进展汇报", open_sent[-1][2]["header"]["title"]["content"])

                # Exact-match text commands for 「发送文字消息」 menu mode (without hijacking normal sentences)
                replies_txt = []
                app._reply_message_with_id = lambda mid, mt, c, fallback_chat_id="": (replies_txt.append((mt, c)) is None, "om_t1") and (True, "om_t1")
                app._send_to_chat_with_id = lambda cid, mt, c: chats.append((cid, mt, c)) or (True, f"om_c_{len(chats)}")
                with app._cfg_lock:
                    app.config.owner_chat_id = "oc_1"
                app._handle_message_async("ou_owner", "oc_1", "om_m_focus", "text", "当前焦点")
                self.assertIn("Focus", replies_txt[-1][1]["header"]["title"]["content"])
                app._handle_message_async("ou_owner", "oc_1", "om_m_next", "text", "下一个")
                self.assertIn("#7 [proj-seven]", chats[-1][2]["header"]["title"]["content"])
                app._handle_message_async("ou_owner", "oc_1", "om_m_ops", "text", "运维面板")
                self.assertIn("离开防休眠与 Remote", replies_txt[-1][1]["header"]["title"]["content"])
                with patch("bridge_lib.daemon.send_text_and_enter", return_value=(True, "ok")) as mock_send_prompt:
                    app._handle_message_async("ou_owner", "oc_1", "om_m_free", "text", "检查运维部署脚本")
                    mock_send_prompt.assert_called_once()

    def test_away_health_warning_notify_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            qdir = os.path.join(td, "queue")
            os.makedirs(qdir, exist_ok=True)
            BridgeConfig(
                brand="lark",
                domain="https://open.larksuite.com",
                app_id="cli_demo",
                app_secret="sec_demo",
                allowed_open_ids=["ou_owner"],
                owner_chat_id="oc_1",
            ).save(cfg_path)
            app = FeishuBridgeApp(config_path=cfg_path)
            sent = []
            app._send_to_chat = lambda cid, mt, card: sent.append((cid, mt, card)) or True

            def _write_warn(fn: str, pid: int) -> None:
                with open(os.path.join(qdir, fn), "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "schema": "agy_system_notice_v1",
                            "ts": int(time.time()),
                            "kind": "away_health_warning",
                            "severity": "error",
                            "dedupe_key": "away_rc_warn",
                            "title": "【离开模式告警】Remote Control 持续未连接",
                            "summary": "Remote 断连",
                            "details": {"pid": pid},
                        },
                        f,
                    )

            mono_holder = {"t": 10000.0}
            with patch("bridge_lib.daemon.time.monotonic", side_effect=lambda: mono_holder["t"]):
                _write_warn("notify_1.json", 101)
                self.assertEqual(app._drain_notify_queue(qdir), 1)

                # 1 hour later -> still suppressed (< 7200s) and NOT pruned at 600s!
                mono_holder["t"] += 3600.0
                _write_warn("notify_2.json", 102)
                self.assertEqual(app._drain_notify_queue(qdir), 0)

                # 2.1 hours later (>= 7200s) -> allowed again
                mono_holder["t"] += 4000.0
                _write_warn("notify_3.json", 103)
                self.assertEqual(app._drain_notify_queue(qdir), 1)
            self.assertEqual(len(sent), 2)

    def test_unified_9_pattern_redaction_and_corrupted_config_protection(self) -> None:
        import stat
        import subprocess
        from bridge_lib.terminal_ctl import redact_secrets as feishu_term_redact
        import hook_stop as feishu_hook_stop
        from agy_dashboard.utils.redact import redact_all_text as core_redact
        from agy_dashboard.feishu_bridge import _redact_feishu_text

        samples = {
            "openai": "key is sk-proj-SyntheticOpenAiSecret1234567890",
            "google": "gcp AIzaSySyntheticGoogleKey123456789012345",
            "bearer": "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.synthetic",
            "github_tok": "token ghp_SyntheticGitHubToken1234567890abcd",
            "github_pat": "pat github_pat_11ABCDEFG01234567890_SyntheticPatTokenValue",
            "slack": "bot xoxb-123456789012-1234567890123-SyntheticSlackSecret",
            "aws": "aws AKIAIOSFODNN7EXAMPLE",
            "url_tok": "https://example.test/ws?token=UrlSecretToken999&access_key=UrlAccessKey888",
            "env_sec": "MY_APP_SECRET=SuperSecretEnvValue12345",
        }
        secrets_raw = [
            "sk-proj-SyntheticOpenAiSecret1234567890",
            "AIzaSySyntheticGoogleKey123456789012345",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.synthetic",
            "ghp_SyntheticGitHubToken1234567890abcd",
            "github_pat_11ABCDEFG01234567890_SyntheticPatTokenValue",
            "xoxb-123456789012-1234567890123-SyntheticSlackSecret",
            "AKIAIOSFODNN7EXAMPLE",
            "UrlSecretToken999",
            "UrlAccessKey888",
            "SuperSecretEnvValue12345",
        ]
        blob = "\n".join(samples.values())
        for fn_name, fn in (
            ("core_redact", core_redact),
            ("feishu_dashboard_redact", _redact_feishu_text),
            ("feishu_terminal_redact", feishu_term_redact),
            ("feishu_hook_stop_redact", feishu_hook_stop._redact),
        ):
            scrubbed = fn(blob)
            for raw_sec in secrets_raw:
                self.assertNotIn(raw_sec, scrubbed, f"{fn_name} leaked {raw_sec}")

        # M-01 & M-02: Corrupted config.json raises ValueError untouched; pre-existing 0755 dir tightened to 0700
        with tempfile.TemporaryDirectory() as td:
            bdir = os.path.join(td, "feishu_bridge")
            os.makedirs(bdir, mode=0o755)
            os.chmod(bdir, 0o755)
            self.assertEqual(stat.S_IMODE(os.stat(bdir).st_mode), 0o755)

            bootstrap_py = os.path.join(os.path.dirname(__file__), "bootstrap.py")
            res_ok = subprocess.run(
                [sys.executable, bootstrap_py, "--bridge-dir", bdir, "--skip-venv", "--bridge-only"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertEqual(stat.S_IMODE(os.stat(bdir).st_mode), 0o700)

            cfg_p = os.path.join(bdir, "config.json")
            corrupted_content = "{broken json do not overwrite!!"
            with open(cfg_p, "w", encoding="utf-8") as f:
                f.write(corrupted_content)
            with self.assertRaises(ValueError):
                BridgeConfig.load(cfg_p)

            res_bad = subprocess.run(
                [sys.executable, bootstrap_py, "--bridge-dir", bdir, "--skip-venv", "--bridge-only"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_bad.returncode, 0)
            with open(cfg_p, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), corrupted_content)

        # M-01 (Round 2): AGY_DASHBOARD_PORT propagates automatically into Feishu ops_ctl._dashboard_base()
        from bridge_lib.ops_ctl import _dashboard_base
        with patch.dict(os.environ, {"AGY_DASHBOARD_PORT": "18995"}, clear=False):
            os.environ.pop("AGY_DASHBOARD_URL", None)
            self.assertEqual(_dashboard_base(), "http://127.0.0.1:18995")
        with patch.dict(os.environ, {"AGY_DASHBOARD_PORT": "18995", "AGY_DASHBOARD_URL": "http://127.0.0.1:19999/"}, clear=False):
            self.assertEqual(_dashboard_base(), "http://127.0.0.1:19999")


if __name__ == "__main__":
    unittest.main()
