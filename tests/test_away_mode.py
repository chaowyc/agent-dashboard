"""Unit and HTTP integration tests for Away Mode ('离开一会')."""

from __future__ import annotations

from datetime import datetime
import fcntl
import glob
import io
import json
import os
import tempfile
import unittest

from agy_dashboard.away_mode import AwayModeManager
from agy_dashboard.collector import AgyTokenCollector
from agy_dashboard.feishu_bridge import FeishuBridgeMonitor
from agy_dashboard.remote_control import RemoteControlMonitor
from agy_dashboard.server import create_handler


class _FakeTime:
    def __init__(self, initial: float = 1796500000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.now += float(sec)


def _make_rc_fixture(tmpdir: str, sim: dict, clk: _FakeTime | None = None) -> RemoteControlMonitor:
    fake_bin = os.path.join(tmpdir, "agy")
    with open(fake_bin, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod(fake_bin, 0o755)
    log_path = os.path.join(tmpdir, "remote-control.log")
    with open(log_path, "w", encoding="utf-8") as f:
        f.write("ready\n")
    cli_log_dir = os.path.join(tmpdir, "cli_logs")
    os.makedirs(cli_log_dir, exist_ok=True)
    cli_log_path = os.path.join(cli_log_dir, "cli-20261205_040000.log")
    with open(cli_log_path, "w", encoding="utf-8") as f:
        f.write("I1205 04:00:00.000 1 wc] Connection status: Connected\n")
    sim["cli_log_path"] = cli_log_path

    def fake_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
        sim["rc_calls"].append(list(argv))
        if argv[0] == fake_bin and argv[1] == "remote-control":
            sub = argv[2]
            if sub == "status":
                st = "running" if sim["rc_running"] else "stopped"
                status_line = "Daemon status: Running" if sim["rc_running"] else "Daemon status: not running"
                pid_line = f"Daemon pid = {sim['rc_pid']}\n" if sim["rc_running"] else ""
                inst = sim.get("instance_name", "away-mac.local") if sim["rc_running"] else "not assigned yet"
                return 0, (
                    f"Daemon state = {st}\n"
                    f"{status_line}\n"
                    f"{pid_line}"
                    f"Logs: {log_path}\n"
                    f"Instance name: {inst} (https://antigravity.google/remote)\n"
                ), ""
            if sub == "start":
                sim["rc_running"] = True
                sim["rc_cloud"] = True
                return 0, "Started remote-control daemon\n", ""
            if sub == "stop":
                sim["rc_running"] = False
                return 0, "Stopped remote-control daemon\n", ""
        if argv[:2] == ["launchctl", "list"]:
            if sim["rc_running"]:
                return 0, f'{{\n"PID" = {sim["rc_pid"]};\n"LastExitStatus" = 0;\n}}', ""
            return 113, "", "Could not find service"
        if argv[0] == "ps":
            if sim["rc_running"]:
                return 0, f"  {sim['rc_pid']} 1 00:15:00 32768 {fake_bin} remote-control serve\n", ""
            return 1, "", ""
        if argv[0] == "lsof":
            extra = (
                f"agy {sim['rc_pid']} user 31u IPv4 0x3 0t0 TCP 10.0.0.2:44312->198.51.100.10:443 (ESTABLISHED)\n"
                if (sim["rc_running"] and sim["rc_cloud"])
                else ""
            )
            return 0, (
                f"COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
                f"agy {sim['rc_pid']} user 1w REG 1,18 1024 1 {cli_log_path}\n"
                f"agy {sim['rc_pid']} user 12u IPv4 0x1 0t0 TCP 127.0.0.1:63290 (LISTEN)\n"
                f"{extra}"
            ), ""
        return 1, "", "unexpected"

    mon = RemoteControlMonitor(
        agy_bin=fake_bin,
        log_path=log_path,
        cmd_runner=fake_runner,
        cache_ttl_sec=60.0,
        enable_probe=True,
        config_path=os.path.join(tmpdir, "rc_config.json"),
        feishu_queue_dir=os.path.join(tmpdir, "feishu_queue"),
        feishu_wake_sock="",
        sleep_fn=clk.sleep if clk is not None else None,
        time_fn=clk,
    )
    return mon


def _make_fb_fixture(tmpdir: str, sim: dict) -> FeishuBridgeMonitor:
    bdir = os.path.join(tmpdir, "feishu_bridge")
    os.makedirs(os.path.join(bdir, "logs"), exist_ok=True)
    os.makedirs(os.path.join(bdir, "run"), exist_ok=True)
    os.makedirs(os.path.join(bdir, "sessions"), exist_ok=True)

    cli_bin = os.path.join(bdir, "agy-feishu")
    with open(cli_bin, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod(cli_bin, 0o755)
    with open(os.path.join(bdir, "bridge_daemon.py"), "w", encoding="utf-8") as f:
        f.write("# stub\n")
    with open(os.path.join(bdir, "config.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "brand": "feishu",
                "app_id": "cli_test1234567890",
                "app_secret": "SECRET_FEISHU_SHOULD_NOT_LEAK",
                "allowed_open_ids": ["ou_owner1234567890"],
                "owner_chat_id": "oc_ownerchat123456",
            },
            f,
        )
    with open(os.path.join(bdir, "run", "bridge.lock"), "w", encoding="utf-8") as f:
        f.write(f"{sim['fb_pid']}\n")
    if sim.get("stay_awake"):
        with open(os.path.join(bdir, "run", "caffeinate.pid"), "w", encoding="utf-8") as f:
            f.write(f"{sim['caff_pid']}\n")
    with open(os.path.join(bdir, "logs", "bridge.log"), "w", encoding="utf-8") as f:
        f.write(
            "[agy-feishu] [2026-12-05 04:00:00] [INFO] Starting agy-feishu-bridge\n"
            "[agy-feishu] [2026-12-05 04:00:01] [INFO] connected to wss://msg-frontier.feishu.cn/ws/v2 [conn_id=12345]\n"
        )

    def fake_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
        sim["fb_calls"].append(list(argv))
        if argv[0] == cli_bin:
            sub = argv[1:]
            if sub == ["start"] or sub == ["restart"]:
                sim["fb_running"] = True
                return 0, "Started feishu bridge\n", ""
            if sub == ["stop"]:
                sim["fb_running"] = False
                return 0, "Stopped feishu bridge\n", ""
            if sub == ["stayawake", "on"]:
                sim["stay_awake"] = True
                with open(os.path.join(bdir, "run", "caffeinate.pid"), "w", encoding="utf-8") as f:
                    f.write(f"{sim['caff_pid']}\n")
                return 0, "StayAwake ON\n", ""
            if sub == ["stayawake", "off"]:
                sim["stay_awake"] = False
                cp = os.path.join(bdir, "run", "caffeinate.pid")
                if os.path.exists(cp):
                    os.unlink(cp)
                return 0, "StayAwake OFF\n", ""
        if argv[:2] == ["launchctl", "list"]:
            if sim["fb_running"]:
                return 0, f'{{\n"PID" = {sim["fb_pid"]};\n"LastExitStatus" = 0;\n}}', ""
            return 113, "", "Could not find service"
        if argv[0] == "ps":
            qpid = int(argv[2])
            if qpid == sim["fb_pid"] and sim["fb_running"]:
                return 0, f"  {sim['fb_pid']} 1 00:20:00 40960 python3 bridge_daemon.py\n", ""
            if qpid == sim["caff_pid"] and sim["stay_awake"]:
                return 0, f"  {sim['caff_pid']} 1 00:05:00 1024 /usr/bin/caffeinate -dimsu\n", ""
            return 1, "", ""
        return 1, "", "unexpected"

    return FeishuBridgeMonitor(
        bridge_dir=bdir,
        cmd_runner=fake_runner,
        cache_ttl_sec=60.0,
        enable_probe=True,
    )


def _read_queue(qdir: str) -> list[dict]:
    items = []
    for p in sorted(glob.glob(os.path.join(qdir, "notify_*.json"))):
        with open(p, "r", encoding="utf-8") as f:
            items.append(json.load(f))
    return items


def _clear_queue(qdir: str) -> None:
    for p in glob.glob(os.path.join(qdir, "notify_*.json")):
        os.unlink(p)


class AwayModeTestCase(unittest.TestCase):
    def test_enter_heals_services_persists_state_and_restores_on_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            clk = _FakeTime(1796501000.0)
            qdir = os.path.join(tmpdir, "feishu_bridge", "queue")
            os.makedirs(qdir, exist_ok=True)
            sim = {
                "rc_running": False,
                "rc_cloud": False,
                "rc_pid": 81001,
                "rc_calls": [],
                "fb_running": False,
                "fb_pid": 82001,
                "stay_awake": False,
                "caff_pid": 83001,
                "fb_calls": [],
                "on_ac": True,
            }
            rc_mon = _make_rc_fixture(tmpdir, sim, clk)
            fb_mon = _make_fb_fixture(tmpdir, sim)
            rc_mon.update_config(auto_reconnect_enabled=False, feishu_notify_enabled=False)

            cfg_path = os.path.join(tmpdir, "away_config.json")
            mgr = AwayModeManager(
                remote_control_monitor=rc_mon,
                feishu_bridge_monitor=fb_mon,
                config_path=cfg_path,
                feishu_queue_dir=qdir,
                feishu_wake_sock="",
                enable_probe=True,
                power_probe_fn=lambda: {
                    "on_ac": sim["on_ac"],
                    "source": "ac" if sim["on_ac"] else "battery",
                    "battery_pct": 98,
                    "label": "已接通电源 (AC · 电量 98%)" if sim["on_ac"] else "电池供电 (98%)",
                },
                sleep_fn=clk.sleep,
                time_fn=clk,
            )

            # Non-healing check before leaving keeps services untouched
            chk = mgr.check()
            self.assertEqual(chk["away_mode"]["checklist"]["overall"], "idle")
            self.assertFalse(sim["stay_awake"])
            self.assertFalse(sim["rc_running"])

            # Default On-Demand Away Mode -> heals StayAwake & Feishu, leaves stopped Remote calmly idle
            res_enter = mgr.enter()
            self.assertTrue(res_enter["ok"])
            self.assertFalse(res_enter["already_enabled"])
            self.assertTrue(res_enter["feishu_confirmation_sent"])
            self.assertTrue(sim["stay_awake"])
            self.assertFalse(sim["rc_running"])
            self.assertTrue(sim["fb_running"])

            snap = res_enter["away_mode"]
            self.assertTrue(snap["enabled"])
            self.assertFalse(snap["config"]["auto_heal_remote"])
            self.assertEqual(snap["checklist"]["overall"], "ok")
            by_id = {c["id"]: c for c in snap["checklist"]["checks"]}
            self.assertEqual(by_id["stayawake"]["status"], "pass")
            self.assertEqual(by_id["power"]["status"], "pass")
            self.assertEqual(by_id["remote"]["status"], "idle")
            self.assertEqual(by_id["feishu"]["status"], "pass")
            self.assertEqual(by_id["approvals"]["status"], "pass")

            # Verify config persisted with 0600 and reloaded cleanly
            self.assertEqual(os.stat(cfg_path).st_mode & 0o777, 0o600)
            reloaded = AwayModeManager(
                remote_control_monitor=rc_mon,
                feishu_bridge_monitor=fb_mon,
                config_path=cfg_path,
                feishu_queue_dir=qdir,
                feishu_wake_sock="",
                enable_probe=True,
                time_fn=clk,
            )
            self.assertTrue(reloaded.is_enabled())

            # Verify Feishu away_mode_enabled notice emitted with checklist & zero secret leak
            notices = _read_queue(qdir)
            self.assertEqual(len(notices), 1)
            n_on = notices[0]
            self.assertEqual(n_on["kind"], "away_mode_enabled")
            self.assertEqual(n_on["details"]["overall"], "ok")
            self.assertIn("锁屏防休眠", n_on["details"]["checks_text"])
            self.assertNotIn("SECRET_FEISHU_SHOULD_NOT_LEAK", json.dumps(n_on))
            _clear_queue(qdir)

            # Battery warning surfaces in checklist if unplugged while away; stopped Remote does NOT emit false warning
            sim["on_ac"] = False
            tick = mgr.monitor_tick(now_sec=int(clk.now))
            self.assertIsNotNone(tick)
            self.assertFalse(tick["remote_warn"])
            clk.now += 60.0
            tick2 = mgr.monitor_tick(now_sec=int(clk.now))
            self.assertFalse(tick2["remote_warn"])
            self.assertEqual(mgr.get_snapshot()["checklist"]["overall"], "warn")
            self.assertEqual(_read_queue(qdir), [])

            # Advance time & exit -> restores StayAwake OFF & sends return summary
            clk.now += 615.0
            res_exit = mgr.exit()
            self.assertTrue(res_exit["ok"])
            self.assertTrue(res_exit["was_enabled"])
            self.assertTrue(res_exit["stayawake_restored"])
            self.assertFalse(sim["stay_awake"])
            self.assertFalse(res_exit["away_mode"]["enabled"])
            rc_cfg_after = rc_mon.collect(force_refresh=True)["auto_reconnect"]
            self.assertFalse(rc_cfg_after["enabled"])
            self.assertFalse(rc_cfg_after["feishu_notify_enabled"])

            notices_off = _read_queue(qdir)
            self.assertEqual(len(notices_off), 1)
            self.assertEqual(notices_off[0]["kind"], "away_mode_disabled")
            self.assertGreaterEqual(notices_off[0]["details"]["duration_sec"], 600)

            # Opt-in auto_heal_remote=True starts Remote + restores previous config on exit
            _clear_queue(qdir)
            sim["on_ac"] = True
            mgr.update_config(auto_heal_remote=True)
            res_opt = mgr.enter()
            self.assertTrue(res_opt["ok"])
            self.assertTrue(sim["rc_running"])
            by_opt = {c["id"]: c for c in res_opt["away_mode"]["checklist"]["checks"]}
            self.assertEqual(by_opt["remote"]["status"], "pass")
            self.assertTrue(rc_mon.collect(force_refresh=True)["auto_reconnect"]["enabled"])
            mgr.exit()
            rc_cfg_restored = rc_mon.collect(force_refresh=True)["auto_reconnect"]
            self.assertFalse(rc_cfg_restored["enabled"])
            self.assertFalse(rc_cfg_restored["feishu_notify_enabled"])

    def test_strong_pending_approvals_escalation_and_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            clk = _FakeTime(1796502000.0)
            qdir = os.path.join(tmpdir, "feishu_bridge", "queue")
            os.makedirs(qdir, exist_ok=True)
            sim = {
                "rc_running": True,
                "rc_cloud": True,
                "rc_pid": 81002,
                "rc_calls": [],
                "fb_running": True,
                "fb_pid": 82002,
                "stay_awake": True,  # Already ON beforehand
                "caff_pid": 83002,
                "fb_calls": [],
            }
            rc_mon = _make_rc_fixture(tmpdir, sim, clk)
            fb_mon = _make_fb_fixture(tmpdir, sim)
            mgr = AwayModeManager(
                remote_control_monitor=rc_mon,
                feishu_bridge_monitor=fb_mon,
                config_path=os.path.join(tmpdir, "away.json"),
                feishu_queue_dir=qdir,
                feishu_wake_sock="",
                enable_probe=True,
                power_probe_fn=lambda: {"on_ac": True, "source": "ac", "battery_pct": 100, "label": "AC"},
                sleep_fn=clk.sleep,
                time_fn=clk,
            )

            pend_item = {
                "conv_id": "aaaaaaaa-bbbb-cccc-dddd-111111111111",
                "root_id": "aaaaaaaa-bbbb-cccc-dddd-111111111111",
                "short_id": "aaaaaaaa",
                "title": "Run pytest suite",
                "cwd": "/tmp/demo-proj",
                "workspace_short": "demo-proj",
                "tool_name": "run_command",
                "step_idx": 14,
                "surfaced_at": int(clk.now) - 10,
                "wait_sec": 10,
            }

            # Not enabled yet -> silent
            self.assertEqual(mgr.process_pending_approvals([pend_item], now_sec=int(clk.now)), 0)
            self.assertEqual(_read_queue(qdir), [])

            mgr.update_config(approval_repeat_sec=60, approval_max_repeats=2)
            res_on = mgr.enter(pending_approvals=[pend_item])
            self.assertTrue(res_on["ok"])
            # Expect both away_mode_enabled and away_pending_approval immediately
            q_init = _read_queue(qdir)
            self.assertEqual([x["kind"] for x in q_init], ["away_mode_enabled", "away_pending_approval"])
            self.assertEqual(q_init[1]["details"]["remind_count"], 1)
            self.assertEqual(q_init[1]["severity"], "error")
            self.assertEqual(q_init[1]["dedupe_key"], "away_appr:aaaaaaaa-bbbb-cccc-dddd-111111111111:14:r1")
            _clear_queue(qdir)

            # Within repeat window (30s < 60s) -> suppressed
            clk.now += 30.0
            self.assertEqual(mgr.process_pending_approvals([pend_item], now_sec=int(clk.now)), 0)

            # After repeat_sec (65s >= 60s) -> 2nd urgent reminder emitted
            clk.now += 35.0
            self.assertEqual(mgr.process_pending_approvals([pend_item], now_sec=int(clk.now)), 1)
            q_rep = _read_queue(qdir)
            self.assertEqual(len(q_rep), 1)
            self.assertEqual(q_rep[0]["details"]["remind_count"], 2)
            self.assertIn("第2次", q_rep[0]["title"])
            _clear_queue(qdir)

            # Capped at approval_max_repeats=2 -> no 3rd repeat
            clk.now += 120.0
            self.assertEqual(mgr.process_pending_approvals([pend_item], now_sec=int(clk.now)), 0)

            # Resolving pending item clears tracking cleanly; exit leaves StayAwake ON since it was ON prior
            self.assertEqual(mgr.process_pending_approvals([], now_sec=int(clk.now)), 0)
            res_exit = mgr.exit()
            self.assertFalse(res_exit["stayawake_restored"])
            self.assertTrue(sim["stay_awake"])

    def test_manual_override_unexpected_death_heal_and_persistent_remote_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            clk = _FakeTime(1796503000.0)
            qdir = os.path.join(tmpdir, "feishu_bridge", "queue")
            os.makedirs(qdir, exist_ok=True)
            sim = {
                "rc_running": True,
                "rc_cloud": True,
                "rc_pid": 81003,
                "rc_calls": [],
                "fb_running": True,
                "fb_pid": 82003,
                "stay_awake": False,
                "caff_pid": 83003,
                "fb_calls": [],
            }
            rc_mon = _make_rc_fixture(tmpdir, sim, clk)
            fb_mon = _make_fb_fixture(tmpdir, sim)
            mgr = AwayModeManager(
                remote_control_monitor=rc_mon,
                feishu_bridge_monitor=fb_mon,
                config_path=os.path.join(tmpdir, "away.json"),
                feishu_queue_dir=qdir,
                feishu_wake_sock="",
                enable_probe=True,
                power_probe_fn=lambda: {"on_ac": True, "source": "ac", "battery_pct": 100, "label": "AC"},
                sleep_fn=clk.sleep,
                time_fn=clk,
            )

            mgr.enter()
            _clear_queue(qdir)

            # Simulate unexpected caffeinate crash -> monitor_tick heals it
            sim["stay_awake"] = False
            t1 = mgr.monitor_tick(now_sec=int(clk.now))
            self.assertIsNotNone(t1)
            self.assertTrue(t1["stay_healed"])
            self.assertTrue(sim["stay_awake"])

            # Simulate explicit user StayAwake OFF -> monitor_tick respects override & marks warn
            mgr.note_manual_stayawake_toggle("stayawake_off")
            sim["stay_awake"] = False
            t2 = mgr.monitor_tick(now_sec=int(clk.now))
            self.assertFalse(t2["stay_healed"])
            self.assertFalse(sim["stay_awake"])
            by_id = {c["id"]: c for c in mgr.get_snapshot()["checklist"]["checks"]}
            self.assertEqual(by_id["stayawake"]["status"], "warn")

            # Persistent Remote disconnect -> emits away_health_warning after REMOTE_WARN_PERSIST_SEC,
            # then enforces ~2.5h (9000s) cooldown even across restarts to avoid Feishu bot rate limits
            cli_log = sim["cli_log_path"]
            with open(cli_log, "a", encoding="utf-8") as f:
                f.write("E1205 04:01:00.000 1 wc] WebChannel OnClose callback triggered\n")
            sim["rc_cloud"] = False
            rc_mon._cached = None
            rc_mon._cached_at = 0.0
            t_rc1 = mgr.monitor_tick(now_sec=int(clk.now))
            self.assertFalse(t_rc1["remote_warn"])  # Debounced first check

            clk.now += 50.0
            t_rc2 = mgr.monitor_tick(now_sec=int(clk.now))
            self.assertTrue(t_rc2["remote_warn"])
            notices = _read_queue(qdir)
            self.assertEqual([n["kind"] for n in notices], ["away_health_warning"])
            _clear_queue(qdir)

            # 1 hour later -> still within 2.5h cooldown -> suppressed
            clk.now += 3600.0
            t_rc3 = mgr.monitor_tick(now_sec=int(clk.now))
            self.assertFalse(t_rc3["remote_warn"])
            self.assertEqual(_read_queue(qdir), [])

            # Reload manager at +2h (< 9000s) -> persisted last_remote_warn_at still suppresses spam after restart
            mgr_reloaded = AwayModeManager(
                remote_control_monitor=rc_mon,
                feishu_bridge_monitor=fb_mon,
                config_path=os.path.join(tmpdir, "away.json"),
                feishu_queue_dir=qdir,
                feishu_wake_sock="",
                enable_probe=True,
                power_probe_fn=lambda: {"on_ac": True, "source": "ac", "battery_pct": 100, "label": "AC"},
                sleep_fn=clk.sleep,
                time_fn=clk,
            )
            clk.now += 3600.0
            t_rc4_re = mgr_reloaded.monitor_tick(now_sec=int(clk.now))
            self.assertIsNotNone(t_rc4_re)  # first tick after restart starts fresh down_since debounce
            clk.now += 60.0
            t_rc5_re = mgr_reloaded.monitor_tick(now_sec=int(clk.now))
            self.assertFalse(t_rc5_re["remote_warn"])
            self.assertEqual(_read_queue(qdir), [])

            # Once elapsed >= REMOTE_WARN_COOLDOWN_SEC (9000s), emits next warning cleanly
            clk.now += 1900.0
            t_rc6 = mgr_reloaded.monitor_tick(now_sec=int(clk.now))
            self.assertTrue(t_rc6["remote_warn"])
            self.assertEqual([n["kind"] for n in _read_queue(qdir)], ["away_health_warning"])

    def test_circuit_open_healed_on_enter(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            clk = _FakeTime(1796504000.0)
            qdir = os.path.join(tmpdir, "feishu_bridge", "queue")
            os.makedirs(qdir, exist_ok=True)
            sim = {
                "rc_running": False,
                "rc_cloud": False,
                "rc_pid": 81004,
                "rc_calls": [],
                "fb_running": True,
                "fb_pid": 82004,
                "stay_awake": False,
                "caff_pid": 83004,
                "fb_calls": [],
            }
            rc_mon = _make_rc_fixture(tmpdir, sim, clk)
            fb_mon = _make_fb_fixture(tmpdir, sim)
            with rc_mon._cfg_lock:
                rc_mon._config["circuit_open"] = True
                rc_mon._config["consecutive_failures"] = 5
                rc_mon._config["circuit_reason"] = "5 failed retries"
                rc_mon._save_config_locked()

            mgr = AwayModeManager(
                remote_control_monitor=rc_mon,
                feishu_bridge_monitor=fb_mon,
                config_path=os.path.join(tmpdir, "away.json"),
                feishu_queue_dir=qdir,
                feishu_wake_sock="",
                enable_probe=True,
                power_probe_fn=lambda: {"on_ac": True, "source": "ac", "battery_pct": 100, "label": "AC"},
                sleep_fn=clk.sleep,
                time_fn=clk,
            )
            mgr.update_config(auto_heal_remote=True)
            res = mgr.enter()
            self.assertTrue(res["ok"])
            self.assertTrue(sim["rc_running"])
            self.assertFalse(res["remote_control"]["auto_reconnect"]["circuit_open"])
            self.assertEqual(res["away_mode"]["checklist"]["overall"], "ok")

    def test_http_api_and_collector_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sim = {
                "rc_running": False,
                "rc_cloud": False,
                "rc_pid": 81005,
                "rc_calls": [],
                "fb_running": True,
                "fb_pid": 82005,
                "stay_awake": False,
                "caff_pid": 83005,
                "fb_calls": [],
            }
            clk = _FakeTime(1796505000.0)
            rc_mon = _make_rc_fixture(tmpdir, sim, clk)
            fb_mon = _make_fb_fixture(tmpdir, sim)
            qdir = os.path.join(tmpdir, "feishu_bridge", "queue")
            os.makedirs(qdir, exist_ok=True)

            cli_dir = os.path.join(tmpdir, "cli")
            os.makedirs(os.path.join(cli_dir, "log"), exist_ok=True)
            os.makedirs(os.path.join(cli_dir, "presence"), exist_ok=True)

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
                remote_control_monitor=rc_mon,
                enable_remote_control=True,
                feishu_queue_dir=qdir,
                feishu_wake_sock="",
                feishu_bridge_monitor=fb_mon,
                enable_feishu_bridge=True,
                enable_away_mode=True,
                away_power_probe_fn=lambda: {
                    "on_ac": True,
                    "source": "ac",
                    "battery_pct": 100,
                    "label": "已接通电源 (AC · 100%)",
                },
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

            # 1. HTML serves Away Mode button, popover & banner
            st_h, html_b = invoke_http("GET", "/")
            self.assertEqual(st_h, 200)
            html = html_b.decode("utf-8")
            self.assertIn('id="away-header-widget"', html)
            self.assertIn('id="btn-away-toggle"', html)
            self.assertIn('id="away-popover"', html)
            self.assertIn('id="away-status-banner"', html)

            # 2. /api/stats exposes away_mode initially OFF
            st_s, stats_b = invoke_http("GET", "/api/stats?window=5h")
            self.assertEqual(st_s, 200)
            stats = json.loads(stats_b.decode("utf-8"))
            self.assertIn("away_mode", stats)
            self.assertFalse(stats["away_mode"]["enabled"])

            # 3. GET /api/away-mode?refresh=1 performs non-healing check
            st_g, g_b = invoke_http("GET", "/api/away-mode?refresh=1")
            self.assertEqual(st_g, 200)
            g_obj = json.loads(g_b.decode("utf-8"))
            self.assertFalse(g_obj["away_mode"]["enabled"])
            self.assertFalse(sim["stay_awake"])

            # 4. POST /api/away-mode config clamps & saves
            st_c, c_b = invoke_http(
                "POST",
                "/api/away-mode",
                {"action": "config", "approval_repeat_sec": 9999, "strong_approval_notify": True},
            )
            self.assertEqual(st_c, 200)
            c_obj = json.loads(c_b.decode("utf-8"))
            self.assertEqual(c_obj["away_mode"]["config"]["approval_repeat_sec"], 600)

            # 5. POST /api/away-mode enter activates safeguards (On-Demand leaves stopped Remote untouched)
            st_e, e_b = invoke_http("POST", "/api/away-mode", {"action": "enter"})
            self.assertEqual(st_e, 200)
            e_obj = json.loads(e_b.decode("utf-8"))
            self.assertTrue(e_obj["ok"])
            self.assertTrue(e_obj["away_mode"]["enabled"])
            self.assertEqual(e_obj["away_mode"]["checklist"]["overall"], "ok")
            self.assertTrue(sim["stay_awake"])
            self.assertFalse(sim["rc_running"])

            # 6. Pending confirmation surfaces in collector -> triggers away_pending_approval in queue
            cid_p = "11223344-5566-7788-99aa-bbccddeeff00"
            dt_now = datetime.now()
            ts_file = dt_now.strftime("%Y%m%d_%H%M%S")
            ts_log = dt_now.strftime("%m%d %H:%M:%S")
            lp = os.path.join(cli_dir, "presence", f"{cid_p}.lock")
            lock_fh = open(lp, "w", encoding="utf-8")
            try:
                lock_fh.write(cid_p)
                lock_fh.flush()
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                log_file = os.path.join(cli_dir, "log", f"cli-{ts_file}-p1.log")
                with open(log_file, "w", encoding="utf-8") as f:
                    f.write(
                        f"I{ts_log}.100 server.go] Created conversation {cid_p}\n"
                        f'I{ts_log}.200 client.go] Surfacing tool confirmation: "run_command" at step 5\n'
                    )
                _clear_queue(qdir)
                pending = collector.poll_pending_approvals()
                self.assertEqual(len(pending), 1)
                q_ap = _read_queue(qdir)
                self.assertEqual(len(q_ap), 1)
                self.assertEqual(q_ap[0]["kind"], "away_pending_approval")
                self.assertEqual(q_ap[0]["details"]["conv_id"], cid_p)
            finally:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                lock_fh.close()

            # 7. POST /api/away-mode exit restores StayAwake OFF
            _clear_queue(qdir)
            st_x, x_b = invoke_http("POST", "/api/away-mode", {"action": "exit"})
            self.assertEqual(st_x, 200)
            x_obj = json.loads(x_b.decode("utf-8"))
            self.assertFalse(x_obj["away_mode"]["enabled"])
            self.assertFalse(sim["stay_awake"])
            self.assertEqual(len(_read_queue(qdir)), 1)

            # 8. suppress_feishu_notify skips duplicate queue notice on Feishu-initiated enter/exit
            _clear_queue(qdir)
            st_se, se_b = invoke_http(
                "POST",
                "/api/away-mode",
                {"action": "enter", "suppress_feishu_notify": True},
            )
            self.assertEqual(st_se, 200)
            se_obj = json.loads(se_b.decode("utf-8"))
            self.assertTrue(se_obj["away_mode"]["enabled"])
            self.assertFalse(se_obj["feishu_confirmation_sent"])
            self.assertEqual(_read_queue(qdir), [])

            st_sx, sx_b = invoke_http(
                "POST",
                "/api/away-mode",
                {"action": "exit", "suppress_feishu_notify": True},
            )
            self.assertEqual(st_sx, 200)
            sx_obj = json.loads(sx_b.decode("utf-8"))
            self.assertFalse(sx_obj["away_mode"]["enabled"])
            self.assertFalse(sx_obj["feishu_confirmation_sent"])
            self.assertEqual(_read_queue(qdir), [])

            # 9. Invalid action returns 400
            st_bad, _ = invoke_http("POST", "/api/away-mode", {"action": "destroy"})
            self.assertEqual(st_bad, 400)


if __name__ == "__main__":
    unittest.main()
