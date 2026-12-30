"""Unit and HTTP integration tests for agy-feishu-bridge monitoring & control."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest

from agy_dashboard.collector import AgyTokenCollector
from agy_dashboard.feishu_bridge import FeishuBridgeMonitor
from agy_dashboard.server import create_handler


class FeishuBridgeMonitorTestCase(unittest.TestCase):
    def _build_fixture_dir(self, tmpdir: str) -> str:
        bdir = os.path.join(tmpdir, "feishu_bridge")
        os.makedirs(os.path.join(bdir, "logs"), exist_ok=True)
        os.makedirs(os.path.join(bdir, "run"), exist_ok=True)
        os.makedirs(os.path.join(bdir, "sessions"), exist_ok=True)

        cli_bin = os.path.join(bdir, "agy-feishu")
        with open(cli_bin, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(cli_bin, 0o755)
        with open(os.path.join(bdir, "bridge_daemon.py"), "w", encoding="utf-8") as f:
            f.write("# stub daemon\n")

        cfg = {
            "brand": "feishu",
            "domain": "https://open.feishu.cn",
            "app_id": "cli_synthetic000001",
            "app_secret": "sec_synthetic_test_secret_0001",
            "pairing_code": "102030",
            "allowed_open_ids": ["ou_synthetic00000000000000000001"],
            "owner_chat_id": "oc_synthetic00000000000000000001",
            "focus_session_id": 3,
            "watchdog_interval_sec": 10,
        }
        with open(os.path.join(bdir, "config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f)

        with open(os.path.join(bdir, "run", "bridge.lock"), "w", encoding="utf-8") as f:
            f.write("77001\n")
        with open(os.path.join(bdir, "run", "caffeinate.pid"), "w", encoding="utf-8") as f:
            f.write("77002\n")

        log_lines = [
            "[agy-feishu] [2026-12-05 03:17:48] [INFO] Received signal 15, shutting down...",
            "[agy-feishu] [2026-12-05 03:17:51] [INFO] Starting agy-feishu-bridge (brand=feishu domain=https://open.feishu.cn no_proxy_active=True)",
            "[agy-feishu] [2026-12-05 03:17:51] [INFO] Security pairing code (send `/pair 102030` to bot in Lark/Feishu): 102030",
            "[agy-feishu] [2026-12-05 03:17:51] [INFO] app_secret sec_synthetic_test_secret_0001 sk-proj-SHOULDNOTLEAK99999999",
            "[agy-feishu] [2026-12-05 03:17:51] [INFO] connected to wss://msg-frontier.feishu.cn/ws/v2?fpid=493&access_key=SECRETACCESSKEY123&ticket=SECRETTICKET456 [conn_id=1000000000000000001]",
            "[agy-feishu] [2026-12-05 03:18:10] [INFO] Paired owner open_id=ou_synthetic00000000000000000001 chat_id=oc_synthetic00000000000000000001 app_id=cli_synthetic000001",
        ]
        with open(os.path.join(bdir, "logs", "bridge.log"), "w", encoding="utf-8") as f:
            f.write("\n".join(log_lines) + "\n")

        sessions = [
            (
                "session_1.json",
                {
                    "short_id": 1,
                    "active": True,
                    "status": "running",
                    "project": "agy-dashboard",
                    "tty": "/dev/ttys003",
                    "etime": "01:12:00",
                    "iterm_session_id": "UUID-1",
                    "screen_snippet": "running tests",
                    "updated_at": 1796412000,
                },
            ),
            (
                "session_2.json",
                {
                    "short_id": 2,
                    "active": True,
                    "status": "waiting_approval",
                    "project": "demo-project",
                    "tty": "/dev/ttys004",
                    "etime": "00:35:00",
                    "iterm_session_id": "UUID-2",
                    "approval_hint": "Run bash pytest?",
                    "screen_snippet": "Allow once?",
                    "updated_at": 1796412010,
                },
            ),
            (
                "session_9.json",
                {
                    "short_id": 9,
                    "active": False,
                    "status": "exited",
                    "project": "old-proj",
                },
            ),
        ]
        for fname, obj in sessions:
            with open(os.path.join(bdir, "sessions", fname), "w", encoding="utf-8") as f:
                json.dump(obj, f)

        return bdir

    def test_analyze_bridge_log_and_secret_redaction(self) -> None:
        raw = "\n".join(
            [
                "[agy-feishu] [2026-12-05 02:56:09] [INFO] Starting agy-feishu-bridge (brand=lark)",
                "[Lark] [ERROR] code=1000040351 Incorrect domain name",
                "[agy-feishu] [2026-12-05 03:17:51] [INFO] Starting agy-feishu-bridge (brand=feishu)",
                "[agy-feishu] [2026-12-05 03:17:51] [INFO] connected to wss://msg-frontier.feishu.cn/ws/v2?aid=552564&access_key=ABC123&ticket=XYZ999 [conn_id=998877]",
            ]
        )
        ws_ok = FeishuBridgeMonitor.analyze_bridge_log(raw)
        self.assertTrue(ws_ok["ws_connected"])
        self.assertEqual(ws_ok["ws_endpoint"], "wss://msg-frontier.feishu.cn/ws/v2")
        self.assertEqual(ws_ok["conn_id"], "998877")
        self.assertEqual(ws_ok["ws_connected_at"], "2026-12-05 03:17:51")

        raw_err = raw + "\n[Lark] [ERROR] ConnectionClosed 1000040351 Incorrect domain name"
        ws_bad = FeishuBridgeMonitor.analyze_bridge_log(raw_err)
        self.assertFalse(ws_bad["ws_connected"])
        self.assertIn("1000040351", ws_bad["ws_error"])

    def test_collect_states_redaction_controls_and_http_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bdir = self._build_fixture_dir(tmpdir)
            cli_bin = os.path.join(bdir, "agy-feishu")

            sim = {
                "running": True,
                "pid": 77001,
                "stay_awake": True,
                "caff_pid": 77002,
                "ws_broken": False,
                "fail_next": False,
                "invocations": [],
            }

            def fake_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
                sim["invocations"].append(list(argv))
                if argv[0] == cli_bin:
                    if sim["fail_next"]:
                        sim["fail_next"] = False
                        return 1, "", "launchctl bootstrap failed"
                    sub = argv[1:]
                    if sub == ["stop"]:
                        sim["running"] = False
                        return 0, "Stopped com.local.agy-feishu-bridge\n", ""
                    if sub == ["start"] or sub == ["restart"]:
                        sim["running"] = True
                        sim["ws_broken"] = False
                        return 0, "Started com.local.agy-feishu-bridge\n", ""
                    if sub == ["stayawake", "on"]:
                        sim["stay_awake"] = True
                        with open(os.path.join(bdir, "run", "caffeinate.pid"), "w", encoding="utf-8") as f:
                            f.write("77002\n")
                        return 0, "StayAwake 已开启\n", ""
                    if sub == ["stayawake", "off"]:
                        sim["stay_awake"] = False
                        cpath = os.path.join(bdir, "run", "caffeinate.pid")
                        if os.path.exists(cpath):
                            os.unlink(cpath)
                        return 0, "StayAwake 已关闭\n", ""
                if argv[:2] == ["launchctl", "list"]:
                    if sim["running"]:
                        return 0, f'{{\n"PID" = {sim["pid"]};\n"LastExitStatus" = 0;\n}}', ""
                    return 113, "", "Could not find service"
                if argv[0] == "ps":
                    qpid = int(argv[2])
                    if qpid == sim["pid"] and sim["running"]:
                        return 0, f"  {sim['pid']} 1 00:12:30 51200 {bdir}/.venv/bin/python -u {bdir}/bridge_daemon.py\n", ""
                    if qpid == sim["caff_pid"] and sim["stay_awake"]:
                        return 0, f"  {sim['caff_pid']} 1 00:12:30 2048 /usr/bin/caffeinate -dimsu\n", ""
                    return 1, "", ""
                return 1, "", "unexpected command"

            mon = FeishuBridgeMonitor(
                bridge_dir=bdir,
                cmd_runner=fake_runner,
                cache_ttl_sec=60.0,
                enable_probe=True,
            )

            cli_dir = os.path.join(tmpdir, "cli")
            os.makedirs(cli_dir, exist_ok=True)
            collector = AgyTokenCollector(
                cli_dir=cli_dir,
                desktop_dir=os.path.join(tmpdir, "desktop_empty"),
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "quota.json"),
                colab_dir=os.path.join(tmpdir, "colab_empty"),
                colab_cache_path=os.path.join(tmpdir, "colab_cache.json"),
                colab_ledger_path=os.path.join(tmpdir, "colab_ledger.json"),
                enable_colab_cloud=False,
                colab_run_state_dir=os.path.join(tmpdir, "cr_empty"),
                codex_dir=os.path.join(tmpdir, "codex_empty"),
                dsh_dir=os.path.join(tmpdir, "dsh_empty"),
                review_hooks_json_path=os.path.join(tmpdir, "hooks.json"),
                enable_remote_control=False,
                feishu_bridge_monitor=mon,
            )
            collector.quota_fetcher._fetching = True
            handler_cls = create_handler(collector)

            def invoke_http(method: str, path: str, body_obj: dict | None = None) -> tuple[int, bytes]:
                body_bytes = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
                raw_req = (
                    f"{method} {path} HTTP/1.1\r\n"
                    f"Host: localhost\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(body_bytes)}\r\n\r\n"
                ).encode("utf-8") + body_bytes
                out_buf = io.BytesIO()

                class DummySocket:
                    def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                        return io.BytesIO(raw_req) if "r" in mode else out_buf

                    def sendall(self, data: bytes) -> None:
                        out_buf.write(data)

                handler_cls(DummySocket(), ("127.0.0.1", 12345), None)  # type: ignore[arg-type]
                head, resp_body = out_buf.getvalue().split(b"\r\n\r\n", 1)
                return int(head.splitlines()[0].decode("ascii").split()[1]), resp_body

            # 1. HTML includes feishu header widget
            st_html, html_bytes = invoke_http("GET", "/")
            self.assertEqual(st_html, 200)
            html = html_bytes.decode("utf-8")
            self.assertIn('id="fb-header-widget"', html)
            self.assertIn('id="btn-fb-toggle"', html)
            self.assertIn('id="btn-rc-pop-restart"', html)

            # 2. /api/stats exposes masked feishu_bridge payload with zero secret leakage
            st_stats, stats_bytes = invoke_http("GET", "/api/stats?window=5h")
            self.assertEqual(st_stats, 200)
            stats_txt = stats_bytes.decode("utf-8")
            self.assertNotIn("sec_synthetic_test_secret_0001", stats_txt)
            self.assertNotIn("102030", stats_txt)
            self.assertNotIn("SECRETACCESSKEY123", stats_txt)
            self.assertNotIn("SECRETTICKET456", stats_txt)
            self.assertNotIn("sk-proj-SHOULDNOTLEAK99999999", stats_txt)
            self.assertNotIn("cli_synthetic000001", stats_txt)
            self.assertNotIn("ou_synthetic00000000000000000001", stats_txt)
            self.assertNotIn("oc_synthetic00000000000000000001", stats_txt)
            stats = json.loads(stats_txt)
            fb = stats["feishu_bridge"]
            self.assertEqual(fb["status"], "running")
            self.assertTrue(fb["running"])
            self.assertTrue(fb["ws_connected"])
            self.assertTrue(fb["stay_awake"])
            self.assertEqual(fb["conn_id"], "1000000000000000001")
            self.assertTrue(fb["config"]["owner_paired"])
            self.assertEqual(fb["config"]["focus_session_id"], 3)
            self.assertEqual(fb["sessions"]["active"], 2)
            self.assertEqual(fb["sessions"]["running"], 1)
            self.assertEqual(fb["sessions"]["waiting_approval"], 1)

            # 3. StayAwake off + Daemon stop + Restart HTTP controls
            st_off, off_bytes = invoke_http("POST", "/api/feishu-bridge", {"action": "stayawake_off"})
            self.assertEqual(st_off, 200)
            self.assertFalse(json.loads(off_bytes.decode("utf-8"))["feishu_bridge"]["stay_awake"])

            st_stop, stop_bytes = invoke_http("POST", "/api/feishu-bridge", {"action": "stop"})
            self.assertEqual(st_stop, 200)
            stop_fb = json.loads(stop_bytes.decode("utf-8"))["feishu_bridge"]
            self.assertEqual(stop_fb["status"], "stopped")
            self.assertFalse(stop_fb["running"])
            self.assertFalse(stop_fb["ws_connected"])

            st_restart, rst_bytes = invoke_http("POST", "/api/feishu-bridge", {"action": "restart"})
            self.assertEqual(st_restart, 200)
            rst_fb = json.loads(rst_bytes.decode("utf-8"))["feishu_bridge"]
            self.assertEqual(rst_fb["status"], "running")
            self.assertTrue(rst_fb["ws_connected"])

            # 4. GET /api/feishu-bridge?refresh=1 picks up degraded WS error & emits diagnostic
            with open(os.path.join(bdir, "logs", "bridge.log"), "a", encoding="utf-8") as f:
                f.write("[agy-feishu] [2026-12-05 03:20:00] [ERROR] 1000040351: Incorrect domain name\n")
            st_get, get_bytes = invoke_http("GET", "/api/feishu-bridge?refresh=1")
            self.assertEqual(st_get, 200)
            get_fb = json.loads(get_bytes.decode("utf-8"))["feishu_bridge"]
            self.assertEqual(get_fb["status"], "degraded")
            self.assertFalse(get_fb["ws_connected"])

            st_stats2, stats_bytes2 = invoke_http("GET", "/api/stats?window=5h")
            self.assertEqual(st_stats2, 200)
            stats2 = json.loads(stats_bytes2.decode("utf-8"))
            self.assertTrue(
                any(d.get("kind") == "feishu_bridge_degraded" for d in stats2["diagnostics"])
            )

            # 5. Invalid action -> 400; command failure -> 500
            st_bad, _ = invoke_http("POST", "/api/feishu-bridge", {"action": "wipe"})
            self.assertEqual(st_bad, 400)
            sim["fail_next"] = True
            st_err, err_bytes = invoke_http("POST", "/api/feishu-bridge", {"action": "start"})
            self.assertEqual(st_err, 500)
            self.assertEqual(json.loads(err_bytes.decode("utf-8")).get("error"), "command_failed")


if __name__ == "__main__":
    unittest.main()
