"""Unit and HTTP integration tests for agy remote-control daemon monitoring & control."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from unittest import mock

from agy_dashboard.collector import AgyTokenCollector
from agy_dashboard.remote_control import RemoteControlMonitor
from agy_dashboard.server import create_handler


class RemoteControlMonitorTestCase(unittest.TestCase):
    def _make_fake_agy(self, tmpdir: str) -> str:
        fake_agy = os.path.join(tmpdir, "fake-agy")
        with open(fake_agy, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(fake_agy, 0o755)
        return fake_agy

    def test_parse_status_and_launchctl_outputs(self) -> None:
        running_txt = """
Daemon state = serving
Daemon state = connected
Daemon pid = 14200
Daemon status: running (pid 14200)
Logs: /tmp/antigravity-cli-daemon.log
Instance name: devbox-local-drifting-beacon (use on https://antigravity.google.com/remote to pick this machine)
"""
        parsed_run = RemoteControlMonitor.parse_status_output(running_txt)
        self.assertEqual(parsed_run["daemon_states"], ["serving", "connected"])
        self.assertEqual(parsed_run["daemon_status_text"], "running (pid 14200)")
        self.assertEqual(parsed_run["pid"], 14200)
        self.assertEqual(parsed_run["logs_path"], "/tmp/antigravity-cli-daemon.log")
        self.assertEqual(parsed_run["instance_name"], "devbox-local-drifting-beacon")
        self.assertEqual(parsed_run["portal_url"], "https://antigravity.google.com/remote")

        stopped_txt = """
Daemon status: not running
Logs: /tmp/antigravity-cli-daemon.log
Instance name: not assigned yet; assigned when the daemon starts
"""
        parsed_stop = RemoteControlMonitor.parse_status_output(stopped_txt)
        self.assertEqual(parsed_stop["daemon_status_text"], "not running")
        self.assertIsNone(parsed_stop["pid"])
        self.assertEqual(parsed_stop["instance_name"], "")
        self.assertEqual(parsed_stop["portal_url"], "")

        lc_raw = """{
    "PID" = 14200;
    "LastExitStatus" = 0;
    "Label" = "com.google.antigravity-cli-daemon";
};"""
        lc = RemoteControlMonitor.parse_launchctl_output(0, lc_raw)
        self.assertEqual(lc, {"loaded": True, "pid": 14200, "last_exit": 0})
        self.assertEqual(
            RemoteControlMonitor.parse_launchctl_output(113, ""),
            {"loaded": False, "pid": None, "last_exit": None},
        )

    def test_collect_states_cache_and_log_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_agy = self._make_fake_agy(tmpdir)
            log_path = os.path.join(tmpdir, "daemon.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("2026-12-05T01:00:00Z INFO Authenticated as alice@example.com\n")
                f.write("2026-12-05T01:00:05Z WARN secret AIzaSyDUMMYKEY1234567890abcdef and sk-proj-SyntheticSecretValue12345678\n")

            scenario = {"mode": "running", "calls": 0}

            def fake_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
                scenario["calls"] += 1
                if argv[1:] == ["remote-control", "status"]:
                    if scenario["mode"] == "running":
                        return (
                            0,
                            f"Daemon state = running\nDaemon pid = 24680\nDaemon status: running\n"
                            f"Logs: {log_path}\nInstance name: demo-host-beacon (https://antigravity.google.com)\n",
                            "",
                        )
                    if scenario["mode"] == "dead_pid":
                        return (
                            0,
                            f"Daemon state = running\nDaemon pid = 99999\nLogs: {log_path}\n",
                            "",
                        )
                    if scenario["mode"] == "cmd_err":
                        return 1, "", "permission denied sk-testsecret9876543210"
                    return (
                        0,
                        f"Daemon status: not running\nLogs: {log_path}\n"
                        f"Instance name: not assigned yet; assigned when the daemon starts\n",
                        "",
                    )
                if argv[:2] == ["launchctl", "list"]:
                    if scenario["mode"] == "running":
                        return 0, '{\n"PID" = 24680;\n"LastExitStatus" = 0;\n}', ""
                    return 113, "", "Could not find service"
                if argv[0] == "ps":
                    if scenario["mode"] == "running":
                        return 0, "  24680   1   01:02:03  40960 /usr/local/bin/agy remote-control --token=sk-pssecret9876543210 Bearer tokensecret123456\n", ""
                    return 1, "", ""
                return 1, "", "unexpected command"

            mon = RemoteControlMonitor(
                agy_bin=fake_agy,
                log_path=log_path,
                cmd_runner=fake_runner,
                cache_ttl_sec=60.0,
                enable_probe=True,
            )

            # 1. Running state + log redaction + ps parsing
            st1 = mon.collect(now_sec=1796400000)
            self.assertEqual(st1["status"], "running")
            self.assertTrue(st1["running"])
            self.assertEqual(st1["pid"], 24680)
            self.assertEqual(st1["ppid"], 1)
            self.assertEqual(st1["uptime_sec"], 3723)
            self.assertEqual(st1["rss_mib"], 40.0)
            self.assertEqual(st1["instance_name"], "demo-host-beacon")
            self.assertTrue(st1["launchd_loaded"])
            joined_logs = "\n".join(st1["log_tail"])
            self.assertIn("alice@example.com", joined_logs)
            self.assertNotIn("AIzaSyDUMMYKEY", joined_logs)
            self.assertNotIn("sk-proj-SECRETVALUE", joined_logs)
            self.assertNotIn("sk-pssecret9876543210", st1["command"])
            self.assertNotIn("tokensecret123456", st1["command"])

            # 2. Cached result avoids re-invoking subprocesses
            calls_before = scenario["calls"]
            st_cached = mon.collect(now_sec=1796400001)
            self.assertEqual(scenario["calls"], calls_before)
            self.assertEqual(st_cached["pid"], 24680)

            # 3. Stopped state on force_refresh
            scenario["mode"] = "stopped"
            st_stop = mon.collect(force_refresh=True, now_sec=1796400010)
            self.assertEqual(st_stop["status"], "stopped")
            self.assertFalse(st_stop["running"])
            self.assertIsNone(st_stop["pid"])
            self.assertEqual(st_stop["instance_name"], "")

            # 4. Degraded when status claims running but ps shows PID gone
            scenario["mode"] = "dead_pid"
            st_dead = mon.collect(force_refresh=True, now_sec=1796400020)
            self.assertEqual(st_dead["status"], "degraded")
            self.assertFalse(st_dead["running"])
            self.assertIn("99999", st_dead["error"])

            # 5. Degraded on nonzero status command error (redacted)
            scenario["mode"] = "cmd_err"
            st_err = mon.collect(force_refresh=True, now_sec=1796400030)
            self.assertEqual(st_err["status"], "degraded")
            self.assertFalse(st_err["running"])
            self.assertNotIn("sk-testsecret", st_err["error"])

    def test_toggle_validation_execution_and_http_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_agy = self._make_fake_agy(tmpdir)
            log_path = os.path.join(tmpdir, "daemon.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("ready\n")

            daemon_state = {"running": False, "pid": 0, "inst": "", "invocations": [], "fail_next": False}

            def fake_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
                daemon_state["invocations"].append(list(argv))
                if argv[1:3] == ["remote-control", "start"]:
                    if daemon_state["fail_next"]:
                        daemon_state["fail_next"] = False
                        return 1, "", "failed to authenticate"
                    name = ""
                    if "--name" in argv:
                        name = argv[argv.index("--name") + 1]
                    daemon_state["running"] = True
                    daemon_state["pid"] = 51515
                    daemon_state["inst"] = name or "auto-beacon-01"
                    return 0, f"Started remote-control daemon (pid 51515) as {daemon_state['inst']}\n", ""
                if argv[1:3] == ["remote-control", "stop"]:
                    daemon_state["running"] = False
                    daemon_state["pid"] = 0
                    daemon_state["inst"] = ""
                    return 0, "Stopped remote-control daemon\n", ""
                if argv[1:3] == ["remote-control", "status"]:
                    if daemon_state["running"]:
                        return (
                            0,
                            f"Daemon state = running\nDaemon pid = {daemon_state['pid']}\n"
                            f"Daemon status: running\nLogs: {log_path}\n"
                            f"Instance name: {daemon_state['inst']} (https://antigravity.google.com)\n",
                            "",
                        )
                    return (
                        0,
                        f"Daemon status: not running\nLogs: {log_path}\n"
                        f"Instance name: not assigned yet; assigned when the daemon starts\n",
                        "",
                    )
                if argv[:2] == ["launchctl", "list"]:
                    if daemon_state["running"]:
                        return 0, f'{{\n"PID" = {daemon_state["pid"]};\n"LastExitStatus" = 0;\n}}', ""
                    return 113, "", ""
                if argv[0] == "ps":
                    if daemon_state["running"]:
                        return 0, f"  {daemon_state['pid']} 1 00:05 32768 {fake_agy} remote-control\n", ""
                    return 1, "", ""
                return 1, "", ""

            mon = RemoteControlMonitor(
                agy_bin=fake_agy,
                log_path=log_path,
                cmd_runner=fake_runner,
                cache_ttl_sec=10.0,
                enable_probe=True,
            )

            # Validation rejects bad action & unsafe instance names
            bad_act = mon.toggle("restart")
            self.assertFalse(bad_act["ok"])
            self.assertEqual(bad_act["error"], "invalid_action")

            bad_name = mon.toggle("start", name="--inject-flag")
            self.assertFalse(bad_name["ok"])
            self.assertEqual(bad_name["error"], "invalid_name")

            bad_space = mon.toggle("start", name="bad name")
            self.assertFalse(bad_space["ok"])
            self.assertEqual(bad_space["error"], "invalid_name")

            # Wire into collector + HTTP handler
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
                remote_control_monitor=mon,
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
                status_code = int(head.splitlines()[0].decode("ascii").split()[1])
                return status_code, resp_body

            # 1. HTML includes remote-control widget + review quick-nav controls
            st_html, html_bytes = invoke_http("GET", "/")
            self.assertEqual(st_html, 200)
            html = html_bytes.decode("utf-8")
            self.assertIn('id="rc-header-widget"', html)
            self.assertIn('id="btn-rc-toggle"', html)
            self.assertIn('id="rev-float-nav"', html)
            self.assertIn('id="btn-rev-turn-order"', html)

            # 2. /api/stats contains remote_control
            st_stats, stats_bytes = invoke_http("GET", "/api/stats?window=5h")
            self.assertEqual(st_stats, 200)
            stats = json.loads(stats_bytes.decode("utf-8"))
            self.assertEqual(stats["remote_control"]["status"], "stopped")
            self.assertFalse(stats["remote_control"]["running"])

            # 3. POST /api/remote-control start with --session and --name
            st_start, start_bytes = invoke_http(
                "POST",
                "/api/remote-control",
                {"action": "start", "session": True, "name": "lab-m5"},
            )
            self.assertEqual(st_start, 200)
            start_res = json.loads(start_bytes.decode("utf-8"))
            self.assertTrue(start_res["ok"])
            self.assertTrue(start_res["remote_control"]["running"])
            self.assertEqual(start_res["remote_control"]["pid"], 51515)
            self.assertEqual(start_res["remote_control"]["instance_name"], "lab-m5")
            self.assertIn(
                [fake_agy, "remote-control", "start", "--session", "--name", "lab-m5"],
                daemon_state["invocations"],
            )

            # 4. GET /api/remote-control?refresh=1 reports running
            st_get, get_bytes = invoke_http("GET", "/api/remote-control?refresh=1")
            self.assertEqual(st_get, 200)
            get_res = json.loads(get_bytes.decode("utf-8"))
            self.assertEqual(get_res["remote_control"]["status"], "running")

            # 5. POST /api/remote-control stop turns daemon back off
            st_stop, stop_bytes = invoke_http(
                "POST",
                "/api/remote-control",
                {"action": "stop"},
            )
            self.assertEqual(st_stop, 200)
            stop_res = json.loads(stop_bytes.decode("utf-8"))
            self.assertTrue(stop_res["ok"])
            self.assertFalse(stop_res["remote_control"]["running"])
            self.assertEqual(stop_res["remote_control"]["status"], "stopped")

            # 6. POST invalid action -> 400; invalid name -> 400; command failure -> 500
            st_bad, _ = invoke_http("POST", "/api/remote-control", {"action": "bounce"})
            self.assertEqual(st_bad, 400)
            st_bad_name, _ = invoke_http(
                "POST",
                "/api/remote-control",
                {"action": "start", "name": "-bad"},
            )
            self.assertEqual(st_bad_name, 400)

            daemon_state["fail_next"] = True
            st_fail, fail_bytes = invoke_http("POST", "/api/remote-control", {"action": "start"})
            self.assertEqual(st_fail, 500)
            self.assertEqual(json.loads(fail_bytes.decode("utf-8")).get("error"), "command_failed")

    def test_cloud_webchannel_disconnect_detection_and_reconnect(self) -> None:
        # 1. Unit tests for lsof parsing and glog WebChannel/auth analysis
        lsof_sample = "\n".join(
            [
                "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME",
                "agy 21373 devuser 1w REG 1,18 62533 539 /tmp/logs/cli-20261205_020701.log",
                "agy 21373 devuser 12u IPv4 0x1 0t0 TCP 127.0.0.1:63290 (LISTEN)",
                "agy 21373 devuser 13u IPv4 0x2 0t0 TCP 127.0.0.1:63291 (LISTEN)",
            ]
        )
        parsed_lsof = RemoteControlMonitor.parse_lsof_output(0, lsof_sample)
        self.assertTrue(parsed_lsof["lsof_ok"])
        self.assertEqual(parsed_lsof["cli_log_path"], "/tmp/logs/cli-20261205_020701.log")
        self.assertEqual(parsed_lsof["outbound_conns"], 0)
        self.assertEqual(parsed_lsof["listen_ports"], ["127.0.0.1:63290", "127.0.0.1:63291"])

        lsof_connected = (
            lsof_sample
            + "\nagy 21373 devuser 31u IPv4 0x3 0t0 TCP 192.168.1.2:55110->198.51.100.20:443 (ESTABLISHED)"
        )
        self.assertEqual(RemoteControlMonitor.parse_lsof_output(0, lsof_connected)["outbound_conns"], 1)

        disconnected_log = "\n".join(
            [
                "I1205 02:07:07.941 228 auth_status_telemetry.go:58] [auth-status] rpc=has_auth_token has_token=true",
                "I1205 02:07:09.389 276 remote_control_v2.go:2249] [rc] Connection status: Connected",
                "I1205 03:10:12.041 292 mesh_routing.go:1161] Applying refreshed authorized key bundle",
                "I1205 03:10:23.932 43863 auth_status_telemetry.go:58] [auth-status] rpc=has_auth_token has_token=false",
                "I1205 03:10:23.932 44407 server.go:7135] Remote control disabled, stopping connection",
                "I1205 03:10:24.233 44492 remote_control_v2.go:1521] WebChannel OnClose callback triggered",
                "E1205 03:15:06.412 44892 errorreport.go:282] error getting token source: You are not logged into Antigravity.",
            ]
        )
        res_down = RemoteControlMonitor.analyze_cli_log(disconnected_log)
        self.assertFalse(res_down["cloud_connected"])
        self.assertEqual(res_down["cloud_state"], "auth_lost")
        self.assertEqual(res_down["last_disconnect_at"], "12-05 03:10:23")

        recovered_log = disconnected_log + "\n" + "\n".join(
            [
                "I1205 03:16:00.000 100 server.go:1750] Headless auth: authenticated as user@example.com",
                "I1205 03:16:01.000 101 remote_control_v2.go:2249] Connection status: Connected",
            ]
        )
        res_up = RemoteControlMonitor.analyze_cli_log(recovered_log)
        self.assertTrue(res_up["cloud_connected"])
        self.assertEqual(res_up["cloud_state"], "connected")

        # 2. Full end-to-end probe showing degraded when process alive + cloud WebChannel disconnected
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_agy = self._make_fake_agy(tmpdir)
            daemon_log = os.path.join(tmpdir, "daemon.log")
            cli_log = os.path.join(tmpdir, "cli-20261205_020701.log")
            with open(daemon_log, "w", encoding="utf-8") as f:
                f.write("Authenticated as developer@example.com\n")
            with open(cli_log, "w", encoding="utf-8") as f:
                f.write(disconnected_log + "\n")

            state = {"cloud_ok": False, "invocations": []}

            def runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
                state["invocations"].append(list(argv))
                if argv[1:3] == ["remote-control", "status"]:
                    return (
                        0,
                        f"Daemon state = running\nDaemon pid = 21373\nDaemon status: running\n"
                        f"Logs: {daemon_log}\nInstance name: local-beacon (https://antigravity.google.com/remote)\n",
                        "",
                    )
                if argv[1:3] == ["remote-control", "stop"]:
                    return 0, "Stopped\n", ""
                if argv[1:3] == ["remote-control", "start"]:
                    state["cloud_ok"] = True
                    with open(cli_log, "w", encoding="utf-8") as f:
                        f.write(recovered_log + "\n")
                    return 0, "Started\n", ""
                if argv[:2] == ["launchctl", "list"]:
                    return 0, '{\n"PID" = 21373;\n"LastExitStatus" = 0;\n}', ""
                if argv[0] == "ps":
                    return 0, f"  21373 1 01:10:00 65536 {fake_agy} remote-control serve\n", ""
                if argv[0] == "lsof":
                    extra = (
                        "\nagy 21373 user 31u IPv4 0x3 0t0 TCP 10.0.0.2:44312->198.51.100.10:443 (ESTABLISHED)"
                        if state["cloud_ok"]
                        else ""
                    )
                    return (
                        0,
                        f"agy 21373 user 1w REG 1,18 1024 1 {cli_log}\n"
                        f"agy 21373 user 12u IPv4 0x1 0t0 TCP 127.0.0.1:63290 (LISTEN){extra}\n",
                        "",
                    )
                return 1, "", ""

            mon = RemoteControlMonitor(
                agy_bin=fake_agy,
                log_path=daemon_log,
                cmd_runner=runner,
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
                remote_control_monitor=mon,
                enable_feishu_bridge=False,
            )
            collector.quota_fetcher._fetching = True
            stats = collector.collect(window="5h")
            rc = stats["remote_control"]
            self.assertEqual(rc["status"], "degraded")
            self.assertTrue(rc["running"])
            self.assertFalse(rc["cloud_connected"])
            self.assertEqual(rc["cloud_state"], "auth_lost")
            self.assertEqual(rc["outbound_conns"], 0)
            self.assertEqual(rc["cli_log_path"], cli_log)
            self.assertIn("You are not logged into Antigravity", "\n".join(rc["cli_log_tail"]))
            self.assertTrue(
                any(d.get("kind") == "remote_control_disconnected" for d in stats["diagnostics"])
            )

            # POST /api/remote-control restart reconnects via stop + start
            handler_cls = create_handler(collector)
            body_bytes = json.dumps({"action": "restart"}).encode("utf-8")
            raw_req = (
                f"POST /api/remote-control HTTP/1.1\r\n"
                f"Host: localhost\r\nContent-Type: application/json\r\n"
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
            self.assertEqual(int(head.splitlines()[0].decode("ascii").split()[1]), 200)
            res = json.loads(resp_body.decode("utf-8"))
            self.assertTrue(res["ok"])
            self.assertEqual(res["remote_control"]["status"], "running")
            self.assertTrue(res["remote_control"]["cloud_connected"])
            self.assertIn([fake_agy, "remote-control", "stop"], state["invocations"])
            self.assertIn([fake_agy, "remote-control", "start"], state["invocations"])


            self.assertIn([fake_agy, "remote-control", "stop"], state["invocations"])
            self.assertIn([fake_agy, "remote-control", "start"], state["invocations"])

    def test_auto_reconnect_debounce_recovery_feishu_queue_and_manual_stop_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_agy = self._make_fake_agy(tmpdir)
            daemon_log = os.path.join(tmpdir, "daemon.log")
            cli_log = os.path.join(tmpdir, "cli-20261205_040000.log")
            cfg_path = os.path.join(tmpdir, "rc_config.json")
            queue_dir = os.path.join(tmpdir, "feishu_queue")
            os.makedirs(queue_dir, exist_ok=True)
            wake_sock_path = os.path.join(tmpdir, "wake.sock")
            with open(wake_sock_path, "w", encoding="utf-8") as f:
                f.write("")

            with open(daemon_log, "w", encoding="utf-8") as f:
                f.write("Daemon ready\n")

            clock = [1796420000]
            sim = {
                "running": False,
                "pid": 0,
                "uptime": "00:10",
                "cloud_mode": "stopped",  # stopped | starting_then_ok | connected | auth_lost
                "start_polls": 0,
                "invocations": [],
            }

            def write_cli_log(mode: str) -> None:
                if mode == "connected":
                    txt = (
                        "I1205 04:00:01.000 101 auth.go:58] has_token=true\n"
                        "I1205 04:00:08.000 102 remote_control_v2.go:2249] Connection status: Connected\n"
                    )
                elif mode == "starting_then_ok":
                    txt = "I1205 04:10:01.000 101 server.go:100] Remote control enabled, starting connection\n"
                elif mode == "transient_disconnect":
                    txt = (
                        "I1205 04:00:01.000 101 auth.go:58] has_token=true\n"
                        "I1205 04:00:08.000 102 remote_control_v2.go:2249] Connection status: Connected\n"
                        "I1205 04:04:00.000 103 remote_control_v2.go:1521] WebChannel OnClose callback triggered\n"
                        "I1205 04:04:00.001 104 remote_control_v2.go:2384] Connection ended. Retrying immediately...\n"
                    )
                elif mode == "auth_lost":
                    txt = (
                        "I1205 04:00:08.000 102 remote_control_v2.go:2249] Connection status: Connected\n"
                        "I1205 04:05:00.000 200 auth_status_telemetry.go:58] rpc=has_auth_token has_token=false\n"
                        "I1205 04:05:00.100 201 server.go:7135] Remote control disabled, stopping connection\n"
                        "E1205 04:05:00.200 202 err.go:1] You are not logged into Antigravity. AIzaSyLEAKSHOULDREDACTED12345\n"
                    )
                else:
                    txt = ""
                with open(cli_log, "w", encoding="utf-8") as f:
                    f.write(txt)

            def fake_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
                sim["invocations"].append(list(argv))
                if argv[1:3] == ["remote-control", "start"]:
                    sim["running"] = True
                    sim["pid"] = 61001 if sim["pid"] == 0 else sim["pid"] + 1
                    sim["start_polls"] = 0
                    sim["cloud_mode"] = "starting_then_ok"
                    write_cli_log("starting_then_ok")
                    return 0, "Started\n", ""
                if argv[1:3] == ["remote-control", "stop"]:
                    sim["running"] = False
                    sim["cloud_mode"] = "stopped"
                    return 0, "Stopped\n", ""
                if argv[1:3] == ["remote-control", "status"]:
                    if sim["running"]:
                        return (
                            0,
                            f"Daemon state = running\nDaemon pid = {sim['pid']}\n"
                            f"Daemon status: running\nLogs: {daemon_log}\n"
                            f"Instance name: custom-host (https://antigravity.google.com/remote)\n",
                            "",
                        )
                    return 0, f"Daemon status: not running\nLogs: {daemon_log}\nInstance name: not assigned yet\n", ""
                if argv[:2] == ["launchctl", "list"]:
                    return (0, f'{{\n"PID" = {sim["pid"]};\n"LastExitStatus" = 0;\n}}', "") if sim["running"] else (113, "", "")
                if argv[0] == "ps":
                    if sim["running"]:
                        return 0, f"  {sim['pid']} 1 {sim['uptime']} 40960 {fake_agy} remote-control serve\n", ""
                    return 1, "", ""
                if argv[0] == "lsof" and sim["running"]:
                    if sim["cloud_mode"] == "starting_then_ok":
                        sim["start_polls"] += 1
                        if sim["start_polls"] >= 3:
                            sim["cloud_mode"] = "connected"
                            write_cli_log("connected")
                    est = (
                        f"\nagy {sim['pid']} user 31u IPv4 0x3 0t0 TCP 10.0.0.2:44312->198.51.100.10:443 (ESTABLISHED)"
                        if sim["cloud_mode"] == "connected"
                        else ""
                    )
                    return (
                        0,
                        f"agy {sim['pid']} user 1w REG 1,18 1024 1 {cli_log}\n"
                        f"agy {sim['pid']} user 12u IPv4 0x1 0t0 TCP 127.0.0.1:63290 (LISTEN){est}\n",
                        "",
                    )
                return 1, "", ""

            mon = RemoteControlMonitor(
                agy_bin=fake_agy,
                log_path=daemon_log,
                cmd_runner=fake_runner,
                cache_ttl_sec=60.0,
                enable_probe=True,
                config_path=cfg_path,
                feishu_queue_dir=queue_dir,
                feishu_wake_sock=wake_sock_path,
                sleep_fn=lambda s: clock.__setitem__(0, clock[0] + int(s)),
                time_fn=lambda: float(clock[0]),
            )

            # Default settings (On-Demand mode): auto_reconnect=False, feishu_notify=True
            st0 = mon.collect()
            self.assertFalse(st0["auto_reconnect"]["enabled"])
            self.assertTrue(st0["auto_reconnect"]["feishu_notify_enabled"])
            self.assertIn("按需待命", st0["state_label"])

            # Fast-return when disabled avoids spawning background subprocesses every tick
            inv_idle_before = len(sim["invocations"])
            r_disabled = mon.maybe_auto_reconnect(now_sec=clock[0])
            self.assertFalse(r_disabled["attempted"])
            self.assertEqual(r_disabled["skipped_reason"], "disabled")
            self.assertEqual(len(sim["invocations"]), inv_idle_before)

            # Opt-in to auto-reconnect supervision
            mon.update_config(auto_reconnect_enabled=True, feishu_notify_enabled=True)

            # Stopped daemon must NEVER auto-start
            r_stopped = mon.maybe_auto_reconnect(now_sec=clock[0])
            self.assertFalse(r_stopped["attempted"])
            self.assertEqual(r_stopped["skipped_reason"], "stopped")

            # Start manually with --session --name custom-host
            res_start = mon.toggle("start", session=True, name="custom-host")
            self.assertTrue(res_start["ok"])
            self.assertEqual(res_start["remote_control"]["auto_reconnect"]["last_start_options"], {"session": True, "name": "custom-host"})

            # Startup grace protects young process (<30s) even if auth_lost shows briefly
            sim["cloud_mode"] = "auth_lost"
            sim["uptime"] = "00:15"
            write_cli_log("auth_lost")
            r_grace = mon.maybe_auto_reconnect(now_sec=clock[0])
            self.assertEqual(r_grace["skipped_reason"], "startup_grace")

            # Past grace period: transient WebChannel disconnect uses 2-strike debounce before reconnecting
            sim["cloud_mode"] = "transient_disconnect"
            sim["uptime"] = "10:00"
            write_cli_log("transient_disconnect")
            clock[0] += 5
            r_strike1 = mon.maybe_auto_reconnect(now_sec=clock[0])
            self.assertEqual(r_strike1["skipped_reason"], "confirming")
            self.assertEqual(r_strike1["strikes"], 1)

            inv_before = len(sim["invocations"])
            clock[0] += 5
            with mock.patch("agy_dashboard.remote_control.socket.socket") as mock_sock_cls:
                r_rec = mon.maybe_auto_reconnect(now_sec=clock[0])
                mock_sock_cls.return_value.sendto.assert_called_once_with(b"1", wake_sock_path)
                mock_sock_cls.return_value.close.assert_called_once()
            self.assertTrue(r_rec["attempted"])
            self.assertTrue(r_rec["recovered"])
            self.assertTrue(r_rec["feishu_notified"])
            self.assertEqual(r_rec["remote_control"]["status"], "running")
            self.assertTrue(r_rec["remote_control"]["cloud_connected"])
            self.assertEqual(r_rec["remote_control"]["auto_reconnect"]["total_reconnects"], 1)

            # Verify preserved --session and --name args were replayed during auto-reconnect
            new_cmds = sim["invocations"][inv_before:]
            self.assertIn([fake_agy, "remote-control", "stop"], new_cmds)
            self.assertIn([fake_agy, "remote-control", "start", "--session", "--name", "custom-host"], new_cmds)

            # Verify notify_*.json was written cleanly (no secrets) & wake.sock received DGRAM ping
            q_files = [fn for fn in os.listdir(queue_dir) if fn.startswith("notify_") and fn.endswith(".json")]
            self.assertEqual(len(q_files), 1)
            with open(os.path.join(queue_dir, q_files[0]), "r", encoding="utf-8") as f:
                notice = json.load(f)
            self.assertEqual(notice["schema"], "agy_system_notice_v1")
            self.assertEqual(notice["kind"], "remote_control_reconnected")
            self.assertEqual(notice["severity"], "info")

            # Terminal auth_lost & SetWIFProvider("") wipe trigger IMMEDIATELY in 1 strike (no 2-strike lag)
            sim["cloud_mode"] = "auth_lost"
            write_cli_log("auth_lost")
            clock[0] += 400  # past RELAPSE_WINDOW_SEC & Feishu cooldown
            with mock.patch("agy_dashboard.remote_control.socket.socket"):
                r_auth = mon.maybe_auto_reconnect(now_sec=clock[0])
            self.assertTrue(r_auth["attempted"])
            self.assertEqual(r_auth["issue"], "auth_lost")
            self.assertTrue(r_auth["recovered"])
            self.assertEqual(r_auth["remote_control"]["auto_reconnect"]["total_reconnects"], 2)

            with open(cli_log, "w", encoding="utf-8") as f:
                f.write(
                    "I1205 04:00:01.000 101 auth.go:58] has_token=true\n"
                    "I1205 04:00:08.000 102 remote_control_v2.go:2249] Connection status: Connected\n"
                    'I1205 04:40:00.000 103 auth_provider.go:1616] [AuthProvider] SetWIFProvider called with wifProvider: ""\n'
                    "I1205 04:40:00.001 104 server.go:7135] Remote control disabled, stopping connection\n"
                )
            clock[0] += 400
            with mock.patch("agy_dashboard.remote_control.socket.socket"):
                r_wif = mon.maybe_auto_reconnect(now_sec=clock[0])
            self.assertTrue(r_wif["attempted"])
            self.assertEqual(r_wif["issue"], "auth_lost")
            self.assertTrue(r_wif["recovered"])

            # Verify no secret leaks across all emitted notices
            notice_chunks: list[str] = []
            for fn in os.listdir(queue_dir):
                if fn.startswith("notify_") and fn.endswith(".json"):
                    with open(os.path.join(queue_dir, fn), "r", encoding="utf-8") as nf:
                        notice_chunks.append(nf.read())
            self.assertNotIn("AIzaSyLEAKSHOULDREDACTED12345", "".join(notice_chunks))

            # Manual stop prevents auto-revival and sets user_stopped=True
            res_stop = mon.toggle("stop")
            self.assertTrue(res_stop["ok"])
            self.assertTrue(res_stop["remote_control"]["auto_reconnect"]["user_stopped"])
            clock[0] += 60
            r_after_stop = mon.maybe_auto_reconnect(now_sec=clock[0])
            self.assertFalse(r_after_stop["attempted"])
            self.assertEqual(r_after_stop["skipped_reason"], "stopped")

            # Config persists across reload
            mon_reloaded = RemoteControlMonitor(
                agy_bin=fake_agy,
                log_path=daemon_log,
                cmd_runner=fake_runner,
                enable_probe=True,
                config_path=cfg_path,
            )
            snap = mon_reloaded.collect()["auto_reconnect"]
            self.assertEqual(snap["total_reconnects"], 3)
            self.assertTrue(snap["user_stopped"])
            self.assertEqual(snap["last_start_options"], {"session": True, "name": "custom-host"})

    def test_auto_reconnect_backoff_circuit_breaker_and_reset_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_agy = self._make_fake_agy(tmpdir)
            daemon_log = os.path.join(tmpdir, "daemon.log")
            cli_log = os.path.join(tmpdir, "cli-20261205_050000.log")
            cfg_path = os.path.join(tmpdir, "rc_config.json")
            queue_dir = os.path.join(tmpdir, "feishu_queue")
            os.makedirs(queue_dir, exist_ok=True)
            with open(daemon_log, "w", encoding="utf-8") as f:
                f.write("Daemon ready\n")

            clock = [1796430000]
            sim = {"running": True, "pid": 71001, "force_ok": False, "attempts": 0}

            def write_cli_log(ok: bool) -> None:
                with open(cli_log, "w", encoding="utf-8") as f:
                    if ok:
                        f.write(
                            "I1205 05:00:01.000 100 auth.go:58] has_token=true\n"
                            "I1205 05:00:08.000 101 remote_control_v2.go:2249] Connection status: Connected\n"
                        )
                    else:
                        f.write(
                            "I1205 05:00:01.000 100 auth.go:58] has_token=false\n"
                            "I1205 05:00:02.000 101 server.go:7135] Remote control disabled, stopping connection\n"
                            "E1205 05:00:02.100 102 err.go:1] You are not logged into Antigravity. sk-FAILSECRET1234567890\n"
                        )

            write_cli_log(False)

            def runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
                if argv[1:3] == ["remote-control", "stop"]:
                    return 0, "Stopped\n", ""
                if argv[1:3] == ["remote-control", "start"]:
                    sim["attempts"] += 1
                    sim["pid"] += 1
                    write_cli_log(sim["force_ok"])
                    return 0, "Started\n", ""
                if argv[1:3] == ["remote-control", "status"]:
                    return (
                        0,
                        f"Daemon state = running\nDaemon pid = {sim['pid']}\nDaemon status: running\n"
                        f"Logs: {daemon_log}\nInstance name: lab-node (https://antigravity.google.com/remote)\n",
                        "",
                    )
                if argv[:2] == ["launchctl", "list"]:
                    return 0, f'{{\n"PID" = {sim["pid"]};\n"LastExitStatus" = 0;\n}}', ""
                if argv[0] == "ps":
                    return 0, f"  {sim['pid']} 1 05:00 32768 {fake_agy} remote-control serve\n", ""
                if argv[0] == "lsof":
                    est = (
                        f"\nagy {sim['pid']} user 31u IPv4 0x3 0t0 TCP 10.0.0.2:44312->198.51.100.10:443 (ESTABLISHED)"
                        if sim["force_ok"]
                        else ""
                    )
                    return (
                        0,
                        f"agy {sim['pid']} user 1w REG 1,18 1024 1 {cli_log}\n"
                        f"agy {sim['pid']} user 12u IPv4 0x1 0t0 TCP 127.0.0.1:63290 (LISTEN){est}\n",
                        "",
                    )
                return 1, "", ""

            mon = RemoteControlMonitor(
                agy_bin=fake_agy,
                log_path=daemon_log,
                cmd_runner=runner,
                cache_ttl_sec=60.0,
                enable_probe=True,
                config_path=cfg_path,
                feishu_queue_dir=queue_dir,
                sleep_fn=lambda s: clock.__setitem__(0, clock[0] + int(s)),
                time_fn=lambda: float(clock[0]),
            )

            # Enable opt-in auto-reconnect before testing exponential backoff + circuit breaker
            mon.update_config(auto_reconnect_enabled=True, feishu_notify_enabled=True)

            # Fail 5 consecutive attempts obeying exponential backoff [30, 120, 300, 600] (1-strike for auth_lost)
            expected_waits = [30, 120, 300, 600]
            for i in range(5):
                clock[0] += 5
                res_fail = mon.maybe_auto_reconnect(now_sec=clock[0])
                self.assertTrue(res_fail["attempted"])
                self.assertFalse(res_fail["recovered"])
                ar = res_fail["remote_control"]["auto_reconnect"]
                self.assertEqual(ar["consecutive_failures"], i + 1)
                if i < 4:
                    self.assertFalse(ar["circuit_open"])
                    self.assertEqual(ar["backoff_sec"], expected_waits[i])
                    # Probe mid-backoff must skip cleanly
                    mid_res = mon.maybe_auto_reconnect(now_sec=clock[0] + 10)
                    self.assertEqual(mid_res["skipped_reason"], "backoff")
                    clock[0] = ar["next_retry_at"]
                else:
                    self.assertTrue(ar["circuit_open"])
                    self.assertTrue(res_fail["feishu_notified"])

            # Circuit breaker prevents further reconnect spam
            calls_at_trip = sim["attempts"]
            clock[0] += 1000
            r_open = mon.maybe_auto_reconnect(now_sec=clock[0])
            self.assertFalse(r_open["attempted"])
            self.assertEqual(r_open["skipped_reason"], "circuit_open")
            self.assertEqual(sim["attempts"], calls_at_trip)

            # Feishu circuit-open alert queued with redaction
            q_files = sorted(fn for fn in os.listdir(queue_dir) if fn.startswith("notify_") and fn.endswith(".json"))
            self.assertEqual(len(q_files), 1)
            with open(os.path.join(queue_dir, q_files[0]), "r", encoding="utf-8") as f:
                b_notice = json.load(f)
            self.assertEqual(b_notice["kind"], "remote_control_circuit_open")
            self.assertEqual(b_notice["severity"], "error")
            self.assertEqual(b_notice["details"]["consecutive_failures"], 5)
            self.assertNotIn("sk-FAILSECRET1234567890", json.dumps(b_notice))

            # Wire into collector + HTTP API: diagnostics & config toggle & reset_breaker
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
                remote_control_monitor=mon,
                enable_feishu_bridge=False,
            )
            collector.quota_fetcher._fetching = True
            stats = collector.collect(window="5h")
            rc_diag = [d for d in stats["diagnostics"] if d.get("kind") == "remote_control_disconnected"]
            self.assertTrue(rc_diag and "熔断" in rc_diag[0]["title"])

            handler_cls = create_handler(collector)

            def post_rc(payload: dict) -> tuple[int, dict]:
                body_bytes = json.dumps(payload).encode("utf-8")
                raw_req = (
                    f"POST /api/remote-control HTTP/1.1\r\n"
                    f"Host: localhost\r\nContent-Type: application/json\r\n"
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
                return int(head.splitlines()[0].decode("ascii").split()[1]), json.loads(resp_body.decode("utf-8"))

            # Toggle settings via HTTP API
            st_cfg, res_cfg = post_rc(
                {"action": "set_auto_reconnect", "auto_reconnect_enabled": False, "feishu_notify_enabled": False}
            )
            self.assertEqual(st_cfg, 200)
            self.assertFalse(res_cfg["remote_control"]["auto_reconnect"]["enabled"])
            self.assertFalse(res_cfg["remote_control"]["auto_reconnect"]["feishu_notify_enabled"])

            # Disabled -> maybe_auto_reconnect stays inactive even when re-probed
            sim["force_ok"] = False
            st_re_on, _ = post_rc({"action": "set_auto_reconnect", "auto_reconnect_enabled": True})
            self.assertEqual(st_re_on, 200)

            # Reset breaker + reconnect after issue resolved -> clears breaker & connects
            sim["force_ok"] = True
            st_rst, res_rst = post_rc({"action": "reset_breaker", "reconnect": True})
            self.assertEqual(st_rst, 200)
            self.assertTrue(res_rst["ok"])
            self.assertEqual(res_rst["remote_control"]["status"], "running")
            self.assertTrue(res_rst["remote_control"]["cloud_connected"])
            self.assertFalse(res_rst["remote_control"]["auto_reconnect"]["circuit_open"])
            self.assertEqual(res_rst["remote_control"]["auto_reconnect"]["consecutive_failures"], 0)

            # Idempotent On-Demand connect & disconnect actions
            st_conn_idem, res_conn_idem = post_rc({"action": "connect"})
            self.assertEqual(st_conn_idem, 200)
            self.assertTrue(res_conn_idem["ok"])
            self.assertTrue(res_conn_idem["already_connected"])

            st_disc, res_disc = post_rc({"action": "disconnect"})
            self.assertEqual(st_disc, 200)
            self.assertTrue(res_disc["ok"])
            self.assertTrue(res_disc["remote_control"]["auto_reconnect"]["user_stopped"])

            st_conn_fresh, res_conn_fresh = post_rc({"action": "connect"})
            self.assertEqual(st_conn_fresh, 200)
            self.assertTrue(res_conn_fresh["ok"])
            self.assertEqual(res_conn_fresh["remote_control"]["status"], "running")


if __name__ == "__main__":
    unittest.main()
