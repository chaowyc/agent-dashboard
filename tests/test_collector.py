"""Unit tests for AGY Thread Token Collector & HTTP API."""

from __future__ import annotations

import fcntl
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest

from datetime import datetime, timedelta, timezone
from agy_dashboard.cli import render_cli_report
from agy_dashboard.collector import (
    AgyTokenCollector,
    ApprovalNotifier,
    CliLogAuthTracker,
    _escape_applescript_str,
    aistudio_model_rates_usd,
    classify_model,
    clean_user_preview,
    estimate_aistudio_cost_usd,
    estimate_vertex_cost_usd,
    is_aistudio_auth_method,
    normalize_aistudio_model_name,
    parse_pbtxt_annotation,
    provider_from_auth_method,
    unescape_pbtxt_string,
)
from agy_dashboard.external_collectors import (
    CodexCollector,
    DeepSeekCollector,
    codex_model_rates_usd,
    estimate_codex_cost_usd,
    estimate_deepseek_cost,
    is_deepseek_peak_bj,
    redact_secret_text,
    sanitize_preview,
)
from agy_dashboard.colab_monitor import (
    _CLOUD_PROBE_SCRIPT,
    ColabCloudFetcher,
    ColabMonitor,
    extract_region_from_url,
    parse_etime_seconds,
    parse_gpu_procs,
    redact_secrets,
)
from agy_dashboard.server import create_handler


class CollectorTestCase(unittest.TestCase):
    def test_unescape_pbtxt_utf8(self) -> None:
        # "测试" in UTF-8 octal: \346\265\213\350\257\225
        raw = r"\346\265\213\350\257\225-thread"
        self.assertEqual(unescape_pbtxt_string(raw), "测试-thread")
        self.assertEqual(unescape_pbtxt_string("ios-cg"), "ios-cg")

    def test_end_to_end_rollup_incremental_and_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "annotations"))
            os.makedirs(os.path.join(tmpdir, "presence"))
            os.makedirs(os.path.join(tmpdir, "brain"))

            # Create SQLite summary DB with root -> child L1 -> child L2
            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        "root-1111",
                        "Auto Root Title",
                        "Initial user prompt",
                        10,
                        "2026-12-02 15:00:00+00:00",
                        '["file:///Users/test/proj-alpha"]',
                        "CASCADE_RUN_STATUS_IDLE",
                        "",
                        0,
                        "",
                        "antigravity-cli",
                        "",
                    ),
                    (
                        "child-2222",
                        "",
                        "",
                        5,
                        "2026-12-02 15:05:00+00:00",
                        '["file:///Users/test/proj-alpha"]',
                        "CASCADE_RUN_STATUS_IDLE",
                        "root-1111",
                        1,
                        "research",
                        "antigravity-cli",
                        "",
                    ),
                    (
                        "grandchild-3333",
                        "",
                        "",
                        3,
                        "2026-12-02 15:10:00+00:00",
                        '["file:///Users/test/proj-alpha"]',
                        "CASCADE_RUN_STATUS_IDLE",
                        "child-2222",
                        2,
                        "worker",
                        "antigravity-cli",
                        "",
                    ),
                ],
            )
            conn.commit()
            conn.close()

            # Custom /rename annotation on root-1111
            ann_file = os.path.join(tmpdir, "annotations", "root-1111.pbtxt")
            with open(ann_file, "w", encoding="utf-8") as f:
                f.write('title:"alpha-main"\npinned:true\n')
            self.assertEqual(parse_pbtxt_annotation(ann_file)["title"], "alpha-main")

            # Hold exclusive flock on presence/root-1111.lock to simulate open terminal
            lock_file = os.path.join(tmpdir, "presence", "root-1111.lock")
            lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            try:
                # Write transcripts
                def write_transcript(cid: str, rows: list[dict]) -> str:
                    log_dir = os.path.join(tmpdir, "brain", cid, ".system_generated", "logs")
                    os.makedirs(log_dir, exist_ok=True)
                    tp = os.path.join(log_dir, "transcript.jsonl")
                    with open(tp, "w", encoding="utf-8") as f:
                        for r in rows:
                            f.write(json.dumps(r) + "\n")
                    return tp

                now_epoch = 1796224800  # 2026-12-02T15:20:00Z
                root_tp = write_transcript(
                    "root-1111",
                    [
                        {
                            "step_index": 0,
                            "type": "USER_INPUT",
                            "created_at": "2026-12-02T15:00:00Z",
                            "content": "<USER_REQUEST>\nBuild dashboard\n</USER_REQUEST>",
                        },
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-02T15:01:00Z",
                            "model": "gemini-4-carbon-high",
                            "input_tokens": 10000,
                            "cache_read_tokens": 200000,
                            "output_tokens": 1000,
                        },
                    ],
                )
                write_transcript(
                    "child-2222",
                    [
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-02T15:05:00Z",
                            "model": "gemini-4-neon-high",
                            "input_tokens": 5000,
                            "cache_read_tokens": 50000,
                            "output_tokens": 2000,
                        }
                    ],
                )
                write_transcript(
                    "grandchild-3333",
                    [
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-02T15:10:00Z",
                            "model": "claude-sonnet-5-5-high",
                            "input_tokens": 4000,
                            "cache_read_tokens": 10000,
                            "output_tokens": 500,
                        }
                    ],
                )

                collector = AgyTokenCollector(
                    cli_dir=tmpdir,
                    include_desktop=False,
                    quota_cache_path=os.path.join(tmpdir, "quota.json"),
                    colab_dir=os.path.join(tmpdir, "colab-cli"),
                    colab_cache_path=os.path.join(tmpdir, "colab_cache.json"),
                    colab_ledger_path=os.path.join(tmpdir, "ccu_ledger.jsonl"),
                    enable_colab_cloud=False,
                    colab_run_state_dir=os.path.join(tmpdir, "cr-state"),
                    codex_dir=os.path.join(tmpdir, "codex-none"),
                    dsh_dir=os.path.join(tmpdir, "dsh-none"),
                )
                # Disable live `agy` CLI subprocess call during unit test
                collector.quota_fetcher._fetching = True

                res = collector.collect(window="5h", now_epoch=now_epoch)
                self.assertEqual(res["summary"]["root_thread_count"], 1)
                self.assertEqual(res["summary"]["active_terminal_count"], 1)
                self.assertEqual(res["summary"]["total_subagent_runs"], 2)
                self.assertEqual(res["summary"]["in_tokens"], 19000)
                self.assertEqual(res["summary"]["cache_tokens"], 260000)
                self.assertEqual(res["summary"]["out_tokens"], 3500)
                self.assertEqual(res["summary"]["calls"], 3)

                t0 = res["threads"][0]
                self.assertEqual(t0["title"], "alpha-main")
                self.assertTrue(t0["is_active"])
                self.assertEqual(t0["workspace_short"], "proj-alpha")
                self.assertEqual(t0["current_context_tokens"], 210000)

                # Append a new step to root transcript & verify incremental read
                with open(root_tp, "a", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "step_index": 2,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2026-12-02T15:15:00Z",
                                "model": "gemini-4-carbon-high",
                                "input_tokens": 2000,
                                "cache_read_tokens": 210000,
                                "output_tokens": 500,
                            }
                        )
                        + "\n"
                    )
                res2 = collector.collect(window="5h", now_epoch=now_epoch)
                self.assertEqual(res2["summary"]["calls"], 4)
                self.assertEqual(res2["summary"]["in_tokens"], 21000)
                self.assertEqual(res2["threads"][0]["current_context_tokens"], 212000)

                # Verify HTTP handler routing & JSON/HTML responses without requiring network sockets
                handler_cls = create_handler(collector)

                def invoke_get(path: str) -> bytes:
                    raw_req = f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("utf-8")
                    out_buf = io.BytesIO()

                    class DummySocket:
                        def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                            return io.BytesIO(raw_req) if "r" in mode else out_buf

                        def sendall(self, data: bytes) -> None:
                            out_buf.write(data)

                    handler_cls(DummySocket(), ("127.0.0.1", 12345), None)  # type: ignore[arg-type]
                    resp_bytes = out_buf.getvalue()
                    return resp_bytes.split(b"\r\n\r\n", 1)[1]

                api_data = json.loads(invoke_get("/api/stats?window=all").decode("utf-8"))
                self.assertEqual(api_data["summary"]["calls"], 4)
                html_body = invoke_get("/").decode("utf-8")
                self.assertIn('id="page-token"', html_body)
                self.assertIn('id="page-vertex"', html_body)
                self.assertIn('id="page-aistudio"', html_body)
                self.assertIn('id="ais-tier-toggle"', html_body)
                self.assertIn('data-page="aistudio"', html_body)
                self.assertIn('id="page-codex"', html_body)
                self.assertIn('id="page-deepseek"', html_body)
                self.assertIn('id="page-colab"', html_body)
                self.assertIn('id="page-projects"', html_body)
                self.assertIn('id="quota-capacity-grid"', html_body)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

    def test_colab_gpu_attribution_telemetry_and_diagnostics(self) -> None:
        self.assertEqual(parse_etime_seconds("01:15:08"), 4508)
        self.assertEqual(parse_etime_seconds("2-03:00:00"), 183600)
        self.assertEqual(
            extract_region_from_url("https://8080-gpu-a100-s-use1b0-xyz-b.us-east1.prod.r.colab.dev"),
            "us-east1",
        )
        self.assertEqual(
            redact_secrets("colab exec --env HF_TOKEN=hf_secret123 -f run.py"),
            "colab exec --env HF_TOKEN=REDACTED -f run.py",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "annotations"))
            os.makedirs(os.path.join(tmpdir, "presence"))
            os.makedirs(os.path.join(tmpdir, "brain", "root-alpha", ".system_generated", "logs"))
            os.makedirs(os.path.join(tmpdir, "brain", "root-alpha", ".system_generated", "tasks"))
            os.makedirs(os.path.join(tmpdir, "brain", "root-beta", "scratch"))

            colab_dir = os.path.join(tmpdir, "colab-cli")
            os.makedirs(os.path.join(colab_dir, "history"))

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("root-alpha", "alpha", "", 4, "2026-12-03 07:00:00+00:00", '["file:///Users/test/alpha"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    ("root-beta", "beta", "", 3, "2026-12-03 07:00:00+00:00", '["file:///Users/test/beta"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                ],
            )
            conn.commit()
            conn.close()

            now_epoch = 1796282400  # 2026-12-03T07:20:00Z
            for cid in ("root-alpha", "root-beta"):
                tp = os.path.join(tmpdir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
                os.makedirs(os.path.dirname(tp), exist_ok=True)
                with open(tp, "w", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "step_index": 1,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2026-12-03T07:10:00Z",
                                "model": "gemini-4-carbon-high",
                                "input_tokens": 5000,
                                "cache_read_tokens": 20000,
                                "output_tokens": 500,
                            }
                        )
                        + "\n"
                    )

            # Default sessions.json (`alpha-gpu-1`) + custom `--config` in `root-beta/scratch/colab_beta.json` (`beta-a100`)
            with open(os.path.join(colab_dir, "sessions.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "alpha-gpu-1": {
                            "name": "alpha-gpu-1",
                            "endpoint": "ep-alpha-1",
                            "url": "https://8080-ep-alpha-1.us-east1.prod.r.colab.dev",
                            "accelerator": "A100",
                            "variant": "GPU",
                            "machine_shape": "STANDARD",
                            "running": "exec(runner.py)",
                        }
                    },
                    f,
                )
            with open(os.path.join(tmpdir, "brain", "root-beta", "scratch", "colab_beta.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "beta-a100": {
                            "name": "beta-a100",
                            "endpoint": "ep-beta-1",
                            "url": "https://8080-ep-beta-1.europe-west4.prod.r.colab.dev",
                            "accelerator": "A100",
                            "variant": "GPU",
                            "machine_shape": "HIGH_RAM",
                            "running": None,
                        }
                    },
                    f,
                )

            # History log for a terminated session (`alpha-old`)
            with open(os.path.join(colab_dir, "history", "alpha-old.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": "2026-12-03T05:00:00+00:00", "event_type": "session_created", "endpoint": "ep-old", "accelerator": "L4", "variant": "GPU", "machine_shape": "STANDARD"}) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-03T05:02:00+00:00", "event_type": "automation", "op": "drivemount"}) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-03T06:00:00+00:00", "event_type": "execution"}) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-03T06:30:00+00:00", "event_type": "session_terminated", "reason": "user_requested"}) + "\n")

            # Active task log heartbeat for `alpha-gpu-1`
            task_log = os.path.join(tmpdir, "brain", "root-alpha", ".system_generated", "tasks", "task-1.log")
            with open(task_log, "w", encoding="utf-8") as f:
                f.write("Requesting -s alpha-gpu-1\n[JOB + 40.0m | GPU=68, 17546, 40960 | +0B] train-qwen (70/100)\n")
            os.utime(task_log, (now_epoch - 5, now_epoch - 5))

            # Pre-seed cloud probe cache (simulating /tun/m/ccu-info + /tun/m/assignments + SSH telemetry)
            colab_cache = os.path.join(tmpdir, "colab_cache.json")
            with open(colab_cache, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "fetched_at": now_epoch - 10,
                        "data": {
                            "ccu": {
                                "currentBalance": 226.9,
                                "consumptionRateHourly": 22.69,
                                "assignmentsCount": 2,
                                "eligibleGpus": ["H100", "A100", "T4"],
                                "eligibleTpus": ["V6E1"],
                            },
                            "vms": [
                                {
                                    "endpoint": "ep-alpha-1",
                                    "accelerator": "A100",
                                    "variant": 1,
                                    "machine_shape": 0,
                                    "url": "https://8080-ep-alpha-1.us-east1.prod.r.colab.dev",
                                    "kernels": [{"id": "k1", "execution_state": "busy", "connections": 1}],
                                    "hw": {
                                        "uptime_sec": 2400,
                                        "gpu_name": "NVIDIA A100-SXM4-40GB",
                                        "gpu_util_pct": 55.0,
                                        "vram_used_mib": 17000.0,
                                        "vram_total_mib": 40960.0,
                                        "temp_c": 41.0,
                                        "power_w": 135.0,
                                        "drive_mounted": True,
                                    },
                                },
                                {
                                    "endpoint": "ep-beta-1",
                                    "accelerator": "A100",
                                    "variant": 1,
                                    "machine_shape": 1,
                                    "url": "https://8080-ep-beta-1.europe-west4.prod.r.colab.dev",
                                    "kernels": [{"id": "k2", "execution_state": "idle", "connections": 0}],
                                    "hw": {
                                        "uptime_sec": 1800,
                                        "gpu_name": "NVIDIA A100-SXM4-80GB",
                                        "gpu_util_pct": 0.0,
                                        "vram_used_mib": 0.0,
                                        "vram_total_mib": 81920.0,
                                        "drive_mounted": False,
                                    },
                                },
                            ],
                        },
                    },
                    f,
                )

            ledger_path = os.path.join(tmpdir, "ccu_ledger.jsonl")
            with open(ledger_path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"ts": now_epoch - 3600, "balance": 248.9, "rate": 22.69, "vms": 2}) + "\n")

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "quota.json"),
                colab_dir=colab_dir,
                colab_cache_path=colab_cache,
                colab_ledger_path=ledger_path,
                enable_colab_cloud=True,
                colab_run_state_dir=os.path.join(tmpdir, "cr-state"),
            )
            collector.quota_fetcher._fetching = True
            # Prevent live cloud refresh since `fetched_at` is in future relative to real wall clock or test clock
            collector.colab_monitor.cloud_fetcher._fetched_at = 9999999999.0
            collector.colab_monitor._ps_cache_at = 9999999999.0
            collector.colab_monitor._ps_cached = collector.colab_monitor._scan_host_processes(
                ps_override=(
                    "  PID  PPID ELAPSED COMMAND\n"
                    "  100     1 02:00:00 ssh -fN -D 127.0.0.1:10808 user@203.0.113.10\n"
                    "  200     1 01:00:00 agy -r root-alpha\n"
                    "  201   200   40:00 colab exec -s alpha-gpu-1 --timeout 0 -f runner.py\n"
                )
            )

            res = collector.collect(window="5h", now_epoch=now_epoch)
            colab = res["colab"]
            self.assertTrue(colab["cloud_available"])
            self.assertTrue(colab["us_tunnel_online"])
            self.assertEqual(colab["ccu"]["balance"], 226.9)
            self.assertEqual(colab["ccu"]["runway_hours"], 10.0)
            self.assertEqual(colab["fleet"]["active_count"], 2)

            by_name = {v["name"]: v for v in colab["active_vms"]}
            self.assertEqual(by_name["alpha-gpu-1"]["thread_id"], "root-alpha")
            self.assertAlmostEqual(by_name["alpha-gpu-1"]["est_ccu_per_hr"], 9.59, places=2)
            self.assertAlmostEqual(by_name["alpha-gpu-1"]["base_ccu_per_hr"], 9.59, places=2)
            self.assertTrue(by_name["alpha-gpu-1"]["ccu_rate_calibrated"])
            # Fresh task log heartbeat (`GPU=68`) overlays older SSH `55.0`
            self.assertEqual(by_name["alpha-gpu-1"]["gpu_util_pct"], 68.0)
            self.assertEqual(by_name["alpha-gpu-1"]["stage"], "train-qwen (70/100)")
            self.assertEqual(by_name["beta-a100"]["thread_id"], "root-beta")
            self.assertEqual(by_name["beta-a100"]["shape"], "High-RAM")
            self.assertAlmostEqual(by_name["beta-a100"]["est_ccu_per_hr"], 13.10, places=2)

            # History check
            self.assertEqual(len(colab["history"]), 1)
            self.assertEqual(colab["history"][0]["name"], "alpha-old")
            self.assertEqual(colab["history"][0]["duration_sec"], 5400)
            self.assertAlmostEqual(colab["history"][0]["est_ccu_per_hr"], 2.73, places=2)
            self.assertTrue(colab["history"][0]["drive_mounted"])

            # Diagnostics: `beta-a100` has 0 keepalives & 0 connections, and runway is 10.0h (<12h)
            kinds = {d["kind"] for d in res["diagnostics"]}
            self.assertIn("colab_no_keepalive", kinds)
            self.assertIn("colab_low_ccu", kinds)

            # Thread GPU summary badge & CCU attribution check
            t_map = {t["id"]: t for t in res["threads"]}
            self.assertEqual(t_map["root-alpha"]["active_gpu_summary"], "A100")
            self.assertEqual(t_map["root-beta"]["active_gpu_summary"], "A100")
            # `root-alpha`: active 40m * 9.59 CCU/h (6.39) + historical `alpha-old` 1.5h * 2.73 CCU/h (4.10) = 10.49 CCU
            self.assertAlmostEqual(t_map["root-alpha"]["colab_ccu"]["win_ccu"], 10.49, places=1)
            # `root-beta`: active 30m * 13.10 CCU/h = 6.55 CCU
            self.assertAlmostEqual(t_map["root-beta"]["colab_ccu"]["win_ccu"], 6.55, places=1)
            self.assertAlmostEqual(colab["ccu"]["win_used_ccu"], 17.04, places=1)
            self.assertAlmostEqual(colab["ccu"]["observed_burned_ccu"], 22.0, places=1)
            self.assertTrue(len(colab["ccu"]["by_thread"]) >= 2)
            self.assertTrue(len(colab["ccu"]["by_sku"]) >= 2)
            self.assertTrue(any(b["ccu"] > 0 for b in colab["ccu"]["timeline"]["buckets"]))

    def test_vertex_ai_separation_from_subscription(self) -> None:
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            cid = "11111111-2222-3333-4444-555555555555"
            os.makedirs(os.path.join(tmpdir, "log"))
            os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"))

            # Two steps: t1 under consumer (subscription), t2 under adc (Vertex AI)
            t1_utc = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
            t2_utc = datetime(2026, 12, 3, 14, 0, 0, tzinfo=timezone.utc)
            t1_ep = int(t1_utc.timestamp())
            t2_ep = int(t2_utc.timestamp())

            tp = os.path.join(tmpdir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-03T10:00:00Z",
                            "model": "gemini-4-carbon-high",
                            "input_tokens": 1000,
                            "cache_read_tokens": 4000,
                            "output_tokens": 200,
                        }
                    )
                    + "\n"
                )
                f.write(
                    json.dumps(
                        {
                            "step_index": 2,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-03T14:00:00Z",
                            "model": "gemini-4-hydrogen-medium",
                            "input_tokens": 2000,
                            "cache_read_tokens": 8000,
                            "output_tokens": 500,
                        }
                    )
                    + "\n"
                )

            t1_loc = datetime.fromtimestamp(t1_ep)
            t2_loc = datetime.fromtimestamp(t2_ep)
            log1_name = f"cli-{t1_loc.strftime('%Y%m%d_%H%M%S')}.log"
            log2_name = f"cli-{t2_loc.strftime('%Y%m%d_%H%M%S')}.log"

            with open(os.path.join(tmpdir, "log", log1_name), "w", encoding="utf-8") as f:
                ts1 = t1_loc.strftime("%m%d %H:%M:%S")
                f.write(f"I{ts1}.000000 1 server_oauth.go:221] applyAuthResult: email=u@test.com, authMethod=consumer, quotaProject=\n")
                f.write(f"I{ts1}.100000 1 server.go:1273] Starting conversation update stream for {cid}\n")

            with open(os.path.join(tmpdir, "log", log2_name), "w", encoding="utf-8") as f:
                ts2 = t2_loc.strftime("%m%d %H:%M:%S")
                f.write(f"I{ts2}.000000 1 server_oauth.go:221] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vertex-demo\n")
                f.write(f"I{ts2}.100000 1 server.go:1273] Streaming conversation {cid}\n")

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                colab_dir=os.path.join(tmpdir, "colab-none"),
                colab_cache_path=os.path.join(tmpdir, "ccache.json"),
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=False,
                colab_run_state_dir=os.path.join(tmpdir, "cr-state"),
            )
            res = collector.collect(window="all", now_epoch=t2_ep + 60)

            # Subscription keeps only step 1
            self.assertEqual(res["summary"]["calls"], 1)
            self.assertEqual(res["summary"]["in_tokens"], 1000)
            self.assertEqual(res["summary"]["out_tokens"], 200)

            # Vertex AI keeps only step 2
            vtx = res["vertex"]
            self.assertEqual(vtx["summary"]["calls"], 1)
            self.assertEqual(vtx["summary"]["in_tokens"], 2000)
            self.assertEqual(vtx["summary"]["cache_tokens"], 8000)
            self.assertEqual(vtx["summary"]["out_tokens"], 500)
            self.assertEqual(vtx["summary"]["quota_projects"], ["proj-vertex-demo"])
            self.assertGreater(vtx["summary"]["est_cost_usd"], 0.0)
            self.assertEqual(len(vtx["threads"]), 1)
            self.assertEqual(vtx["threads"][0]["quota_project"], "proj-vertex-demo")

    def test_colab_run_state_log_heartbeat_and_sibling_attribution(self) -> None:
        import ast
        import re as _re

        # Validate embedded Python 3.12 probe script syntax and extract _ANSI_RE + _parse_hw_output
        tree = ast.parse(_CLOUD_PROBE_SCRIPT)
        ns: dict = {"re": _re}
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                getattr(t, "id", "") == "_ANSI_RE" for t in node.targets
            ):
                exec(compile(ast.Module(body=[node], type_ignores=[]), "<probe>", "exec"), ns)
            elif isinstance(node, ast.FunctionDef) and node.name == "_parse_hw_output":
                exec(compile(ast.Module(body=[node], type_ignores=[]), "<probe>", "exec"), ns)

        ansi_re = ns["_ANSI_RE"]
        parse_hw = ns["_parse_hw_output"]
        raw_pty = (
            "\x1b[?2004l\x1b[01;34mUPTIME:2628\r\n"
            "MEM:12975 2845\r\n"
            "DISK:241333 346\r\n"
            "DRIVE:0\r\n"
            "GPU:Tesla T4, 99, 37, 8213, 15360, 77, 66.85\r\n"
            "PROCS:436, 8210, python3\x1b[0m\r\n"
        )
        clean_pty = ansi_re.sub("", raw_pty).replace("\r", "")
        parsed_hw = parse_hw(clean_pty, "terminal")
        self.assertEqual(parsed_hw["hw_source"], "terminal")
        self.assertEqual(parsed_hw["gpu_name"], "Tesla T4")
        self.assertEqual(parsed_hw["gpu_util_pct"], 99.0)
        self.assertEqual(parsed_hw["vram_used_mib"], 8213.0)
        self.assertEqual(parsed_hw["vram_total_mib"], 15360.0)
        self.assertEqual(parsed_hw["temp_c"], 77.0)
        self.assertEqual(parsed_hw["power_w"], 66.85)
        self.assertEqual(parsed_hw["drive_mounted"], False)

        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "annotations"))
            os.makedirs(os.path.join(tmpdir, "presence"))
            os.makedirs(os.path.join(tmpdir, "log"))
            colab_dir = os.path.join(tmpdir, "colab-cli")
            cr_dir = os.path.join(tmpdir, "colab-run-state")
            os.makedirs(os.path.join(colab_dir, "history"))
            os.makedirs(cr_dir)

            cids = {
                "suite_sub": "20000001-0000-4000-8000-000000000001",
                "suite_vtx": "20000002-0000-4000-8000-000000000002",
                "gamma_vtx": "20000003-0000-4000-8000-000000000003",
                "worker_vtx": "20000004-0000-4000-8000-000000000004",
            }
            for cid in cids.values():
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"))
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "tasks"))

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (cids["suite_sub"], "suite", "", 2, "2026-12-03 18:00:00+00:00", '["file:///Users/test/repo-alpha"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    (cids["suite_vtx"], "suite-v", "", 4, "2026-12-03 18:55:00+00:00", '["file:///Users/test/repo-alpha"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    (cids["gamma_vtx"], "gamma-task-v", "", 4, "2026-12-03 18:55:00+00:00", '["file:///Users/test/repo-gamma"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    (cids["worker_vtx"], "worker-task-v", "", 4, "2026-12-03 18:55:00+00:00", '["file:///Users/test/repo-beta"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                ],
            )
            conn.commit()
            conn.close()

            now_epoch = 1796324400  # 2026-12-03T19:00:00Z
            for cid in cids.values():
                tp = os.path.join(tmpdir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
                with open(tp, "w", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "step_index": 1,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2026-12-03T18:50:00Z",
                                "model": "gemini-4-carbon-high",
                                "input_tokens": 1000,
                                "cache_read_tokens": 5000,
                                "output_tokens": 100,
                            }
                        )
                        + "\n"
                    )

            with open(os.path.join(colab_dir, "sessions.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "beta-gpu-2": {"name": "beta-gpu-2", "endpoint": "ep-t4", "accelerator": "T4", "variant": "GPU", "machine_shape": "STANDARD", "running": None},
                        "suite-gpu": {"name": "suite-gpu", "endpoint": "ep-a100", "accelerator": "A100", "variant": "GPU", "machine_shape": "STANDARD", "running": None},
                        "model-7b": {"name": "model-7b", "endpoint": "ep-model7b", "accelerator": "A100", "variant": "GPU", "machine_shape": "STANDARD", "running": None},
                    },
                    f,
                )

            # Task log for `beta-gpu-2`: [COLAB-RUN-HB] + progress line; also test a newer telemetry-less check log doesn't clobber it
            tlog_beta = os.path.join(tmpdir, "brain", cids["gamma_vtx"], ".system_generated", "tasks", "task-225.log")
            with open(tlog_beta, "w", encoding="utf-8") as f:
                f.write(
                    '[02:09:45] [colab-run:beta-gpu-2] Starting runner\n'
                    '{"stage": "running", "pid": 436, "sync_seq": 1}\n'
                    '  [B2 exp_stage        s=42] step  7500/10000 loss=0.5156\n'
                    '[COLAB-RUN-HB] {"stage": "running", "pid": 436, "elapsed_sec": 2949.5, "gpu": "Tesla T4, 100 %, 8213 MiB, 15360 MiB", "sync_seq": 1}\n'
                )
            os.utime(tlog_beta, (now_epoch - 15, now_epoch - 15))

            tlog_status = os.path.join(tmpdir, "brain", cids["suite_sub"], ".system_generated", "tasks", "task-999.log")
            with open(tlog_status, "w", encoding="utf-8") as f:
                f.write("colab status -s beta-gpu-2\n")
            os.utime(tlog_status, (now_epoch - 5, now_epoch - 5))

            # colab-run state JSON for `suite-gpu` (fresh RUNNING, provides fallback GPU metrics when cloud hw == {})
            cr_suite = os.path.join(cr_dir, "suite-gpu.json")
            with open(cr_suite, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session": "suite-gpu",
                        "phase": "RUNNING",
                        "session_line": "[suite-gpu] ep-a100 | Hardware: A100 | Shape: Standard | Variant: GPU",
                        "local_out": "/Users/test/repo-alpha/results/suite_colab_out",
                        "updated_utc": "2026-12-03T18:59:30Z",
                        "elapsed_sec": 1851.9,
                        "last_heartbeat": {
                            "stage": "running",
                            "gpu": "NVIDIA A100-SXM4-40GB, 26 %, 6088 MiB, 40960 MiB",
                            "sync_seq": 2,
                            "synced_files": 4,
                        },
                    },
                    f,
                )

            # Stale colab-run state JSON for `model-7b` (>90s old -> must NOT inject 0% gpu metrics over fresh cloud hw!)
            cr_model = os.path.join(cr_dir, "model-7b.json")
            with open(cr_model, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session": "model-7b",
                        "phase": "RUNNING",
                        "session_line": "[model-7b] ep-model7b | Hardware: A100 | Shape: Standard | Variant: GPU",
                        "local_out": "/Users/test/repo-beta/outputs_colab_7b",
                        "updated_utc": "2026-12-03T14:20:00Z",
                        "last_heartbeat": {"stage": "running", "gpu": "NVIDIA A100-SXM4-40GB, 0 %, 100 MiB, 40960 MiB"},
                    },
                    f,
                )

            # Live task log in `suite-v` to verify disambiguation from `suite`
            tlog_suite = os.path.join(tmpdir, "brain", cids["suite_vtx"], ".system_generated", "tasks", "task-287.log")
            with open(tlog_suite, "w", encoding="utf-8") as f:
                f.write(
                    '[colab-run:suite-gpu]\n'
                    '[LIVE-T0.7 | Qwen2.5-1.5B | BenchSuite] bugs=4/12\n'
                    '[COLAB-RUN-HB] {"stage": "running", "pid": 472, "gpu": "NVIDIA A100-SXM4-40GB, 26 %, 6088 MiB, 40960 MiB"}\n'
                )
            os.utime(tlog_suite, (now_epoch - 20, now_epoch - 20))

            # Seed cloud cache: beta-gpu-2 & suite-gpu had SSH 403 -> hw == {}; model-7b has fresh SSH hw == 34%
            colab_cache = os.path.join(tmpdir, "colab_cache.json")
            with open(colab_cache, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "fetched_at": now_epoch - 5,
                        "data": {
                            "ccu": {"currentBalance": 120.0, "consumptionRateHourly": 21.8, "assignmentsCount": 3},
                            "vms": [
                                {"endpoint": "ep-t4", "accelerator": "T4", "variant": 1, "machine_shape": 0, "url": "https://8080-ep-t4.us-west1.prod.r.colab.dev", "kernels": [{"id": "k1", "execution_state": "busy", "connections": 1}], "hw": {}},
                                {"endpoint": "ep-a100", "accelerator": "A100", "variant": 1, "machine_shape": 0, "url": "https://8080-ep-a100.us-central1.prod.r.colab.dev", "kernels": [{"id": "k2", "execution_state": "busy", "connections": 1}], "hw": {}},
                                {"endpoint": "ep-model7b", "accelerator": "A100", "variant": 1, "machine_shape": 0, "url": "https://8080-ep-model7b.us-central1.prod.r.colab.dev", "kernels": [{"id": "k3", "execution_state": "busy", "connections": 1}], "hw": {"uptime_sec": 900, "gpu_name": "NVIDIA A100-SXM4-40GB", "gpu_util_pct": 34.0, "vram_used_mib": 23036.0, "vram_total_mib": 40960.0, "hw_source": "ssh"}},
                            ],
                        },
                    },
                    f,
                )

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "quota.json"),
                colab_dir=colab_dir,
                colab_cache_path=colab_cache,
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=True,
                colab_run_state_dir=cr_dir,
            )
            collector.quota_fetcher._fetching = True
            collector.colab_monitor.cloud_fetcher._fetched_at = 9999999999.0
            collector.colab_monitor._ps_cache_at = 9999999999.0
            collector.colab_monitor._ps_cached = collector.colab_monitor._scan_host_processes(
                ps_override=(
                    "  PID  PPID ELAPSED COMMAND\n"
                    f" 7249  7190 01:00:00 agy\n"
                    f"63762  7249   50:00 python colab-run run -s beta-gpu-2 --workspace-src /x/brain/{cids['gamma_vtx']}/scratch/d\n"
                    f"63971 63762   49:00 python colab exec -s beta-gpu-2 --timeout 0 -f /tmp/r.py\n"
                    f" 4922  4854 04:00:00 agy\n"
                    f" 8150  4922 03:50:00 python colab exec -s model-7b --timeout 0\n"
                    f"13689  4922 03:30:00 python /x/brain/{cids['worker_vtx']}/scratch/sync_colab_outputs.py --interval 180\n"
                )
            )

            res = collector.collect(window="5h", now_epoch=now_epoch)
            by_name = {v["name"]: v for v in res["colab"]["active_vms"]}

            # beta-gpu-2: fallback from [COLAB-RUN-HB], progress stage extracted, not clobbered by empty task-999.log
            self.assertEqual(by_name["beta-gpu-2"]["gpu_util_pct"], 100.0)
            self.assertEqual(by_name["beta-gpu-2"]["vram_used_mib"], 8213.0)
            self.assertEqual(by_name["beta-gpu-2"]["vram_total_mib"], 15360.0)
            self.assertEqual(by_name["beta-gpu-2"]["hw_source"], "task_log")
            self.assertEqual(by_name["beta-gpu-2"]["thread_id"], cids["gamma_vtx"])
            self.assertIn("[B2 exp_stage", by_name["beta-gpu-2"]["stage"])

            # suite-gpu: fallback from [COLAB-RUN-HB] / colab-run state, attributed to `suite-v`, NOT `suite`
            self.assertEqual(by_name["suite-gpu"]["gpu_util_pct"], 26.0)
            self.assertEqual(by_name["suite-gpu"]["vram_used_mib"], 6088.0)
            self.assertEqual(by_name["suite-gpu"]["uptime_sec"], 1851)
            self.assertEqual(by_name["suite-gpu"]["thread_id"], cids["suite_vtx"])
            self.assertEqual(by_name["suite-gpu"]["thread_title"], "suite-v")

            # model-7b: sibling process attribution under `agy` PID 4922 -> `worker-task-v`, stale 0% cr_state ignored
            self.assertEqual(by_name["model-7b"]["thread_id"], cids["worker_vtx"])
            self.assertEqual(by_name["model-7b"]["thread_title"], "worker-task-v")
            self.assertEqual(by_name["model-7b"]["gpu_util_pct"], 34.0)
            self.assertEqual(by_name["model-7b"]["hw_source"], "ssh")

    def test_auth_tracker_no_overlap_on_stopped_preauth_and_getdetail(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            sub_live_cid = "10000001-0000-4000-8000-000000000001"
            sub_switch_cid = "10000002-0000-4000-8000-000000000002"
            in_proc_cid = "cccccccc-1111-2222-3333-444444444444"
            vtx_other_cid = "dddddddd-1111-2222-3333-555555555555"

            os.makedirs(os.path.join(tmpdir, "log"))
            os.makedirs(os.path.join(tmpdir, "presence"))

            def write_steps(cid: str, rows: list[dict]) -> None:
                p = os.path.join(tmpdir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w", encoding="utf-8") as f:
                    for r in rows:
                        f.write(json.dumps(r) + "\n")

            base_utc = datetime(2026, 12, 3, 14, 25, 0, tzinfo=timezone.utc)

            def iso(sec_off: int) -> str:
                return (base_utc + timedelta(seconds=sec_off)).strftime("%Y-%m-%dT%H:%M:%SZ")

            def loc(sec_off: int) -> tuple[str, str, int]:
                ep = int((base_utc + timedelta(seconds=sec_off)).timestamp())
                dt = datetime.fromtimestamp(ep)
                return dt.strftime("%Y%m%d_%H%M%S"), dt.strftime("%m%d %H:%M:%S"), ep

            # Case A: sub_live_cid has an active consumer session with turns (`+315s..+366s`),
            # while an empty adc process opens for 3s (`+336s..+339s`) and closes BEFORE `+361s` step
            write_steps(
                sub_live_cid,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso(337), "model": "gemini-4-carbon-high", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": iso(361), "model": "gemini-4-carbon-high", "input_tokens": 200, "cache_read_tokens": 0, "output_tokens": 30},
                ],
            )
            lf_sub, ts_sub_start, _ = loc(315)
            _, ts_sub_turn, _ = loc(321)
            _, ts_sub_end, ep_sub_end = loc(420)
            p_sub = os.path.join(tmpdir, "log", f"cli-{lf_sub}.log")
            with open(p_sub, "w", encoding="utf-8") as f:
                f.write(f"I{ts_sub_start}.100 server.go] Resuming conversation {sub_live_cid}\n")
                f.write(f"I{ts_sub_start}.200 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=consumer, quotaProject=\n")
                f.write(f"I{ts_sub_turn}.000 server.go] Sending user message to conversation {sub_live_cid} (items=1)\n")
                f.write(f"I{ts_sub_end}.000 server.go] Heartbeat conversation check\n")

            lf_adc, ts_adc_start, _ = loc(336)
            _, ts_adc_stop, _ = loc(339)
            p_adc_short = os.path.join(tmpdir, "log", f"cli-{lf_adc}.log")
            with open(p_adc_short, "w", encoding="utf-8") as f:
                # Reproduces applyAuthResult appearing AFTER Resuming + Stopping
                f.write(f"I{ts_adc_start}.100 server.go] Resuming conversation {sub_live_cid}\n")
                f.write(f"I{ts_adc_start}.150 conversation_manager.go] Streaming conversation {sub_live_cid}\n")
                f.write(f"I{ts_adc_stop}.536 conversation_manager.go] Stopping conversation stream\n")
                f.write(f"I{ts_adc_stop}.685 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vertex-demo\n")

            # Case B: sub_switch_cid opened under adc with 0 turns and exited at +143s (`Stopping`),
            # followed at +156s by consumer which runs step at +165s (`< +143s + 30s`).
            write_steps(
                sub_switch_cid,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso(165), "model": "gemini-4-carbon-high", "input_tokens": 300, "cache_read_tokens": 0, "output_tokens": 40},
                ],
            )
            lf_dead_adc, ts_da_0, _ = loc(9)
            _, ts_da_auth, _ = loc(11)
            _, ts_da_stop, _ = loc(143)
            with open(os.path.join(tmpdir, "log", f"cli-{lf_dead_adc}.log"), "w", encoding="utf-8") as f:
                f.write(f"I{ts_da_0}.000 server.go] Resuming conversation {sub_switch_cid}\n")
                f.write(f"I{ts_da_auth}.000 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vertex-demo\n")
                f.write(f"I{ts_da_stop}.000 conversation_manager.go] Stopping conversation stream\n")

            lf_real_con, ts_rc_0, _ = loc(156)
            _, ts_rc_turn, _ = loc(165)
            with open(os.path.join(tmpdir, "log", f"cli-{lf_real_con}.log"), "w", encoding="utf-8") as f:
                f.write(f"I{ts_rc_0}.000 server.go] Resuming conversation {sub_switch_cid}\n")
                f.write(f"I{ts_rc_0}.100 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=consumer, quotaProject=\n")
                f.write(f"I{ts_rc_turn}.000 server.go] Sending user message to conversation {sub_switch_cid} (items=1)\n")

            # Case C: Mid-session auth switch in one log + GetConversationDetail noise must not assign sub_live_cid to adc
            write_steps(
                in_proc_cid,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso(10), "model": "gemini-4-carbon-high", "input_tokens": 400, "cache_read_tokens": 0, "output_tokens": 50},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": iso(60), "model": "gemini-4-carbon-high", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 60},
                ],
            )
            lf_mid, ts_m0, _ = loc(0)
            _, ts_msw, _ = loc(40)
            _, ts_mend, _ = loc(80)
            with open(os.path.join(tmpdir, "log", f"cli-{lf_mid}.log"), "w", encoding="utf-8") as f:
                f.write(f"I{ts_m0}.000 server.go] Created conversation {in_proc_cid}\n")
                f.write(f"I{ts_m0}.100 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=consumer, quotaProject=\n")
                f.write(f"I{ts_msw}.000 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vertex-demo\n")
                f.write(f"I{ts_mend}.000 conversation_manager.go] Stopping conversation stream\n")

            lf_noise, ts_n0, _ = loc(200)
            with open(os.path.join(tmpdir, "log", f"cli-{lf_noise}.log"), "w", encoding="utf-8") as f:
                f.write(f"I{ts_n0}.000 server.go] GetConversationDetail: found conversation {sub_live_cid} (active=false)\n")
                f.write(f"I{ts_n0}.100 server.go] Resuming conversation {vtx_other_cid}\n")
                f.write(f"I{ts_n0}.200 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vertex-demo\n")

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                colab_dir=os.path.join(tmpdir, "colab-none"),
                colab_cache_path=os.path.join(tmpdir, "ccache.json"),
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=False,
                colab_run_state_dir=os.path.join(tmpdir, "cr-state"),
            )
            res = collector.collect(window="all", now_epoch=ep_sub_end + 30)

            sub_map = {t["id"]: t for t in res["threads"]}
            vtx_map = {t["id"]: t for t in res["vertex"]["threads"]}

            # sub_live_cid & sub_switch_cid must ONLY appear in Subscription, never in Vertex AI
            self.assertIn(sub_live_cid, sub_map)
            self.assertNotIn(sub_live_cid, vtx_map)
            self.assertEqual(sub_map[sub_live_cid]["all"]["calls"], 2)

            self.assertIn(sub_switch_cid, sub_map)
            self.assertNotIn(sub_switch_cid, vtx_map)
            self.assertEqual(sub_map[sub_switch_cid]["all"]["calls"], 1)

            # in_proc_cid split cleanly at ts_msw: step 1 in Subscription, step 2 in Vertex AI
            self.assertEqual(sub_map[in_proc_cid]["all"]["calls"], 1)
            self.assertEqual(sub_map[in_proc_cid]["all"]["in_tokens"], 400)
            self.assertEqual(vtx_map[in_proc_cid]["all"]["calls"], 1)
            self.assertEqual(vtx_map[in_proc_cid]["all"]["in_tokens"], 500)

    def test_colab_reaper_not_keepalive_and_warm_hold_bootstrapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "annotations"))
            os.makedirs(os.path.join(tmpdir, "presence"))
            colab_dir = os.path.join(tmpdir, "colab-cli")
            cr_dir = os.path.join(tmpdir, "colab-run-state")
            os.makedirs(os.path.join(colab_dir, "history"))
            os.makedirs(cr_dir)

            cid_vtx = "30000001-0000-4000-8000-000000000001"
            os.makedirs(os.path.join(tmpdir, "brain", cid_vtx, ".system_generated", "logs"))

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid_vtx, "beta-v", "", 2, "2026-12-03 19:00:00+00:00", '["file:///Users/test/repo-alpha"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
            )
            conn.commit()
            conn.close()

            now_epoch = 1796325101  # 2026-12-03T19:11:41Z
            with open(os.path.join(tmpdir, "brain", cid_vtx, ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-03T19:00:00Z", "model": "gemini-4-carbon-high", "input_tokens": 500, "cache_read_tokens": 1000, "output_tokens": 50}) + "\n")

            with open(os.path.join(colab_dir, "sessions.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "beta-a100": {"name": "beta-a100", "endpoint": "ep-a100", "accelerator": "A100", "variant": "GPU", "machine_shape": "HIGH_RAM", "running": "exec(_vm_runner_beta-a100.py)"},
                        "beta-l4": {"name": "beta-l4", "endpoint": "ep-l4", "accelerator": "L4", "variant": "GPU", "machine_shape": "STANDARD", "running": None},
                        "beta-idle": {"name": "beta-idle", "endpoint": "ep-idle", "accelerator": "T4", "variant": "GPU", "machine_shape": "STANDARD", "running": None},
                    },
                    f,
                )

            with open(os.path.join(cr_dir, "beta-a100.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session": "beta-a100",
                        "phase": "FAILED_HELD_WARM",
                        "pid": 85001,
                        "vm_released": False,
                        "last_error": "runner exited code 1",
                        "session_line": "[beta-a100] ep-a100 | Hardware: A100 | Shape: High-RAM | Variant: GPU",
                        "updated_utc": "2026-12-03T19:08:00Z",
                    },
                    f,
                )
            with open(os.path.join(cr_dir, "beta-l4.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session": "beta-l4",
                        "phase": "BOOTSTRAPPING",
                        "pid": 80333,
                        "vm_released": False,
                        "session_line": "[beta-l4] ep-l4 | Hardware: L4 | Shape: Standard | Variant: GPU",
                        "updated_utc": "2026-12-03T19:11:30Z",
                    },
                    f,
                )

            colab_cache = os.path.join(tmpdir, "colab_cache.json")
            with open(colab_cache, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "fetched_at": now_epoch - 5,
                        "data": {
                            "ccu": {"currentBalance": 200.0, "consumptionRateHourly": 18.0, "assignmentsCount": 3},
                            "vms": [
                                {"endpoint": "ep-a100", "accelerator": "A100", "variant": 1, "machine_shape": 1, "url": "https://8080-ep-a100.asia-southeast1.prod.r.colab.dev", "kernels": [{"id": "ka", "execution_state": "idle", "connections": 0}], "hw": {"uptime_sec": 1200, "gpu_util_pct": 0.0, "vram_used_mib": 0.0, "vram_total_mib": 81920.0}},
                                {"endpoint": "ep-l4", "accelerator": "L4", "variant": 1, "machine_shape": 0, "url": "https://8080-ep-l4.asia-southeast1.prod.r.colab.dev", "kernels": [{"id": "kl", "execution_state": "idle", "connections": 0}], "hw": {"uptime_sec": 600, "gpu_util_pct": 0.0, "vram_used_mib": 0.0, "vram_total_mib": 23034.0}},
                                {"endpoint": "ep-idle", "accelerator": "T4", "variant": 1, "machine_shape": 0, "url": "https://8080-ep-idle.us-west1.prod.r.colab.dev", "kernels": [{"id": "ki", "execution_state": "idle", "connections": 0}], "hw": {"uptime_sec": 900, "gpu_util_pct": 0.0, "vram_used_mib": 0.0, "vram_total_mib": 15360.0}},
                            ],
                        },
                    },
                    f,
                )

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                colab_dir=colab_dir,
                colab_cache_path=colab_cache,
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=True,
                colab_run_state_dir=cr_dir,
            )
            collector.quota_fetcher._fetching = True
            collector.colab_monitor.cloud_fetcher._fetched_at = 9999999999.0
            collector.colab_monitor._ps_cache_at = 9999999999.0
            collector.colab_monitor._ps_cached = collector.colab_monitor._scan_host_processes(
                ps_override=(
                    "  PID  PPID ELAPSED COMMAND\n"
                    f" 6417     1 02:00:00 agy -r {cid_vtx}\n"
                    "86124     1   03:40 python /Users/u/.local/bin/colab-run _reap-if-idle -s beta-a100 --hold-token h1 --delay-sec 600\n"
                    "80333  6417   00:15 python /Users/u/.local/bin/colab-run run -s beta-l4 --reuse-session\n"
                    "80399 80333   00:10 python /Users/u/.local/bin/colab upload -s beta-l4 /tmp/ws.tar.gz /content\n"
                )
            )

            res = collector.collect(window="5h", now_epoch=now_epoch)
            by_name = {v["name"]: v for v in res["colab"]["active_vms"]}

            # beta-a100: `_reap-if-idle` must NOT count as keepalive or force kernel_state=busy
            self.assertEqual(by_name["beta-a100"]["keepalive_count"], 0)
            self.assertEqual(by_name["beta-a100"]["kernel_state"], "idle")
            self.assertTrue(by_name["beta-a100"]["warm_hold"])
            self.assertFalse(by_name["beta-a100"]["bootstrapping"])
            self.assertIn("FAILED_HELD_WARM", by_name["beta-a100"]["stage"])

            # beta-l4: during BOOTSTRAPPING upload, bootstrapping=True & resolves thread via `colab-run run` parent agy
            self.assertEqual(by_name["beta-l4"]["keepalive_count"], 0)
            self.assertTrue(by_name["beta-l4"]["bootstrapping"])
            self.assertFalse(by_name["beta-l4"]["warm_hold"])
            self.assertEqual(by_name["beta-l4"]["thread_id"], cid_vtx)

            # beta-idle: truly unattached idle VM -> triggers colab_no_keepalive; beta-a100/beta-l4 must NOT appear in it
            no_ka_alerts = [d for d in res["diagnostics"] if d["kind"] == "colab_no_keepalive"]
            self.assertEqual(len(no_ka_alerts), 1)
            self.assertIn("beta-idle", no_ka_alerts[0]["detail"])
            self.assertNotIn("beta-a100", no_ka_alerts[0]["detail"])
            self.assertNotIn("beta-l4", no_ka_alerts[0]["detail"])
            self.assertFalse(any(d["kind"] == "colab_zero_gpu" for d in res["diagnostics"]))

    def test_historical_colab_attribution_across_subscription_and_vertex(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "annotations"))
            os.makedirs(os.path.join(tmpdir, "presence"))
            os.makedirs(os.path.join(tmpdir, "log"))
            colab_dir = os.path.join(tmpdir, "colab-cli")
            cr_dir = os.path.join(tmpdir, "colab-run-state")
            hist_dir = os.path.join(colab_dir, "history")
            os.makedirs(hist_dir)
            os.makedirs(cr_dir)

            cids = {
                "alpha_sub": "40000001-0000-4000-8000-000000000001",
                "beta_sub": "40000002-0000-4000-8000-000000000002",
                "deploy_sub": "40000003-0000-4000-8000-000000000003",
                "model_sub": "40000004-0000-4000-8000-000000000004",
                "alpha_vtx": "40000005-0000-4000-8000-000000000005",
                "beta_vtx": "40000006-0000-4000-8000-000000000006",
                "deploy_vtx": "40000007-0000-4000-8000-000000000007",
                "worker_vtx": "40000008-0000-4000-8000-000000000008",
                "probe_vtx": "40000009-0000-4000-8000-000000000009",
            }
            for cid in cids.values():
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"))
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "tasks"))

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )

            base_utc = datetime(2026, 12, 3, 0, 0, 0, tzinfo=timezone.utc)

            def iso(sec_off: int) -> str:
                return (base_utc + timedelta(seconds=sec_off)).strftime("%Y-%m-%dT%H:%M:%SZ")

            def ep(hr: float) -> int:
                return int((base_utc + timedelta(hours=hr)).timestamp())

            def write_tr(cid: str, h_start: float, h_end: float) -> None:
                p = os.path.join(tmpdir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
                rows = [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso(int(h_start * 3600)), "model": "gemini-4-carbon-high", "input_tokens": 200, "cache_read_tokens": 500, "output_tokens": 40},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": iso(int(h_end * 3600)), "model": "gemini-4-carbon-high", "input_tokens": 200, "cache_read_tokens": 500, "output_tokens": 40},
                ]
                with open(p, "w", encoding="utf-8") as f:
                    for r in rows:
                        f.write(json.dumps(r) + "\n")

            threads_meta = [
                ("alpha_sub", "alpha", '["file:///Users/test/repo-alpha"]', 1.0, 12.0, "consumer"),
                ("beta_sub", "beta", '["file:///Users/test/repo-alpha"]', 1.0, 12.0, "consumer"),
                ("deploy_sub", "deploy", '["file:///Users/test/gemini"]', 0.5, 12.2, "consumer"),
                ("model_sub", "repo-beta", '["file:///Users/test/repo-beta"]', 8.0, 12.2, "consumer"),
                ("alpha_vtx", "alpha-v", '["file:///Users/test/repo-alpha"]', 13.0, 17.5, "adc"),
                # Make beta-v slightly newer than alpha-v (exact real-world bug trigger)
                ("beta_vtx", "beta-v", '["file:///Users/test/repo-alpha"]', 13.1, 17.9, "adc"),
                ("deploy_vtx", "deploy-v", '["file:///Users/test/gemini"]', 14.0, 17.8, "adc"),
                ("worker_vtx", "worker-task-v", '["file:///Users/test/repo-beta"]', 13.0, 17.9, "adc"),
                ("probe_vtx", "status-probe", '["file:///Users/test/other"]', 15.0, 17.0, "adc"),
            ]
            db_rows = []
            for key, title, ws, h0, h1, auth in threads_meta:
                cid = cids[key]
                write_tr(cid, h0, h1)
                db_rows.append(
                    (cid, title, "", 2, iso(int(h1 * 3600)).replace("T", " ").replace("Z", "+00:00"), ws, "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", "")
                )
                dt0 = datetime.fromtimestamp(ep(h0 - 0.05))
                dt1 = datetime.fromtimestamp(ep(h1 + 0.05))
                log_p = os.path.join(tmpdir, "log", f"cli-{dt0.strftime('%Y%m%d_%H%M%S')}_{key}.log")
                with open(log_p, "w", encoding="utf-8") as lf:
                    lf.write(f"I{dt0.strftime('%m%d %H:%M:%S')}.000 1 server.go] Resuming conversation {cid}\n")
                    lf.write(f"I{dt0.strftime('%m%d %H:%M:%S')}.100 1 server_oauth.go] applyAuthResult: email=u@test.com, authMethod={auth}, quotaProject={'p1' if auth == 'adc' else ''}\n")
                    lf.write(f"I{dt1.strftime('%m%d %H:%M:%S')}.000 1 conversation_manager.go] Stopping conversation stream\n")

            conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", db_rows)
            conn.commit()
            conn.close()

            # Overwritten colab-run state for `alpha-gpu` pointing to latest Vertex timeframe
            with open(os.path.join(cr_dir, "alpha-gpu.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session": "alpha-gpu",
                        "phase": "COMPLETED",
                        "local_out": "/Users/test/repo-alpha/results/ccs_out",
                        "updated_utc": iso(int(17.9 * 3600)),
                    },
                    f,
                )

            # Task logs:
            # 1) Old (>8h) `alpha` runner log with local [HH:MM:SS] before UTC message
            dt_alpha_start = datetime.fromtimestamp(ep(2.0))
            t_alpha = os.path.join(tmpdir, "brain", cids["alpha_sub"], ".system_generated", "tasks", "task-1.log")
            with open(t_alpha, "w", encoding="utf-8") as f:
                f.write(
                    f"[{dt_alpha_start.strftime('%H:%M:%S')}] [colab-run:alpha-gpu] Requesting A100\n"
                    f"[{iso(int(2.1 * 3600)).replace('T', ' ').replace('Z', '')}] [GPU PREFLIGHT] A100 ready\n"
                    f'[COLAB-RUN-DONE] {{"session": "alpha-gpu", "exit_code": 0}}\n'
                )
            os.utime(t_alpha, (ep(5.0), ep(5.0)))

            # 2) Post-termination `alpha-v` log starting 45s AFTER `ep-alpha-sub2` terminated at 14:00Z -> must NOT steal 13:00Z..14:00Z!
            dt_alphav_start = datetime.fromtimestamp(ep(14.0) + 45)
            t_alphav = os.path.join(tmpdir, "brain", cids["alpha_vtx"], ".system_generated", "tasks", "task-2.log")
            with open(t_alphav, "w", encoding="utf-8") as f:
                f.write(
                    f"[{dt_alphav_start.strftime('%H:%M:%S')}] [colab-run:alpha-gpu] Creating session 'alpha-gpu'\n"
                )
            os.utime(t_alphav, (ep(16.0), ep(16.0)))

            # 3) `deploy` runner task log owning `beta-a100` handoff (04:00Z..08:00Z)
            dt_dep = datetime.fromtimestamp(ep(4.0))
            t_dep = os.path.join(tmpdir, "brain", cids["deploy_sub"], ".system_generated", "tasks", "task-3.log")
            with open(t_dep, "w", encoding="utf-8") as f:
                f.write(f"[{dt_dep.strftime('%H:%M:%S')}] [colab-run:beta-a100] Creating session 'beta-a100'\n")
            os.utime(t_dep, (ep(8.0), ep(8.0)))

            # 4) `repo-beta` runner log for `model-sft` vs `worker-task-v` `[sync]` error mentioning `` `colab ssh` ``
            dt_model = datetime.fromtimestamp(ep(9.0))
            t_model = os.path.join(tmpdir, "brain", cids["model_sub"], ".system_generated", "tasks", "task-4.log")
            with open(t_model, "w", encoding="utf-8") as f:
                f.write(
                    f"[{dt_model.strftime('%H:%M:%S')}] [colab-run:model-sft] Allocated L4\n"
                    f"[{iso(int(9.05 * 3600)).replace('T', ' ').replace('Z', '')}] training\n"
                )
            os.utime(t_model, (ep(11.5), ep(11.5)))

            t_sync = os.path.join(tmpdir, "brain", cids["worker_vtx"], ".system_generated", "tasks", "task-5.log")
            with open(t_sync, "w", encoding="utf-8") as f:
                f.write("[sync] model-sft attempt 1/3 failed (rc=255): another `colab ssh` is connected\n")
            os.utime(t_sync, (ep(15.0), ep(15.0)))

            # 5) Read-only probe log mentioning sessions must NOT claim ownership
            t_probe = os.path.join(tmpdir, "brain", cids["probe_vtx"], ".system_generated", "tasks", "task-6.log")
            with open(t_probe, "w", encoding="utf-8") as f:
                f.write("=== Colab Account Live Usage ===\ncolab status -s alpha-gpu\ncolab status -s beta-a100\n")
            os.utime(t_probe, (ep(10.0), ep(10.0)))

            # History JSONL files (>25 spans total to verify truncation lift)
            def write_span_lines(rows_list: list[dict], h0: float, h1: float, endpoint: str, acc: str, extra: list[dict] | None = None) -> None:
                rows_list.append({"timestamp": iso(int(h0 * 3600)), "event_type": "session_created", "endpoint": endpoint, "accelerator": acc, "machine_shape": "STANDARD", "variant": "GPU"})
                for ex in extra or ():
                    rows_list.append(ex)
                rows_list.append({"timestamp": iso(int(h1 * 3600)), "event_type": "session_terminated", "reason": "stopped"})

            ccs_evs: list[dict] = []
            # Span 1: 02:02..05:00 -> alpha_sub (via task-1 + path)
            write_span_lines(ccs_evs, 2.05, 5.0, "ep-alpha-sub", "A100", [{"timestamp": iso(int(2.1 * 3600)), "event_type": "file_operation", "op": "upload", "local": "/Users/test/repo-alpha/b.zip"}])
            # Span 2: 11:00..12:00 -> alpha_sub (terminated at 12:00 BEFORE task-2 starts at 14:00:45 -> must use path + temporal alpha_sub)
            write_span_lines(ccs_evs, 11.0, 12.0, "ep-alpha-sub2", "A100", [{"timestamp": iso(int(11.1 * 3600)), "event_type": "file_operation", "op": "upload", "local": "/Users/test/repo-alpha/b.zip"}])
            # Span 3: 14:10..16:00 -> alpha_vtx (via task-2, NOT beta-v!)
            write_span_lines(ccs_evs, 14.15, 16.0, "ep-alpha-vtx", "L4", [{"timestamp": iso(int(14.2 * 3600)), "event_type": "file_operation", "op": "upload", "local": "/Users/test/repo-alpha/b.zip"}])
            with open(os.path.join(hist_dir, "alpha-gpu.jsonl"), "w", encoding="utf-8") as f:
                for r in ccs_evs:
                    f.write(json.dumps(r) + "\n")

            beta_evs: list[dict] = []
            # Span 4: 01:30..03:30 -> beta_sub (upload CID)
            write_span_lines(beta_evs, 1.5, 3.5, "ep-beta-orig", "L4", [{"timestamp": iso(int(1.6 * 3600)), "event_type": "file_operation", "op": "upload", "local": f"{tmpdir}/brain/{cids['beta_sub']}/scratch/b.tar.gz"}])
            # Span 5: 04:02..08:00 -> deploy_sub (runner task-3 overrides leftover download by beta_sub)
            write_span_lines(beta_evs, 4.03, 8.0, "ep-beta-deploy", "T4", [{"timestamp": iso(int(4.1 * 3600)), "event_type": "file_operation", "op": "download", "local": f"{tmpdir}/brain/{cids['beta_sub']}/scratch/p.json"}])
            # 24 extra short `beta-a100` spans under beta_sub to push total spans > 25 (30+ spans)
            for idx in range(24):
                t0_h = 8.1 + idx * 0.05
                write_span_lines(beta_evs, t0_h, t0_h + 0.04, f"ep-extra-{idx}", "T4", [{"timestamp": iso(int((t0_h + 0.01) * 3600)), "event_type": "file_operation", "op": "upload", "local": f"{tmpdir}/brain/{cids['beta_sub']}/scratch/x.tar"}])
            with open(os.path.join(hist_dir, "beta-a100.jsonl"), "w", encoding="utf-8") as f:
                for r in beta_evs:
                    f.write(json.dumps(r) + "\n")

            model_evs: list[dict] = []
            write_span_lines(model_evs, 9.05, 14.5, "ep-model-sft", "L4", [{"timestamp": iso(int(9.1 * 3600)), "event_type": "file_operation", "op": "upload", "local": "/tmp/ws.tar.gz"}])
            with open(os.path.join(hist_dir, "model-sft.jsonl"), "w", encoding="utf-8") as f:
                for r in model_evs:
                    f.write(json.dumps(r) + "\n")

            gem_evs: list[dict] = []
            write_span_lines(gem_evs, 9.0, 10.0, "ep-gem-cpu", "NONE", [{"timestamp": iso(int(9.1 * 3600)), "event_type": "file_operation", "op": "upload", "local": "/tmp/cpu.tar.gz"}])
            with open(os.path.join(hist_dir, "gemini-cpu.jsonl"), "w", encoding="utf-8") as f:
                for r in gem_evs:
                    f.write(json.dumps(r) + "\n")

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                colab_dir=colab_dir,
                colab_cache_path=os.path.join(tmpdir, "ccache.json"),
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=False,
                colab_run_state_dir=cr_dir,
            )
            res = collector.collect(window="all", now_epoch=ep(18.0))
            col = res["colab"]
            hist_by_ep = {h["endpoint"]: h for h in col["history"]}

            # Verify >25 spans are preserved (31 total)
            self.assertEqual(col["history_total_count"], 31)
            self.assertEqual(len(col["history"]), 31)

            # Subscription spans remain attributed to Subscription agents despite newer Vertex threads & cr_state
            self.assertEqual(hist_by_ep["ep-alpha-sub"]["thread_id"], cids["alpha_sub"])
            self.assertEqual(hist_by_ep["ep-alpha-sub"]["thread_provider"], "subscription")
            self.assertEqual(hist_by_ep["ep-alpha-sub2"]["thread_id"], cids["alpha_sub"])
            self.assertEqual(hist_by_ep["ep-alpha-sub2"]["thread_provider"], "subscription")
            self.assertEqual(hist_by_ep["ep-beta-orig"]["thread_id"], cids["beta_sub"])
            self.assertEqual(hist_by_ep["ep-beta-deploy"]["thread_id"], cids["deploy_sub"])
            self.assertEqual(hist_by_ep["ep-model-sft"]["thread_id"], cids["model_sub"])
            self.assertEqual(hist_by_ep["ep-gem-cpu"]["thread_id"], cids["deploy_sub"])

            # Vertex span attributed to `alpha-v` (NOT `beta-v`)
            self.assertEqual(hist_by_ep["ep-alpha-vtx"]["thread_id"], cids["alpha_vtx"])
            self.assertEqual(hist_by_ep["ep-alpha-vtx"]["thread_provider"], "vertex")

            # Total CCU unifies both Subscription and Vertex AI runs
            by_prov = col["ccu"]["by_provider"]
            self.assertGreater(by_prov["subscription"]["all_ccu"], 50.0)
            self.assertGreater(by_prov["vertex"]["all_ccu"], 5.0)
            self.assertAlmostEqual(
                col["ccu"]["all_used_ccu"],
                by_prov["subscription"]["all_ccu"] + by_prov["vertex"]["all_ccu"] + by_prov["unattributed"]["all_ccu"],
                delta=0.1,
            )

    def test_sku_rate_learning_ledger_dedup_and_sparkline(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger_p = os.path.join(tmpdir, "ccu_ledger.jsonl")
            fetcher = ColabCloudFetcher(
                colab_dir=os.path.join(tmpdir, "colab"),
                ledger_file=ledger_p,
            )

            # 1) Single-VM observation learns A100|HIGH_RAM = 13.10
            changed = fetcher.update_sku_calibration(
                {
                    "ccu": {"consumptionRateHourly": 13.10},
                    "vms": [{"endpoint": "ep-a", "accelerator": "A100", "machine_shape": 1}],
                },
                now=1000.0,
            )
            self.assertTrue(changed)
            self.assertEqual(fetcher.get_sku_rate("A100", "HIGH_RAM"), (13.10, "observed"))

            # 2) 1-VM addition learns G4|STANDARD via delta = 25.45 - 13.10 = 12.35
            changed2 = fetcher.update_sku_calibration(
                {
                    "ccu": {"consumptionRateHourly": 25.45},
                    "vms": [
                        {"endpoint": "ep-a", "accelerator": "A100", "machine_shape": 1},
                        {"endpoint": "ep-g", "accelerator": "G4", "machine_shape": 0},
                    ],
                },
                now=1060.0,
            )
            self.assertTrue(changed2)
            self.assertEqual(fetcher.get_sku_rate("G4", "STANDARD"), (12.35, "observed"))

            # 3) Residual deduction learns L4|STANDARD when paired with observed A100|HIGH_RAM
            changed3 = fetcher.update_sku_calibration(
                {
                    "ccu": {"consumptionRateHourly": 18.56},
                    "vms": [
                        {"endpoint": "ep-a", "accelerator": "A100", "machine_shape": 1},
                        {"endpoint": "ep-l1", "accelerator": "L4", "machine_shape": 0},
                        {"endpoint": "ep-l2", "accelerator": "L4", "machine_shape": 0},
                    ],
                },
                now=1200.0,
            )
            self.assertTrue(changed3)
            self.assertEqual(fetcher.get_sku_rate("L4", "STANDARD"), (2.73, "observed"))

            # 4) Persisted sku_rates.json reloads in a new fetcher
            fetcher2 = ColabCloudFetcher(
                colab_dir=os.path.join(tmpdir, "colab"),
                ledger_file=ledger_p,
            )
            self.assertEqual(fetcher2.get_sku_rate("G4", "STANDARD"), (12.35, "observed"))
            self.assertEqual(fetcher2.get_sku_rate("L4", "STANDARD"), (2.73, "observed"))

            # 5) Ledger deduplication (<600s identical points skipped, >=600s or balance change written)
            fetcher.record_ledger_point(1000, 100.0, 0.0, 0)
            fetcher.record_ledger_point(1060, 100.0, 0.0, 0)  # skipped
            fetcher.record_ledger_point(1120, 100.0, 0.0, 0)  # skipped
            fetcher.record_ledger_point(1650, 100.0, 0.0, 0)  # heartbeat >= 600s -> written
            fetcher.record_ledger_point(1680, 99.5, 13.1, 1)   # balance/rate changed -> written
            pts = fetcher.read_ledger()
            self.assertEqual(len(pts), 3)
            self.assertEqual([p["ts"] for p in pts], [1000, 1650, 1680])

            # 6) Mixed-fleet residual scaling preserves observed SKU rates without distortion
            mon = ColabMonitor(
                cli_dir=tmpdir,
                colab_dir=os.path.join(tmpdir, "colab"),
                cache_path=os.path.join(tmpdir, "cache.json"),
                ledger_path=ledger_p,
                enable_cloud_probe=True,
                colab_run_state_dir=os.path.join(tmpdir, "cr"),
            )
            mon.cloud_fetcher._fetched_at = 9999999999.0
            with open(ledger_p, "w", encoding="utf-8") as lf:
                for i in range(60):
                    lf.write(json.dumps({"ts": 10000 + i * 60, "balance": 300.0 - i * 0.5, "rate": 15.10, "vms": 2}) + "\n")
            mon.cloud_fetcher._data = {
                "ccu": {"currentBalance": 270.0, "consumptionRateHourly": 15.10, "assignmentsCount": 2},
                "vms": [
                    {"endpoint": "ep-a", "accelerator": "A100", "variant": 1, "machine_shape": 1, "hw": {"uptime_sec": 600}},
                    {"endpoint": "ep-t", "accelerator": "T4", "variant": 1, "machine_shape": 0, "hw": {"uptime_sec": 600}},
                ],
            }
            col = mon.collect(threads=[], find_root_fn=lambda x: x, window_seconds=5 * 3600, now_sec=13600)
            by_ep = {v["endpoint"]: v for v in col["active_vms"]}
            self.assertEqual(by_ep["ep-a"]["est_ccu_per_hr"], 13.10)
            self.assertEqual(by_ep["ep-a"]["rate_source"], "observed")
            self.assertEqual(by_ep["ep-t"]["est_ccu_per_hr"], 2.0)
            self.assertEqual(by_ep["ep-t"]["rate_source"], "calibrated")
            self.assertEqual(len(col["ccu"]["balance_sparkline"]), 40)
            self.assertGreater(col["ccu"]["balance_sparkline_span_sec"], 3000)

    def test_projects_rollup_gpu_procs_and_history_enrichment(self) -> None:
        from datetime import datetime, timezone

        procs = parse_gpu_procs("101, 512, python3; 202, 18432, /usr/bin/torchrun")
        self.assertEqual(len(procs), 2)
        self.assertEqual(procs[0]["name"], "torchrun")
        self.assertEqual(procs[0]["vram_mib"], 18432.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "annotations"))
            os.makedirs(os.path.join(tmpdir, "presence"))
            os.makedirs(os.path.join(tmpdir, "log"))
            colab_dir = os.path.join(tmpdir, "colab-cli")
            cr_dir = os.path.join(tmpdir, "colab-run-state")
            hist_dir = os.path.join(colab_dir, "history")
            os.makedirs(hist_dir)
            os.makedirs(cr_dir)

            cid_sub = "aaaaaaaa-1111-1111-1111-111111111111"
            cid_vtx = "bbbbbbbb-2222-2222-2222-222222222222"
            for cid in (cid_sub, cid_vtx):
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"))

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (cid_sub, "credit-sub", "", 1, "2026-12-03 10:00:00+00:00", '["file:///Users/test/repo-alpha"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    (cid_vtx, "credit-vtx", "", 1, "2026-12-03 15:00:00+00:00", '["file:///Users/test/repo-alpha"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                ],
            )
            conn.commit()
            conn.close()

            with open(os.path.join(tmpdir, "brain", cid_sub, ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-03T10:00:00Z", "model": "gemini-4-carbon-high", "input_tokens": 3000, "cache_read_tokens": 10000, "output_tokens": 400}) + "\n")
            with open(os.path.join(tmpdir, "brain", cid_vtx, ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-03T15:00:00Z", "model": "claude-opus-4-6", "input_tokens": 4000, "cache_read_tokens": 20000, "output_tokens": 800}) + "\n")

            dt_vtx = datetime.fromtimestamp(int(datetime(2026, 12, 3, 14, 55, 0, tzinfo=timezone.utc).timestamp()))
            dt_vtx_end = datetime.fromtimestamp(int(datetime(2026, 12, 3, 15, 5, 0, tzinfo=timezone.utc).timestamp()))
            with open(os.path.join(tmpdir, "log", f"cli-{dt_vtx.strftime('%Y%m%d_%H%M%S')}_vtx.log"), "w", encoding="utf-8") as f:
                f.write(f"I{dt_vtx.strftime('%m%d %H:%M:%S')}.000 1 server.go] Resuming conversation {cid_vtx}\n")
                f.write(f"I{dt_vtx.strftime('%m%d %H:%M:%S')}.100 1 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vertex-demo\n")
                f.write(f"I{dt_vtx_end.strftime('%m%d %H:%M:%S')}.000 1 conversation_manager.go] Stopping conversation stream\n")

            # History ended 3 hours ago (`12:00Z`..`13:00Z`, query at `16:00Z` with `window="1h"`)
            with open(os.path.join(hist_dir, "alpha-run.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": "2026-12-03T12:00:00+00:00", "event_type": "session_created", "endpoint": "ep-hist-match", "accelerator": "A100", "machine_shape": "STANDARD", "variant": "GPU"}) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-03T13:00:00+00:00", "event_type": "session_terminated", "reason": "stopped"}) + "\n")
            with open(os.path.join(hist_dir, "other-run.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": "2026-12-03T11:00:00+00:00", "event_type": "session_created", "endpoint": "ep-old-other", "accelerator": "T4", "machine_shape": "STANDARD", "variant": "GPU"}) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-03T11:30:00+00:00", "event_type": "session_terminated", "reason": "stopped"}) + "\n")

            with open(os.path.join(cr_dir, "alpha-run.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session": "alpha-run",
                        "phase": "SUCCEEDED",
                        "synced_files": 4,
                        "local_out": "/Users/test/repo-alpha/out",
                        "session_line": "[alpha-run] ep-hist-match | Hardware: A100 | Shape: Standard",
                        "updated_utc": "2026-12-03T13:00:02Z",
                    },
                    f,
                )
            with open(os.path.join(cr_dir, "other-run.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session": "other-run",
                        "phase": "FAILED",
                        "last_error": "OOM",
                        "session_line": "[other-run] ep-newer-mismatch | Hardware: T4 | Shape: Standard",
                        "updated_utc": "2026-12-03T14:00:00Z",
                    },
                    f,
                )

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                colab_dir=colab_dir,
                colab_cache_path=os.path.join(tmpdir, "ccache.json"),
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=False,
                colab_run_state_dir=cr_dir,
            )
            now_ep = int(datetime(2026, 12, 3, 16, 0, 0, tzinfo=timezone.utc).timestamp())
            res = collector.collect(window="1h", now_epoch=now_ep)

            col = res["colab"]
            # In 1h window (15:00..16:00Z), recent history is empty while history_all exposes all ended runs
            self.assertEqual(col["history_total_count"], 0)
            self.assertEqual(col["history_all_count"], 2)
            self.assertGreater(col["latest_history_ended_epoch"], 0)

            all_by_ep = {h["endpoint"]: h for h in col["history_all"]}
            self.assertEqual(all_by_ep["ep-hist-match"]["run_phase"], "SUCCEEDED")
            self.assertEqual(all_by_ep["ep-hist-match"]["synced_files"], 4)
            # Mismatched endpoint in other-run.json must NOT attach FAILED/OOM to ep-old-other
            self.assertEqual(all_by_ep["ep-old-other"]["run_phase"], "")

            # Cross-channel workspace project rollup
            self.assertEqual(res["summary"]["project_count"], 1)
            self.assertEqual(res["summary"]["cross_channel_project_count"], 1)
            proj = res["projects"][0]
            self.assertEqual(proj["workspace_short"], "repo-alpha")
            self.assertEqual(proj["providers"], ["subscription", "vertex"])
            self.assertEqual(proj["quota_projects"], ["proj-vertex-demo"])
            self.assertEqual(len(proj["members"]), 2)
            self.assertGreater(proj["vtx_cost_usd"], 0.0)
            self.assertGreater(proj["sub_all_cost_usd"], 0.0)
            self.assertGreater(proj["colab_all_ccu"], 0.0)

    def test_vertex_pricing_and_model_weights(self) -> None:
        # Gemini 4 Argon & Carbon: $4.00 in / $0.20 cache read / $20.00 out per 1M
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("gemini-4-argon-high", 1_000_000, 10_000_000, 500_000),
            4.0 + 2.0 + 10.0,
            places=6,
        )
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("gemini-4-carbon-high", 1_000_000, 10_000_000, 500_000),
            16.0,
            places=6,
        )
        # Gemini 4 Neon: $3.00 / $0.15 / $15.00
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("gemini-4-neon-high", 1_000_000, 10_000_000, 1_000_000),
            3.0 + 1.5 + 15.0,
            places=6,
        )
        # Gemini 4 Hydrogen & Tiered: $1.50 / $0.075 / $7.50
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("gemini-4-hydrogen-xhigh", 2_000_000, 20_000_000, 1_000_000),
            3.0 + 1.5 + 7.5,
            places=6,
        )
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("gemini-4-hydrogen-tiered-high", 2_000_000, 20_000_000, 1_000_000),
            12.0,
            places=6,
        )
        # Gemini 3.7/3.8 Flash (effective promo) & Gemini 3.1 Flash-Lite
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("gemini-3.8-flash-high", 1_000_000, 1_000_000, 1_000_000),
            0.75 + 0.075 + 3.75,
            places=6,
        )
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("gemini-3.1-flash-lite", 1_000_000, 1_000_000, 1_000_000),
            0.25 + 0.025 + 1.50,
            places=6,
        )
        # Gemini 3.1 Pro context tiering (>200K prompt tokens)
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("gemini-3.1-pro", 100_000, 50_000, 100_000),
            0.20 + 0.01 + 1.20,
            places=6,
        )
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("gemini-3.1-pro", 100_000, 150_000, 100_000),
            0.40 + 0.06 + 1.80,
            places=6,
        )
        # Claude 4.6 vs Claude 5.5 Opus / Sonnet
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("claude-opus-4-6", 1_000_000, 1_000_000, 1_000_000),
            5.0 + 0.5 + 25.0,
            places=6,
        )
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("claude-opus-5-5-high", 1_000_000, 1_000_000, 1_000_000),
            4.0 + 0.2 + 20.0,
            places=6,
        )
        self.assertAlmostEqual(
            estimate_vertex_cost_usd("claude-sonnet-5-5-medium", 1_000_000, 1_000_000, 1_000_000),
            2.0 + 0.1 + 10.0,
            places=6,
        )

        # Tier weight consistency: Argon == Carbon (1.0) > Neon (0.75) > Hydrogen (0.375) > Flash
        self.assertEqual(classify_model("gemini-4-argon-high"), ("gemini", 1.0))
        self.assertEqual(classify_model("gemini-4-carbon-high"), ("gemini", 1.0))
        self.assertEqual(classify_model("gemini-4-neon-high"), ("gemini", 0.75))
        self.assertEqual(classify_model("gemini-4-hydrogen-xhigh"), ("gemini", 0.375))
        self.assertLess(classify_model("gemini-3.7-flash")[1], classify_model("gemini-4-hydrogen-xhigh")[1])

    def test_subscription_api_equivalent_cost_and_isolation(self) -> None:
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            sub_cid = "aaaaaaaa-0000-0000-0000-000000000001"
            vtx_cid = "bbbbbbbb-0000-0000-0000-000000000002"
            os.makedirs(os.path.join(tmpdir, "log"))
            for cid in (sub_cid, vtx_cid):
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"))

            t0 = int(datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc).timestamp())
            loc0 = datetime.fromtimestamp(t0)

            with open(os.path.join(tmpdir, "brain", sub_cid, ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-04T10:00:00Z", "model": "gemini-4-carbon-high", "input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 0}) + "\n")
                f.write(json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-04T10:01:00Z", "model": "claude-sonnet-5-5-medium", "input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 0}) + "\n")

            with open(os.path.join(tmpdir, "brain", vtx_cid, ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-04T10:02:00Z", "model": "gemini-4-argon-high", "input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 0}) + "\n")

            loc_end = datetime.fromtimestamp(t0 + 300)
            with open(os.path.join(tmpdir, "log", f"cli-{loc0.strftime('%Y%m%d_%H%M%S')}.log"), "w", encoding="utf-8") as f:
                ts = loc0.strftime("%m%d %H:%M:%S")
                ts_end = loc_end.strftime("%m%d %H:%M:%S")
                f.write(f"I{ts}.000 1 server.go] Resuming conversation {vtx_cid}\n")
                f.write(f"I{ts}.100 1 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vertex-demo\n")
                f.write(f"I{ts_end}.000 1 conversation_manager.go] Stopping conversation stream\n")

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                colab_dir=os.path.join(tmpdir, "colab-none"),
                colab_cache_path=os.path.join(tmpdir, "ccache.json"),
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=False,
                colab_run_state_dir=os.path.join(tmpdir, "cr-state"),
            )
            res = collector.collect(window="all", now_epoch=t0 + 600)
            self.assertAlmostEqual(res["summary"]["est_cost_usd"], 6.0, places=4)
            self.assertAlmostEqual(res["summary"]["gemini_est_cost_usd"], 4.0, places=4)
            self.assertAlmostEqual(res["summary"]["claude_est_cost_usd"], 2.0, places=4)
            self.assertAlmostEqual(res["summary"]["vertex_est_cost_usd"], 4.0, places=4)
            self.assertAlmostEqual(res["vertex"]["summary"]["est_cost_usd"], 4.0, places=4)

    def test_quota_token_capacity_estimation(self) -> None:
        now_ep = int(datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc).timestamp())

        def iso_at(ep: int) -> str:
            return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "log"))
            cids = {
                "pre": "11111111-1111-1111-1111-111111111111",
                "sub_gem": "22222222-2222-2222-2222-222222222222",
                "sub_cld": "33333333-3333-3333-3333-333333333333",
                "vtx": "44444444-4444-4444-4444-444444444444",
            }
            for cid in cids.values():
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"))

            # Pre-window sub step (-10d): proves covers_full_window=True while excluded from 7d used sum
            with open(os.path.join(tmpdir, "brain", cids["pre"], ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "step_index": 1, "type": "PLANNER_RESPONSE",
                    "created_at": iso_at(now_ep - 10 * 86400),
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 9_000_000, "cache_read_tokens": 0, "output_tokens": 0,
                }) + "\n")

            # Gemini 7d subscription steps (within [-3d, now]):
            # total in=1M, cache=10M, out=500K => weighted=4.5M, gross=11.5M, billable=1.5M, cost=$16.0
            with open(os.path.join(tmpdir, "brain", cids["sub_gem"], ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                gem_steps = [
                    (now_ep - 2 * 86400, 400_000, 4_000_000, 200_000),
                    (now_ep - 1 * 86400, 400_000, 4_000_000, 200_000),
                    (now_ep - 6 * 3600, 200_000, 2_000_000, 100_000),  # >5h ago so historical 5h peak is non-zero
                ]
                for idx, (ep, i_t, c_t, o_t) in enumerate(gem_steps, 1):
                    f.write(json.dumps({
                        "step_index": idx, "type": "PLANNER_RESPONSE",
                        "created_at": iso_at(ep), "model": "gemini-4-carbon-high",
                        "input_tokens": i_t, "cache_read_tokens": c_t, "output_tokens": o_t,
                    }) + "\n")

            # Claude 5h & 7d subscription steps (3 steps inside last 1h):
            # total in=300K, cache=0, out=300K => mult=1.5 => weighted=2.7M, billable=600K, cost=$3.60
            with open(os.path.join(tmpdir, "brain", cids["sub_cld"], ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                for idx, offset_sec in enumerate((3600, 1800, 600), 1):
                    f.write(json.dumps({
                        "step_index": idx, "type": "PLANNER_RESPONSE",
                        "created_at": iso_at(now_ep - offset_sec),
                        "model": "claude-sonnet-5-5-medium",
                        "input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 100_000,
                    }) + "\n")

            # Vertex AI session inside current window -> MUST be excluded from subscription capacity calibration
            with open(os.path.join(tmpdir, "brain", cids["vtx"], ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "step_index": 1, "type": "PLANNER_RESPONSE",
                    "created_at": iso_at(now_ep - 300),
                    "model": "claude-opus-5-5-high",
                    "input_tokens": 50_000_000, "cache_read_tokens": 0, "output_tokens": 10_000_000,
                }) + "\n")

            loc_vtx = datetime.fromtimestamp(now_ep - 600)
            loc_end = datetime.fromtimestamp(now_ep - 60)
            with open(os.path.join(tmpdir, "log", f"cli-{loc_vtx.strftime('%Y%m%d_%H%M%S')}.log"), "w", encoding="utf-8") as f:
                f.write(f"I{loc_vtx.strftime('%m%d %H:%M:%S')}.000 1 server.go] Resuming conversation {cids['vtx']}\n")
                f.write(f"I{loc_vtx.strftime('%m%d %H:%M:%S')}.100 1 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vertex-demo\n")
                f.write(f"I{loc_end.strftime('%m%d %H:%M:%S')}.000 1 conversation_manager.go] Stopping conversation stream\n")

            qcache_path = os.path.join(tmpdir, "qcache.json")
            with open(qcache_path, "w", encoding="utf-8") as f:
                json.dump({
                    "fetched_at": now_ep - 30,
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini 3 / 4 Pro",
                                "buckets": [
                                    {"window": "5h", "remaining_fraction": 1.0, "reset_time": iso_at(now_ep + 5 * 3600)},
                                    {"window": "7d", "remaining_fraction": 0.80, "reset_time": iso_at(now_ep + 4 * 86400)},
                                ],
                            },
                            {
                                "name": "Claude / GPT",
                                "buckets": [
                                    {"window": "5h", "remaining_fraction": 0.60, "reset_time": iso_at(now_ep + 3 * 3600)},
                                    {"window": "7d", "remaining_fraction": 0.50, "reset_time": iso_at(now_ep + 5 * 86400)},
                                ],
                            },
                        ],
                    },
                }, f)

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=qcache_path,
                colab_dir=os.path.join(tmpdir, "colab-none"),
                colab_cache_path=os.path.join(tmpdir, "ccache.json"),
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=False,
                colab_run_state_dir=os.path.join(tmpdir, "cr-state"),
                codex_dir=os.path.join(tmpdir, "codex-none"),
                dsh_dir=os.path.join(tmpdir, "dsh-none"),
            )
            collector.quota_fetcher._fetching = True

            res = collector.collect(window="7d", now_epoch=now_ep)
            cap = res["quota"]["capacity_summary"]

            gem_wk = cap["gemini"]["weekly"]
            self.assertEqual(gem_wk["status"], "calibrated")
            self.assertTrue(gem_wk["covers_full_window"])
            self.assertEqual(gem_wk["used"]["calls"], 3)
            self.assertAlmostEqual(gem_wk["used"]["weighted"], 4_500_000.0, places=1)
            self.assertAlmostEqual(gem_wk["total"]["weighted"], 22_500_000.0, places=1)
            self.assertEqual(gem_wk["total"]["gross_tokens"], 57_500_000)
            self.assertEqual(gem_wk["total"]["billable_tokens"], 7_500_000)
            self.assertAlmostEqual(gem_wk["total"]["est_cost_usd"], 80.0, places=2)
            self.assertAlmostEqual(gem_wk["remaining"]["est_cost_usd"], 64.0, places=2)
            self.assertAlmostEqual(gem_wk["per_1pct"]["est_cost_usd"], 0.80, places=2)

            gem_5h = cap["gemini"]["window_5h"]
            self.assertEqual(gem_5h["status"], "idle")
            self.assertIsNone(gem_5h["total"])
            # Historical 5h sliding peak captures the standalone 200K/2M/100K step (6h ago)
            self.assertEqual(cap["gemini"]["hist_peak_5h"]["calls"], 1)

            cld_5h = cap["claude_gpt"]["window_5h"]
            self.assertEqual(cld_5h["status"], "calibrated")
            self.assertAlmostEqual(cld_5h["used"]["weighted"], 2_700_000.0, places=1)
            self.assertAlmostEqual(cld_5h["total"]["weighted"], 6_750_000.0, places=1)
            self.assertAlmostEqual(cld_5h["total"]["est_cost_usd"], 9.0, places=2)

            cld_wk = cap["claude_gpt"]["weekly"]
            self.assertAlmostEqual(cld_wk["total"]["weighted"], 5_400_000.0, places=1)
            self.assertAlmostEqual(cld_wk["total"]["est_cost_usd"], 7.2, places=2)

            # Removing pre-window history should downgrade covers_full_window -> partial_window
            os.remove(os.path.join(tmpdir, "brain", cids["pre"], ".system_generated", "logs", "transcript.jsonl"))
            collector._transcript_cache.clear()
            res_partial = collector.collect(window="7d", now_epoch=now_ep)
            self.assertEqual(res_partial["quota"]["capacity_summary"]["gemini"]["weekly"]["status"], "partial_window")

    def test_codex_collector_dedup_subagents_and_pricing(self) -> None:
        # Verify GPT-6 <=272K vs >272K surcharge and secret sanitization
        self.assertEqual(codex_model_rates_usd("gpt-6.2-astra", 100_000), (8.00, 0.40, 40.00))
        self.assertEqual(codex_model_rates_usd("gpt-6.2-astra", 300_000), (16.00, 0.80, 60.00))
        self.assertAlmostEqual(
            estimate_codex_cost_usd("gpt-6.2-sol", 1_000_000, 1_000_000, 100_000, prompt_total=100_000),
            2.00 + 0.10 + 1.00,
            places=6,
        )
        self.assertIn("[REDACTED]", sanitize_preview("use key sk-proj-abcdef1234567890 here"))

        now_ep = int(datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmpdir:
            codex_dir = os.path.join(tmpdir, ".codex")
            sess_sub = os.path.join(codex_dir, "sessions", "2026", "12", "04")
            arch_dir = os.path.join(codex_dir, "archived_sessions")
            lock_dir = os.path.join(codex_dir, "thread-writer-locks")
            os.makedirs(sess_sub)
            os.makedirs(arch_dir)
            os.makedirs(lock_dir)

            root_uuid = "11111111-aaaa-bbbb-cccc-000000000001"
            child_uuid = "22222222-aaaa-bbbb-cccc-000000000002"
            pruned_uuid = "33333333-aaaa-bbbb-cccc-000000000003"

            with open(os.path.join(codex_dir, "config.toml"), "w", encoding="utf-8") as f:
                f.write('model = "gpt-6.2-astra"\nmodel_provider = "example_relay"\n[mcp_servers.demo]\nurl = "x"\n')
            with open(os.path.join(codex_dir, "session_index.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"id": root_uuid, "thread_name": "Codex Paper Kernel"}) + "\n")

            root_rollout = os.path.join(sess_sub, f"rollout-2026-12-04T10-00-00-{root_uuid}.jsonl")
            with open(root_rollout, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": "2026-12-04T11:00:00Z", "type": "session_meta", "payload": {"id": root_uuid, "cwd": "/Users/test/proj-cdx", "model_provider": "example_relay"}}) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-04T11:00:01Z", "type": "turn_context", "payload": {"model": "gpt-6.2-astra", "cwd": "/Users/test/proj-cdx"}}) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-04T11:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Inspect repo token sk-secret1234567890"}}) + "\n")
                # Step 1: 100K input (90K cached -> 10K uncached), 1K output (incl. 400 reasoning)
                tok_ev1 = {
                    "timestamp": "2026-12-04T11:05:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 100_000, "cached_input_tokens": 90_000, "cache_write_input_tokens": 0, "output_tokens": 1_000, "reasoning_output_tokens": 400},
                            "last_token_usage": {"input_tokens": 100_000, "cached_input_tokens": 90_000, "output_tokens": 1_000, "reasoning_output_tokens": 400},
                        },
                    },
                }
                f.write(json.dumps(tok_ev1) + "\n")
                # Duplicate snapshot -> must be deduplicated
                f.write(json.dumps(tok_ev1) + "\n")
                # Step 2: delta 300K input (250K cached -> 50K uncached), 2K output (1K reasoning), >272K context triggers 2x/1.5x
                f.write(json.dumps({
                    "timestamp": "2026-12-04T11:10:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 400_000, "cached_input_tokens": 340_000, "cache_write_input_tokens": 0, "output_tokens": 3_000, "reasoning_output_tokens": 1_400},
                            "last_token_usage": {"input_tokens": 300_000, "cached_input_tokens": 250_000, "output_tokens": 2_000, "reasoning_output_tokens": 1_000},
                        },
                    },
                }) + "\n")

            # Child subagent rollout inside archived_sessions: includes replayed ancestor session_meta!
            child_rollout = os.path.join(arch_dir, f"rollout-2026-12-04T11-08-00-{child_uuid}.jsonl")
            with open(child_rollout, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": "2026-12-04T11:08:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": child_uuid,
                        "session_id": root_uuid,
                        "cwd": "/Users/test/proj-cdx",
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_uuid, "depth": 1, "agent_nickname": "verifier"}}},
                    },
                }) + "\n")
                # Replayed ancestor session_meta must NOT overwrite child session_id/parent_id!
                f.write(json.dumps({
                    "timestamp": "2026-11-01T00:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": root_uuid, "source": "vscode"},
                }) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-04T11:08:01Z", "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\n")
                f.write(json.dumps({
                    "timestamp": "2026-12-04T11:09:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 20_000, "cached_input_tokens": 15_000, "output_tokens": 500, "reasoning_output_tokens": 100},
                            "last_token_usage": {"input_tokens": 20_000, "cached_input_tokens": 15_000, "output_tokens": 500, "reasoning_output_tokens": 100},
                        },
                    },
                }) + "\n")

            # Forked rollout whose first token_count carries 5B inherited parent total while last_token_usage is 10K
            fork_uuid = "44444444-aaaa-bbbb-cccc-000000000004"
            fork_rollout = os.path.join(sess_sub, f"rollout-2026-12-04T11-20-00-{fork_uuid}.jsonl")
            with open(fork_rollout, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": "2026-12-04T11:20:00Z",
                    "type": "session_meta",
                    "payload": {"id": fork_uuid, "session_id": root_uuid, "forked_from_id": root_uuid, "attached_thread": True, "cwd": "/Users/test/proj-cdx"},
                }) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-04T11:20:01Z", "type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_id": fork_uuid, "thread_settings": {"model": "gpt-6.2-sol"}}}) + "\n")
                f.write(json.dumps({
                    "timestamp": "2026-12-04T11:21:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 5_000_010_000, "cached_input_tokens": 4_500_005_000, "output_tokens": 20_000_200, "reasoning_output_tokens": 5_000_000},
                            "last_token_usage": {"input_tokens": 10_000, "cached_input_tokens": 5_000, "output_tokens": 200, "reasoning_output_tokens": 50},
                        },
                    },
                }) + "\n")

            # Guardian subagent rollout (source.subagent.other = guardian + top-level parent_thread_id)
            guard_uuid = "55555555-aaaa-bbbb-cccc-000000000005"
            guard_rollout = os.path.join(arch_dir, f"rollout-2026-12-04T11-22-00-{guard_uuid}.jsonl")
            with open(guard_rollout, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": "2026-12-04T11:22:00Z",
                    "type": "session_meta",
                    "payload": {"id": guard_uuid, "parent_thread_id": fork_uuid, "source": {"subagent": {"other": "guardian"}}},
                }) + "\n")
                f.write(json.dumps({"timestamp": "2026-12-04T11:22:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 2_000, "cached_input_tokens": 1_000, "output_tokens": 100}, "last_token_usage": {"input_tokens": 2_000, "cached_input_tokens": 1_000, "output_tokens": 100}}}}) + "\n")

            # SQLite state_5.sqlite with pruned DB-only row + edge
            db_p = os.path.join(codex_dir, "state_5.sqlite")
            conn = sqlite3.connect(db_p)
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, updated_at INTEGER, source TEXT, model_provider TEXT, cwd TEXT, title TEXT, tokens_used INTEGER, archived INTEGER, model TEXT, first_user_message TEXT, agent_nickname TEXT, agent_path TEXT)")
            conn.execute("CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (pruned_uuid, "/missing/old.jsonl", now_ep - 86400, now_ep - 43200, "cli", "example_relay", "/Users/test/old", "Old Pruned Session", 999_999, 1, "gpt-5.4", "old", "", ""))
            conn.execute("INSERT INTO thread_spawn_edges VALUES (?, ?)", (root_uuid, child_uuid))
            conn.commit()
            conn.close()

            # Hold lock on root_uuid to mark active
            lock_p = os.path.join(lock_dir, f"{root_uuid}.lock")
            lock_fd = os.open(lock_p, os.O_CREAT | os.O_RDWR)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                cdx = CodexCollector(codex_dir=codex_dir)
                out = cdx.collect(window="5h", now_epoch=now_ep)
                s = out["summary"]
                self.assertEqual(s["root_thread_count"], 2)  # root_uuid + fork_uuid
                self.assertEqual(s["active_terminal_count"], 1)
                self.assertEqual(s["total_subagent_runs"], 2)  # child_uuid + guard_uuid
                # Calls: 2 root + 1 child + 1 fork + 1 guard = 5
                self.assertEqual(s["calls"], 5)
                # Tokens: root(10K+50K, 90K+250K, 3K) + child(5K, 15K, 500) + fork(5K, 5K, 200) + guard(1K, 1K, 100)
                self.assertEqual(s["in_tokens"], 71_000)
                self.assertEqual(s["cache_tokens"], 361_000)
                self.assertEqual(s["out_tokens"], 3_800)
                self.assertEqual(s["reasoning_tokens"], 1_550)
                self.assertEqual(s["gross_tokens"], 71_000 + 361_000 + 3_800)

                # Cost: 1.2925 + fork_sol(5K*2+5K*0.1+200*10)/1M=0.0125 + guard_astra(default 1K*8+1K*0.4+100*40)/1M=0.0124 => 1.3174
                self.assertAlmostEqual(s["est_cost_usd"], 1.3174, places=4)
                self.assertEqual(out["archived_db_only"]["count"], 1)
                self.assertEqual(out["archived_db_only"]["total_tokens"], 999_999)

                by_id = {t["id"]: t for t in out["threads"]}
                t0 = by_id[root_uuid]
                self.assertEqual(t0["title"], "Codex Paper Kernel")
                self.assertEqual(t0["subagent_count"], 1)
                self.assertIn("[REDACTED]", t0["preview"])
                self.assertEqual(t0["resume_cmd"], f"codex resume {root_uuid}")
                self.assertEqual(t0["peak_context_tokens"], 300_000)

                tf = by_id[fork_uuid]
                self.assertEqual(tf["subagent_count"], 1)
                self.assertEqual(tf["children"][0]["agent_name"], "guardian")

                # Incremental append check
                with open(root_rollout, "a", encoding="utf-8") as f:
                    f.write(json.dumps({
                        "timestamp": "2026-12-04T11:15:00Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 420_000, "cached_input_tokens": 350_000, "cache_write_input_tokens": 0, "output_tokens": 3_200, "reasoning_output_tokens": 1_450},
                                "last_token_usage": {"input_tokens": 20_000, "cached_input_tokens": 10_000, "output_tokens": 200, "reasoning_output_tokens": 50},
                            },
                        },
                    }) + "\n")
                out2 = cdx.collect(window="5h", now_epoch=now_ep)
                self.assertEqual(out2["summary"]["calls"], 6)
                self.assertEqual(out2["summary"]["in_tokens"], 81_000)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

    def test_deepseek_collector_peak_pricing_and_subagents(self) -> None:
        # 2026-12-04 is Friday; 10:30 UTC+8 is Peak (02:30 UTC); 13:00 UTC+8 is Lunch Off-Peak (05:00 UTC)
        bj_tz = timezone(timedelta(hours=8))
        peak_ep = int(datetime(2026, 12, 4, 10, 30, 0, tzinfo=bj_tz).timestamp())
        lunch_ep = int(datetime(2026, 12, 4, 13, 0, 0, tzinfo=bj_tz).timestamp())
        sat_ep = int(datetime(2026, 12, 5, 10, 30, 0, tzinfo=bj_tz).timestamp())

        self.assertTrue(is_deepseek_peak_bj(peak_ep))
        self.assertFalse(is_deepseek_peak_bj(lunch_ep))
        self.assertFalse(is_deepseek_peak_bj(sat_ep))

        # DeepSeek Pro: Peak ¥9/¥0.3/¥27 per 1M; Off-Peak 50% OFF (¥4.5/¥0.15/¥13.5)
        usd_pk, cny_pk, pk_flag = estimate_deepseek_cost("deepseek-pro", peak_ep, 500_000, 1_000_000, 500_000, 100_000)
        self.assertTrue(pk_flag)
        # miss = 500K + 500K cacheWrite = 1M => ¥9.0 + ¥0.30 + ¥2.70 = ¥12.00
        self.assertAlmostEqual(cny_pk, 12.00, places=4)
        usd_off, cny_off, off_flag = estimate_deepseek_cost("deepseek-pro", sat_ep, 500_000, 1_000_000, 500_000, 100_000)
        self.assertFalse(off_flag)
        self.assertAlmostEqual(cny_off, 6.00, places=4)
        self.assertAlmostEqual(usd_off, usd_pk * 0.5, places=6)

        with tempfile.TemporaryDirectory() as tmpdir:
            dsh_dir = os.path.join(tmpdir, ".dsh")
            root_fid = "session-aaaa1111"
            child_fid = "session-bbbb2222"
            root_dir = os.path.join(dsh_dir, "sessions", "20261204", root_fid)
            child_dir = os.path.join(dsh_dir, "sessions", "20261204", child_fid)
            pc_dir = os.path.join(dsh_dir, "storages", "session_projcache", "sessions")
            os.makedirs(root_dir)
            os.makedirs(child_dir)
            os.makedirs(pc_dir)

            with open(os.path.join(dsh_dir, "storages", "workspace.json"), "w", encoding="utf-8") as f:
                json.dump({"global": {"archivedSessionIds": [], "pinnedSessionIds": [root_fid]}}, f)
            with open(os.path.join(pc_dir, f"{root_fid}.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "record": {
                        "identity": {"cwd": "/Users/test/dsh-proj"},
                        "rows": {"title": {"val": "DeepSeek Research Run Bearer secret-abc123456"}},
                    }
                }, f)

            root_jsonl = os.path.join(root_dir, "session.v4.jsonl")
            with open(root_jsonl, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "session", "id": root_fid, "cwd": "/Users/test/dsh-proj", "createdAt": peak_ep * 1000}) + "\n")
                f.write(json.dumps({"type": "request/header", "data": {"header": {"config": {"model": "deepseek-pro", "provider": "deepseek-account"}}}}) + "\n")
                f.write(json.dumps({"type": "subagent/catalog", "data": {"childId": child_fid, "name": "explorer", "label": "Scan logs"}}) + "\n")
                f.write(json.dumps({"type": "assistant/message", "time": peak_ep * 1000, "data": {"model": "deepseek-pro", "usage": {"inputTokens": 500_000, "cacheReadTokens": 1_000_000, "cacheWriteTokens": 500_000, "outputTokens": 100_000}}}) + "\n")
                f.write(json.dumps({"type": "assistant/message", "time": lunch_ep * 1000, "data": {"model": "deepseek-flash", "usage": {"inputTokens": 1_000_000, "cacheReadTokens": 10_000_000, "cacheWriteTokens": 0, "outputTokens": 500_000}}}) + "\n")

            child_jsonl = os.path.join(child_dir, "session.v4.jsonl")
            with open(child_jsonl, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "session", "id": child_fid, "parentSession": root_fid, "delegationDepth": 1, "cwd": "/Users/test/dsh-proj", "createdAt": lunch_ep * 1000}) + "\n")
                f.write(json.dumps({"type": "assistant/message", "time": lunch_ep * 1000, "data": {"model": "deepseek-flash", "usage": {"inputTokens": 500_000, "cacheReadTokens": 0, "cacheWriteTokens": 0, "outputTokens": 100_000}}}) + "\n")

            lock_p = os.path.join(root_dir, "session.lock")
            lock_fd = os.open(lock_p, os.O_CREAT | os.O_RDWR)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                now_ep = lunch_ep + 300
                # Test direct DeepSeekCollector + integration through AgyTokenCollector + CLI report
                cli_dir = os.path.join(tmpdir, "agy-cli")
                os.makedirs(cli_dir)
                collector = AgyTokenCollector(
                    cli_dir=cli_dir,
                    include_desktop=False,
                    quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                    colab_dir=os.path.join(tmpdir, "colab-none"),
                    colab_cache_path=os.path.join(tmpdir, "ccache.json"),
                    colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                    enable_colab_cloud=False,
                    colab_run_state_dir=os.path.join(tmpdir, "cr-state"),
                    codex_dir=os.path.join(tmpdir, "codex-none"),
                    dsh_dir=dsh_dir,
                    zstd_bin="",
                )
                collector.quota_fetcher._fetching = True
                res = collector.collect(window="5h", now_epoch=now_ep)
                dsh = res["deepseek"]
                ds = dsh["summary"]
                self.assertTrue(dsh["available"])
                self.assertEqual(ds["root_thread_count"], 1)
                self.assertEqual(ds["active_terminal_count"], 1)
                self.assertEqual(ds["total_subagent_runs"], 1)
                self.assertEqual(ds["calls"], 3)
                self.assertEqual(ds["peak_calls"], 1)
                self.assertEqual(ds["offpeak_calls"], 2)
                # Root peak: ¥12.00; Root lunch flash offpeak: 1M*1 + 10M*0.02 + 0.5M*4 = ¥3.20; Child flash offpeak: 0.5M*1 + 0.1M*4 = ¥0.90 => ¥16.10
                self.assertAlmostEqual(ds["peak_cost_cny"], 12.00, places=4)
                self.assertAlmostEqual(ds["offpeak_cost_cny"], 4.10, places=4)
                self.assertAlmostEqual(ds["est_cost_cny"], 16.10, places=4)

                th0 = dsh["threads"][0]
                self.assertTrue(th0["pinned"])
                self.assertEqual(th0["resume_cmd"], f"dsh tui --resume {root_fid}")
                self.assertIn("[REDACTED]", th0["title"])

                cli_txt = render_cli_report(res)
                self.assertIn("DeepSeek Harness", cli_txt)
                self.assertIn("¥16.10", cli_txt)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

    def test_aistudio_pricing_normalization_and_redaction(self) -> None:
        self.assertTrue(is_aistudio_auth_method("gemini_api_key"))
        self.assertTrue(is_aistudio_auth_method("GEMINI-API-KEY"))
        self.assertTrue(is_aistudio_auth_method("api_key"))
        self.assertTrue(is_aistudio_auth_method("aistudio"))
        self.assertFalse(is_aistudio_auth_method("adc"))
        self.assertFalse(is_aistudio_auth_method("consumer"))

        self.assertEqual(provider_from_auth_method("gemini_api_key"), "aistudio")
        self.assertEqual(provider_from_auth_method("adc"), "vertex")
        self.assertEqual(provider_from_auth_method("consumer"), "subscription")

        self.assertEqual(
            normalize_aistudio_model_name(
                "gemini-api://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-pro-preview"
            ),
            "gemini-3.1-pro-preview",
        )
        self.assertEqual(normalize_aistudio_model_name("gemini-api:gemini-2.5-flash"), "gemini-2.5-flash")
        self.assertEqual(normalize_aistudio_model_name("gemini-3-flash-preview"), "gemini-3-flash-preview")

        # Gemini 3.1 Pro <=200K vs >200K context tiering
        self.assertEqual(aistudio_model_rates_usd("gemini-3.1-pro-preview", 100_000), (2.00, 0.20, 12.00))
        self.assertEqual(aistudio_model_rates_usd("gemini-3.1-pro-preview", 250_000), (4.00, 0.40, 18.00))
        self.assertAlmostEqual(
            estimate_aistudio_cost_usd(
                "gemini-api://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-pro-preview",
                50_000,
                100_000,
                10_000,
            ),
            (50_000 * 2.00 + 100_000 * 0.20 + 10_000 * 12.00) / 1_000_000.0,
            places=6,
        )
        self.assertAlmostEqual(
            estimate_aistudio_cost_usd("gemini-3.1-pro-preview", 50_000, 200_000, 10_000),
            (50_000 * 4.00 + 200_000 * 0.40 + 10_000 * 18.00) / 1_000_000.0,
            places=6,
        )

        # Gemini 2.5 Pro <=200K vs >200K
        self.assertEqual(aistudio_model_rates_usd("gemini-2.5-pro", 120_000), (1.25, 0.125, 10.00))
        self.assertEqual(aistudio_model_rates_usd("gemini-2.5-pro", 210_000), (2.50, 0.25, 15.00))

        # Flash / Flash-Lite / Gemini 4 families
        self.assertEqual(aistudio_model_rates_usd("gemini-3-flash-preview"), (0.50, 0.05, 3.00))
        self.assertEqual(aistudio_model_rates_usd("gemini-3.1-flash-lite-preview"), (0.25, 0.025, 1.50))
        self.assertEqual(aistudio_model_rates_usd("gemini-4-argon-high"), (4.00, 0.20, 20.00))
        self.assertEqual(aistudio_model_rates_usd("gemini-4-neon-high"), (3.00, 0.15, 15.00))
        self.assertEqual(aistudio_model_rates_usd("gemini-4-hydrogen-high"), (1.50, 0.075, 7.50))

        # Secret redaction helpers (synthetic keys only; preserves &alt=json query tail)
        fake_ai_key = "AIza" + "SyDummyTestKey1234567890"
        fake_aq_key = "AQ." + "AbC123FakeToken9876543210"
        fake_sk_key = "sk-test" + "1234567890abcdef"
        sample_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={fake_ai_key}&alt=json"
        red_url = redact_secret_text(sample_url)
        self.assertIn("?key=[REDACTED]&alt=json", red_url)
        self.assertNotIn(fake_ai_key, red_url)

        colab_red = redact_secrets(f"curl '{sample_url}' -H 'Authorization: Bearer {fake_aq_key}' GEMINI_API_KEY={fake_aq_key}")
        self.assertIn("?key=REDACTED&alt=json", colab_red)
        self.assertNotIn(fake_ai_key, colab_red)
        self.assertNotIn(fake_aq_key, colab_red)

        preview_red = clean_user_preview(f"<USER_REQUEST>\nGEMINI_API_KEY={fake_ai_key} use {fake_sk_key}\n</USER_REQUEST>")
        self.assertNotIn(fake_ai_key, preview_red)
        self.assertNotIn(fake_sk_key, preview_red)
        self.assertIn("[REDACTED]", preview_red)

    def test_aistudio_collector_isolation_quota_colab_projects_cli_and_http(self) -> None:
        now_ep = int(time.time())

        def iso_at(ep: int) -> str:
            return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def sql_at(ep: int) -> str:
            return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")

        with tempfile.TemporaryDirectory() as tmpdir:
            for d in ("annotations", "presence", "log", "brain"):
                os.makedirs(os.path.join(tmpdir, d), exist_ok=True)
            colab_dir = os.path.join(tmpdir, "colab-cli")
            os.makedirs(os.path.join(colab_dir, "history"), exist_ok=True)
            qcache_path = os.path.join(tmpdir, "qcache.json")

            def make_collector() -> AgyTokenCollector:
                c = AgyTokenCollector(
                    cli_dir=tmpdir,
                    include_desktop=False,
                    quota_cache_path=qcache_path,
                    colab_dir=colab_dir,
                    colab_cache_path=os.path.join(tmpdir, "ccache.json"),
                    colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                    enable_colab_cloud=False,
                    colab_run_state_dir=os.path.join(tmpdir, "cr-state"),
                    codex_dir=os.path.join(tmpdir, "codex-none"),
                    dsh_dir=os.path.join(tmpdir, "dsh-none"),
                )
                c.quota_fetcher._fetching = True
                return c

            # 1) Empty / standby state before AI Studio settings or sessions exist
            res_standby = make_collector().collect(window="5h", now_epoch=now_ep)
            self.assertEqual(res_standby["aistudio"]["summary"]["all_calls"], 0)
            self.assertEqual(res_standby["aistudio"]["config"]["status"], "standby")
            self.assertEqual(res_standby["summary"]["aistudio_all_calls"], 0)

            # 2) Non-secret settings.json readiness inspection ("ready", redacting synthetic secrets)
            fake_cfg_key = "AQ." + "FakeCfgSecret9876543210abcd"
            with open(os.path.join(tmpdir, "settings.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "modelProvider": "gemini",
                        "model": "gemini-api://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-pro-preview",
                        "apiKey": fake_cfg_key,
                        "customModels": [
                            {
                                "id": "gemini-api://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash",
                                "displayName": "My Flash",
                                "url": f"https://generativelanguage.googleapis.com/v1beta?key={fake_cfg_key}&alt=json",
                            }
                        ],
                    },
                    f,
                )
            res_ready = make_collector().collect(window="5h", now_epoch=now_ep)
            cfg_ready = res_ready["aistudio"]["config"]
            self.assertEqual(cfg_ready["status"], "ready")
            self.assertTrue(cfg_ready["gemini_provider_enabled"])
            self.assertEqual(cfg_ready["active_model"], "gemini-3.1-pro-preview")
            self.assertEqual(cfg_ready["custom_models"][0]["model"], "gemini-2.5-flash")
            self.assertNotIn(fake_cfg_key, json.dumps(res_ready))

            # 3) Multi-channel isolation: Subscription + ChainedAuth AI Studio + mid-session switch + child subagent
            cids = {
                "pre_sub": "11111111-aaaa-1111-1111-111111111111",
                "sub_root": "22222222-bbbb-2222-2222-222222222222",
                "ais_root": "33333333-cccc-3333-3333-333333333333",
                "ais_child": "44444444-dddd-4444-4444-444444444444",
                "mix_root": "55555555-eeee-5555-5555-555555555555",
            }
            for cid in cids.values():
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"), exist_ok=True)

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (cids["pre_sub"], "pre-sub", "", 1, sql_at(now_ep - 10 * 86400), '["file:///Users/test/proj-tri"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    (cids["sub_root"], "tri-sub", "", 3, sql_at(now_ep - 3600), '["file:///Users/test/proj-tri"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    (cids["ais_root"], "tri-aistudio", f"key={'AIza' + 'FakePreviewLeak9876543210'}", 2, sql_at(now_ep - 1550), '["file:///Users/test/proj-tri"]', "CASCADE_RUN_STATUS_RUNNING", "", 0, "", "antigravity-cli", ""),
                    (cids["ais_child"], "", "", 1, sql_at(now_ep - 1600), '["file:///Users/test/proj-tri"]', "CASCADE_RUN_STATUS_IDLE", cids["ais_root"], 1, "researcher", "antigravity-cli", ""),
                    (cids["mix_root"], "tri-switched", "", 3, sql_at(now_ep - 200), '["file:///Users/test/proj-tri"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                ],
            )
            conn.commit()
            conn.close()

            def write_tr(cid: str, rows: list[dict]) -> None:
                p = os.path.join(tmpdir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
                with open(p, "w", encoding="utf-8") as f:
                    for r in rows:
                        f.write(json.dumps(r) + "\n")

            # Pre-window subscription step (proves covers_full_window for quota)
            write_tr(
                cids["pre_sub"],
                [{
                    "step_index": 1, "type": "PLANNER_RESPONSE",
                    "created_at": iso_at(now_ep - 10 * 86400),
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 10_000,
                }],
            )
            # 3 Subscription Gemini steps in current 5h/7d window: 1M in, 0 cache, 0 out -> $4.00, weighted=1.0M
            write_tr(
                cids["sub_root"],
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso_at(now_ep - 7200), "model": "gemini-4-carbon-high", "input_tokens": 400_000, "cache_read_tokens": 0, "output_tokens": 0},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": iso_at(now_ep - 5400), "model": "gemini-4-carbon-high", "input_tokens": 400_000, "cache_read_tokens": 0, "output_tokens": 0},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": iso_at(now_ep - 3600), "model": "gemini-4-carbon-high", "input_tokens": 200_000, "cache_read_tokens": 0, "output_tokens": 0},
                ],
            )
            # Huge AI Studio root step + child step -> must NEVER pollute subscription quota calibration
            fake_tr_key = "AIza" + "FakePreviewLeak9876543210"
            write_tr(
                cids["ais_root"],
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": iso_at(now_ep - 1800), "content": f"<USER_REQUEST>\nTest GEMINI_API_KEY={fake_tr_key}\n</USER_REQUEST>"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso_at(now_ep - 1700), "model": "gemini-api://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-pro-preview", "input_tokens": 500_000, "cache_read_tokens": 5_000_000, "output_tokens": 100_000},
                ],
            )
            write_tr(
                cids["ais_child"],
                [{
                    "step_index": 1, "type": "PLANNER_RESPONSE",
                    "created_at": iso_at(now_ep - 1600),
                    "model": "gemini-3-flash-preview",
                    "input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 200_000,
                }],
            )
            # Mid-session switch thread: consumer (-1200s) -> gemini_api_key (-600s) -> adc (-300s)
            write_tr(
                cids["mix_root"],
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso_at(now_ep - 1200), "model": "gemini-4-carbon-high", "input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 0},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": iso_at(now_ep - 600), "model": "gemini-3-flash-preview", "input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 0},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": iso_at(now_ep - 300), "model": "gemini-4-argon-high", "input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 0},
                ],
            )

            # Log 1: ChainedAuth fallback without applyAuthResult for ais_root (still active)
            loc_ais = datetime.fromtimestamp(now_ep - 1800)
            loc_ais_turn = datetime.fromtimestamp(now_ep - 1700)
            loc_ais_hb = datetime.fromtimestamp(now_ep - 1550)
            ais_log_p = os.path.join(tmpdir, "log", f"cli-{loc_ais.strftime('%Y%m%d_%H%M%S')}_ais.log")
            with open(ais_log_p, "w", encoding="utf-8") as f:
                f.write(f"I{loc_ais.strftime('%m%d %H:%M:%S')}.000 1 auth.go] ChainedAuth: authenticated via gemini_api_key (tier=paid)\n")
                f.write(f"I{loc_ais.strftime('%m%d %H:%M:%S')}.100 1 server.go] Created conversation {cids['ais_root']}\n")
                f.write(f"I{loc_ais_turn.strftime('%m%d %H:%M:%S')}.200 1 server.go] Sending user message to conversation {cids['ais_root']}\n")
                f.write(f"I{loc_ais_hb.strftime('%m%d %H:%M:%S')}.000 1 server.go] Streaming conversation {cids['ais_root']}\n")
            os.utime(ais_log_p, (now_ep - 10, now_ep - 10))

            # Log 2: Mid-session switch in mix_root (consumer -> gemini_api_key -> adc)
            t_sw0 = now_ep - 1250
            t_sw1 = now_ep - 900
            t_sw2 = now_ep - 450
            t_sw_end = now_ep - 200
            mix_log_p = os.path.join(tmpdir, "log", f"cli-{datetime.fromtimestamp(t_sw0).strftime('%Y%m%d_%H%M%S')}_mix.log")
            with open(mix_log_p, "w", encoding="utf-8") as f:
                f.write(f"I{datetime.fromtimestamp(t_sw0).strftime('%m%d %H:%M:%S')}.000 1 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=consumer, quotaProject=\n")
                f.write(f"I{datetime.fromtimestamp(t_sw0 + 10).strftime('%m%d %H:%M:%S')}.000 1 server.go] Created conversation {cids['mix_root']}\n")
                f.write(f"I{datetime.fromtimestamp(t_sw1).strftime('%m%d %H:%M:%S')}.000 1 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=gemini_api_key, quotaProject=\n")
                f.write(f"I{datetime.fromtimestamp(t_sw2).strftime('%m%d %H:%M:%S')}.000 1 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vertex-demo\n")
                f.write(f"I{datetime.fromtimestamp(t_sw_end).strftime('%m%d %H:%M:%S')}.000 1 conversation_manager.go] Stopping conversation stream\n")
            os.utime(mix_log_p, (t_sw_end, t_sw_end))

            # Quota cache: Gemini Weekly 80% left (used 20%)
            with open(qcache_path, "w", encoding="utf-8") as f:
                json.dump({
                    "fetched_at": now_ep - 15,
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini 3 / 4 Pro",
                                "buckets": [
                                    {"window": "5h", "remaining_fraction": 1.0, "reset_time": iso_at(now_ep + 5 * 3600)},
                                    {"window": "7d", "remaining_fraction": 0.80, "reset_time": iso_at(now_ep + 4 * 86400)},
                                ],
                            }
                        ]
                    },
                }, f)

            # Colab active VM + terminated history session attributed to ais_root
            with open(os.path.join(colab_dir, "sessions.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "ais-a100": {
                        "name": "ais-a100",
                        "endpoint": "ep-ais-vm",
                        "url": "https://8080-ep-ais-vm.us-east1.prod.r.colab.dev",
                        "accelerator": "A100",
                        "variant": "GPU",
                        "machine_shape": "STANDARD",
                        "running": f"exec(train.py?key={fake_tr_key}&alt=json)",
                    }
                }, f)
            os.makedirs(os.path.join(tmpdir, "brain", cids["ais_root"], "scratch"), exist_ok=True)
            with open(os.path.join(tmpdir, "brain", cids["ais_root"], "scratch", "colab_session.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "ais-a100": {
                        "name": "ais-a100",
                        "endpoint": "ep-ais-vm",
                        "url": "https://8080-ep-ais-vm.us-east1.prod.r.colab.dev",
                        "accelerator": "A100",
                        "variant": "GPU",
                        "machine_shape": "STANDARD",
                    }
                }, f)
            with open(os.path.join(colab_dir, "history", "ais-a100.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_at(now_ep - 1800), "event_type": "session_created", "endpoint": "ep-ais-vm", "accelerator": "A100", "variant": "GPU", "machine_shape": "STANDARD"}) + "\n")
            with open(os.path.join(colab_dir, "history", "ais-old.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_at(now_ep - 7200), "event_type": "session_created", "endpoint": "ep-ais-hist", "accelerator": "T4", "variant": "GPU", "machine_shape": "STANDARD"}) + "\n")
                f.write(json.dumps({"timestamp": iso_at(now_ep - 6000), "event_type": "file_operation", "op": "upload", "local": f"{tmpdir}/brain/{cids['ais_root']}/scratch/run.py"}) + "\n")
                f.write(json.dumps({"timestamp": iso_at(now_ep - 3600), "event_type": "session_terminated", "reason": "stopped"}) + "\n")

            lock_p = os.path.join(tmpdir, "presence", f"{cids['ais_root']}.lock")
            lock_fd = os.open(lock_p, os.O_CREAT | os.O_RDWR)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                collector = make_collector()
                res = collector.collect(window="5h", now_epoch=now_ep)

                ais = res["aistudio"]
                ais_s = ais["summary"]
                self.assertEqual(ais["config"]["status"], "active")
                self.assertEqual(ais_s["root_thread_count"], 2)  # ais_root + mix_root AI Studio step
                self.assertEqual(ais_s["active_terminal_count"], 1)  # only ais_root locked+active on aistudio
                self.assertEqual(ais_s["total_subagent_runs"], 1)  # ais_child
                self.assertEqual(ais_s["calls"], 3)

                # Cost check:
                # 1) ais_root >200K Pro (500K in + 5M cache => 5.5M ctx): (500K*4 + 5M*0.4 + 100K*18)/1M = $5.80
                # 2) ais_child 3-Flash: (1M*0.50 + 200K*3.00)/1M = $1.10
                # 3) mix_root step2 3-Flash: 1M*0.50/1M = $0.50
                # Total = $7.40
                self.assertAlmostEqual(ais_s["est_cost_usd"], 7.40, places=4)
                self.assertEqual(res["summary"]["aistudio_calls"], 3)
                self.assertEqual(res["summary"]["aistudio_active_count"], 1)
                self.assertAlmostEqual(res["summary"]["aistudio_est_cost_usd"], 7.40, places=4)

                # Normalized custom model name surfaced in aistudio.models
                ais_models = {m["model"] for m in ais["models"]}
                self.assertIn("gemini-3.1-pro-preview", ais_models)
                self.assertNotIn("gemini-api://", json.dumps(list(ais_models)))

                # Channel isolation on Subscription and Vertex
                self.assertEqual(res["summary"]["calls"], 4)  # sub_root(3) + mix_root step1(1)
                self.assertAlmostEqual(res["summary"]["est_cost_usd"], 4.40, places=4)
                self.assertEqual(res["vertex"]["summary"]["calls"], 1)  # mix_root step3(1)
                self.assertAlmostEqual(res["vertex"]["summary"]["est_cost_usd"], 4.00, places=4)

                # Subscription quota calibration MUST exclude AI Studio + Vertex
                gem_wk = res["quota"]["capacity_summary"]["gemini"]["weekly"]
                self.assertEqual(gem_wk["status"], "calibrated")
                self.assertEqual(gem_wk["used"]["calls"], 4)
                self.assertAlmostEqual(gem_wk["used"]["est_cost_usd"], 4.40, places=4)
                self.assertAlmostEqual(gem_wk["total"]["est_cost_usd"], 22.00, places=2)

                # Colab attribution -> by_provider.aistudio (both active VM and history span)
                col = res["colab"]
                self.assertEqual(col["active_vms"][0]["thread_provider"], "aistudio")
                self.assertEqual(col["history"][0]["thread_provider"], "aistudio")
                self.assertEqual(col["ccu"]["by_provider"]["aistudio"]["active_gpus"], 1)
                self.assertGreater(col["ccu"]["by_provider"]["aistudio"]["all_ccu"], 1.0)

                # 3-channel workspace rollup
                self.assertEqual(res["summary"]["cross_channel_project_count"], 1)
                proj = res["projects"][0]
                self.assertEqual(proj["providers"], ["aistudio", "subscription", "vertex"])
                self.assertEqual(proj["ais_active"], 1)
                self.assertAlmostEqual(proj["ais_cost_usd"], 7.40, places=4)
                self.assertAlmostEqual(proj["vtx_cost_usd"], 4.00, places=4)
                self.assertAlmostEqual(proj["sub_cost_usd"], 4.40, places=4)

                # Secret redaction across entire serialized payload
                serialized = json.dumps(res)
                self.assertNotIn(fake_tr_key, serialized)
                self.assertNotIn(fake_cfg_key, serialized)

                # CLI output
                cli_txt = render_cli_report(res)
                self.assertIn("AI Studio (active)", cli_txt)
                self.assertIn("$7.40", cli_txt)
                self.assertIn("Free: $0", cli_txt)

                # HTTP handler live route check
                handler_cls = create_handler(collector)

                def invoke_get(path: str) -> bytes:
                    raw_req = f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("utf-8")
                    out_buf = io.BytesIO()

                    class DummySocket:
                        def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                            return io.BytesIO(raw_req) if "r" in mode else out_buf

                        def sendall(self, data: bytes) -> None:
                            out_buf.write(data)

                    handler_cls(DummySocket(), ("127.0.0.1", 12345), None)  # type: ignore[arg-type]
                    return out_buf.getvalue().split(b"\r\n\r\n", 1)[1]

                api_out = json.loads(invoke_get("/api/stats?window=5h").decode("utf-8"))
                self.assertAlmostEqual(api_out["aistudio"]["summary"]["est_cost_usd"], 7.40, places=4)
                html_out = invoke_get("/").decode("utf-8")
                self.assertIn('id="page-aistudio"', html_out)
                self.assertIn('id="ais-tier-toggle"', html_out)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

    def test_colab_six_stage_agent_lifecycle_pipeline_cli_and_http(self) -> None:
        now_ep = int(time.time())

        def iso_at(ep: int) -> str:
            return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def sql_at(ep: int) -> str:
            return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")

        with tempfile.TemporaryDirectory() as tmpdir:
            for d in ("annotations", "presence", "log"):
                os.makedirs(os.path.join(tmpdir, d), exist_ok=True)
            colab_dir = os.path.join(tmpdir, "colab-cli")
            cr_dir = os.path.join(tmpdir, "colab-run-state")
            run_logs_dir = os.path.join(tmpdir, "run-logs")
            os.makedirs(os.path.join(colab_dir, "history"), exist_ok=True)
            os.makedirs(cr_dir, exist_ok=True)
            os.makedirs(run_logs_dir, exist_ok=True)

            cid_main = "77777777-aaaa-bbbb-cccc-111111111111"
            os.makedirs(os.path.join(tmpdir, "brain", cid_main, ".system_generated", "logs"), exist_ok=True)
            os.makedirs(os.path.join(tmpdir, "brain", cid_main, ".system_generated", "tasks"), exist_ok=True)

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid_main, "lcfuzz-v", "", 1, sql_at(now_ep - 60), f'["file://{tmpdir}/ws/lcfuzz"]', "CASCADE_RUN_STATUS_RUNNING", "", 0, "", "antigravity-cli", ""),
            )
            conn.commit()
            conn.close()

            with open(os.path.join(tmpdir, "brain", cid_main, ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso_at(now_ep - 60), "model": "gemini-4-carbon-high", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100}) + "\n")

            grab_log = os.path.join(run_logs_dir, "colab_run_job-grab.log")
            with open(grab_log, "w", encoding="utf-8") as f:
                f.write("=== colab-run session=job-grab ===\n[Round 2] Requesting L4 via US SOCKS5 127.0.0.1:10808\nL4 -> HTTP_503_STOCKOUT\n")

            teardown_log = os.path.join(run_logs_dir, "colab_run_job-teardown.log")
            with open(teardown_log, "w", encoding="utf-8") as f:
                f.write('[COLAB-RUN-DONE] {"exit_code": 0, "sync_seq": 4, "synced_files": 9}\nSyncing results to Google Drive via Mac rclone\n')

            fake_hf = "AIza" + "FakeColabLeak998877665544"
            states_payloads = {
                "job-grab": {
                    "session": "job-grab",
                    "project": "lcfuzz",
                    "phase": "INITIALIZING",
                    "pid": 41001,
                    "gpu_tier": "a100-std",
                    "gpu_ladder": ["A100", "L4", "T4"],
                    "grab_round": 2,
                    "last_grab_results": [{"candidate": "A100", "code": "HTTP_503_STOCKOUT", "elapsed_sec": 3.2}, {"candidate": "L4", "code": "HTTP_412_CONCURRENCY_CAP", "elapsed_sec": 1.1}],
                    "log_file": grab_log,
                    "repo_root": f"{tmpdir}/ws/lcfuzz",
                    "started_utc": iso_at(now_ep - 90),
                    "updated_utc": iso_at(now_ep - 5),
                },
                "job-teardown": {
                    "session": "job-teardown",
                    "project": "lcfuzz",
                    "phase": "RUNNING",
                    "pid": 41002,
                    "sync_mode": "host_rclone_bridge",
                    "gdrive_path": "gdrive:lcfuzz/teardown",
                    "allocated_gpu": "T4",
                    "session_line": "[job-teardown] ep-td | Hardware: T4 | Shape: Standard | Variant: GPU",
                    "host_pulled_seq": 4,
                    "gdrive_synced_seq": 3,
                    "synced_files": 9,
                    "synced_bytes": 1048576,
                    "vm_manifest": {"finished_utc": iso_at(now_ep - 4), "exit_code": 0, "sync_seq": 4, "synced_files": 9},
                    "log_file": teardown_log,
                    "repo_root": f"{tmpdir}/ws/lcfuzz",
                    "started_utc": iso_at(now_ep - 900),
                    "updated_utc": iso_at(now_ep - 3),
                },
                "job-ok": {
                    "session": "job-ok",
                    "project": "lcfuzz",
                    "phase": "SUCCEEDED",
                    "pid": 41003,
                    "sync_mode": "host_rclone_bridge",
                    "gdrive_path": "gdrive:lcfuzz/ok",
                    "allocated_gpu": "A100-hm",
                    "reused_warm_session": True,
                    "session_line": "[job-ok] ep-ok | Hardware: A100 | Shape: High-RAM | Variant: GPU",
                    "host_pulled_seq": 3,
                    "gdrive_synced_seq": 3,
                    "synced_files": 12,
                    "synced_bytes": 52428800,
                    "gdrive_synced": True,
                    "vm_released": True,
                    "exit_code": 0,
                    "vm_manifest": {"exit_code": 0, "sync_seq": 3, "synced_files": 12, "sync_errors": 0},
                    "repo_root": f"{tmpdir}/ws/lcfuzz",
                    "started_utc": iso_at(now_ep - 1800),
                    "updated_utc": iso_at(now_ep - 300),
                    "finished_utc": iso_at(now_ep - 300),
                },
                "job-hold": {
                    "session": "job-hold",
                    "project": "lcfuzz",
                    "phase": "FAILED_HELD_WARM",
                    "pid": 41004,
                    "sync_mode": "host_rclone_bridge",
                    "gdrive_path": "gdrive:lcfuzz/hold",
                    "allocated_gpu": "L4",
                    "session_line": "[job-hold] ep-hold | Hardware: L4 | Shape: Standard | Variant: GPU",
                    "host_pulled_seq": 1,
                    "gdrive_synced_seq": 1,
                    "synced_files": 2,
                    "gdrive_synced": True,
                    "vm_released": False,
                    "hold_token": "htok-1",
                    "last_error": f"crash key={fake_hf}",
                    "repo_root": f"{tmpdir}/ws/lcfuzz",
                    "started_utc": iso_at(now_ep - 400),
                    "updated_utc": iso_at(now_ep - 200),
                },
                "job-kw": {
                    "session": "job-kw",
                    "project": "lcfuzz",
                    "phase": "SUCCEEDED_HELD_WARM",
                    "pid": 41005,
                    "sync_mode": "host_rclone_bridge",
                    "gdrive_path": "gdrive:lcfuzz/kw",
                    "allocated_gpu": "A100",
                    "session_line": "[job-kw] ep-kw | Hardware: A100 | Shape: Standard | Variant: GPU",
                    "host_pulled_seq": 2,
                    "gdrive_synced_seq": 2,
                    "synced_files": 5,
                    "gdrive_synced": True,
                    "vm_released": False,
                    "exit_code": 0,
                    "vm_manifest": {"exit_code": 0, "sync_seq": 2, "missing_expected_files": ["ckpt/final.pt"]},
                    "repo_root": f"{tmpdir}/ws/lcfuzz",
                    "started_utc": iso_at(now_ep - 700),
                    "updated_utc": iso_at(now_ep - 50),
                },
                "job-manstop": {
                    "session": "job-manstop",
                    "phase": "STOPPED_MANUALLY",
                    "pid": 41006,
                    "allocated_gpu": "L4",
                    "session_line": "[job-manstop] ep-man | Hardware: L4 | Shape: Standard | Variant: GPU",
                    "host_pulled_seq": 2,
                    "gdrive_synced_seq": 2,
                    "vm_released": True,
                    "repo_root": f"{tmpdir}/ws/lcfuzz",
                    "updated_utc": iso_at(now_ep - 400),
                },
                "job-allocfail": {
                    "session": "job-allocfail",
                    "phase": "ALLOCATION_FAILED",
                    "pid": 41007,
                    "gpu_tier": "h100",
                    "gpu_ladder": ["H100", "A100-hm"],
                    "grab_round": 3,
                    "last_grab_results": [{"candidate": "H100", "code": "HTTP_503_STOCKOUT", "elapsed_sec": 2.0}],
                    "last_error": "all tiers stockout",
                    "repo_root": f"{tmpdir}/ws/lcfuzz",
                    "started_utc": iso_at(now_ep - 600),
                    "updated_utc": iso_at(now_ep - 500),
                    "finished_utc": iso_at(now_ep - 500),
                },
                "job-lost": {
                    "session": "job-lost",
                    "phase": "RUNNING",
                    "pid": 99998,
                    "allocated_gpu": "T4",
                    "repo_root": f"{tmpdir}/ws/lcfuzz",
                    "started_utc": iso_at(now_ep - 500),
                    "updated_utc": iso_at(now_ep - 300),
                },
                "job-dryrun": {
                    "session": "job-dryrun",
                    "project": "lcfuzz",
                    "phase": "DRY_RUN_OK",
                    "pid": 41008,
                    "gpu_tier": "l4",
                    "gpu_ladder": ["L4", "A100"],
                    "vm_released": True,
                    "repo_root": f"{tmpdir}/ws/lcfuzz",
                    "started_utc": iso_at(now_ep - 120),
                    "updated_utc": iso_at(now_ep - 1),
                },
            }
            for sname, payload in states_payloads.items():
                with open(os.path.join(cr_dir, f"{sname}.json"), "w", encoding="utf-8") as f:
                    json.dump(payload, f)

            with open(os.path.join(colab_dir, "sessions.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "job-teardown": {"name": "job-teardown", "endpoint": "ep-td", "accelerator": "T4", "variant": "GPU", "machine_shape": "STANDARD"},
                        "job-hold": {"name": "job-hold", "endpoint": "ep-hold", "accelerator": "L4", "variant": "GPU", "machine_shape": "STANDARD"},
                        "job-kw": {"name": "job-kw", "endpoint": "ep-kw", "accelerator": "A100", "variant": "GPU", "machine_shape": "STANDARD"},
                    },
                    f,
                )

            colab_cache = os.path.join(tmpdir, "colab_cache.json")
            with open(colab_cache, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "fetched_at": now_ep - 5,
                        "data": {
                            "ccu": {"currentBalance": 150.0, "consumptionRateHourly": 13.64, "assignmentsCount": 3},
                            "vms": [
                                {"endpoint": "ep-td", "accelerator": "T4", "variant": 1, "machine_shape": 0, "url": "https://8080-ep-td.us-west1.prod.r.colab.dev", "kernels": [{"id": "k1", "execution_state": "idle", "connections": 0}], "hw": {"uptime_sec": 900, "gpu_util_pct": 0.0, "vram_used_mib": 0.0, "vram_total_mib": 15360.0}},
                                {"endpoint": "ep-hold", "accelerator": "L4", "variant": 1, "machine_shape": 0, "url": "https://8080-ep-hold.us-east1.prod.r.colab.dev", "kernels": [{"id": "k2", "execution_state": "idle", "connections": 0}], "hw": {"uptime_sec": 400, "gpu_util_pct": 0.0, "vram_used_mib": 0.0, "vram_total_mib": 23034.0}},
                                {"endpoint": "ep-kw", "accelerator": "A100", "variant": 1, "machine_shape": 0, "url": "https://8080-ep-kw.us-central1.prod.r.colab.dev", "kernels": [{"id": "k3", "execution_state": "idle", "connections": 0}], "hw": {"uptime_sec": 700, "gpu_util_pct": 0.0, "vram_used_mib": 0.0, "vram_total_mib": 40960.0}},
                            ],
                        },
                    },
                    f,
                )

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                colab_dir=colab_dir,
                colab_cache_path=colab_cache,
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=True,
                colab_run_state_dir=cr_dir,
            )
            collector.quota_fetcher._fetching = True
            collector.colab_monitor.cloud_fetcher._fetched_at = 9999999999.0
            collector.colab_monitor._ps_cache_at = 9999999999.0
            collector.colab_monitor._ps_cached = collector.colab_monitor._scan_host_processes(
                ps_override=(
                    "  PID  PPID ELAPSED COMMAND\n"
                    "  901     1 05:00:00 ssh -N -D 127.0.0.1:10808 us-proxy\n"
                    f" 7000     1 01:00:00 agy -r {cid_main}\n"
                    "41001  7000   01:30 python /Users/u/.local/bin/colab-run run -s job-grab\n"
                    "41002  7000   15:00 python /Users/u/.local/bin/colab-run run -s job-teardown\n"
                    "41005  7000   11:40 python /Users/u/.local/bin/colab-run run -s job-kw --keep-warm\n"
                    "42001     1   03:20 python /Users/u/.local/bin/colab-run _reap-if-idle -s job-hold --hold-token htok-1 --delay-sec 600\n"
                )
            )

            res = collector.collect(window="5h", now_epoch=now_ep)
            col = res["colab"]
            jobs = {j["session"]: j for j in col["agent_jobs_all"]}
            self.assertEqual(len(jobs), 9)
            for scope in ("agent_jobs", "agent_jobs_all"):
                with self.subTest(scope=scope):
                    ordered = [job["session"] for job in col[scope]]
                    self.assertLess(ordered.index("job-grab"), ordered.index("job-dryrun"))
                    self.assertLess(ordered.index("job-dryrun"), ordered.index("job-hold"))
                    self.assertLess(ordered.index("job-hold"), ordered.index("job-lost"))
                    self.assertLess(ordered.index("job-lost"), ordered.index("job-manstop"))
                    self.assertLess(ordered.index("job-lost"), ordered.index("job-allocfail"))

            # 1) Queuing / grabbing before any VM exists
            jg = jobs["job-grab"]
            self.assertTrue(jg["is_live"])
            self.assertEqual(jg["overall_state"], "grabbing")
            self.assertEqual(jg["current_step"], 1)
            self.assertEqual(jg["grab_round"], 2)
            self.assertTrue(jg["us_proxy_active"])
            self.assertEqual(jg["stages"][0]["status"], "active")
            self.assertEqual(jg["stages"][1]["status"], "pending")
            self.assertEqual(jg["thread_id"], cid_main)

            # 2) Live finally: final_sync teardown
            jtd = jobs["job-teardown"]
            self.assertTrue(jtd["is_live"])
            self.assertEqual(jtd["overall_state"], "teardown")
            self.assertEqual(jtd["effective_phase"], "FINAL_SYNCING")
            self.assertEqual(jtd["stages"][3]["status"], "done")
            self.assertEqual(jtd["stages"][4]["status"], "active")
            self.assertEqual(jtd["stages"][5]["status"], "pending")

            # 3) Clean completed SUCCEEDED
            jok = jobs["job-ok"]
            self.assertFalse(jok["is_live"])
            self.assertEqual(jok["overall_state"], "succeeded")
            self.assertTrue(jok["reused_warm_session"])
            self.assertFalse(jok["sync_issue"])
            self.assertEqual([s["status"] for s in jok["stages"]], ["done", "done", "done", "done", "done", "done"])

            # 4) Failed warm hold with exact 400s reaper countdown & secret redaction
            jh = jobs["job-hold"]
            self.assertTrue(jh["is_live"])
            self.assertEqual(jh["overall_state"], "hold")
            self.assertEqual(jh["reaper_remaining_sec"], 400)
            self.assertEqual(jh["stages"][3]["status"], "failed")
            self.assertEqual(jh["stages"][5]["status"], "hold")
            self.assertNotIn(fake_hf, json.dumps(res))

            # 5) Keep-warm unreleased + missing_expected_files sync warning
            jkw = jobs["job-kw"]
            self.assertTrue(jkw["is_live"])
            self.assertTrue(jkw["keep_warm_unreleased"])
            self.assertTrue(jkw["sync_issue"])
            self.assertEqual(jkw["stages"][4]["status"], "warn")
            self.assertEqual(jkw["stages"][5]["status"], "warn")

            # Active VM card has colab_run metadata & 6 stages
            vms_by_name = {v["name"]: v for v in col["active_vms"]}
            self.assertEqual(len(vms_by_name["job-kw"]["stages"]), 6)
            self.assertEqual(vms_by_name["job-kw"]["colab_run"]["sync_mode"], "host_rclone_bridge")

            # 6) STOPPED_MANUALLY without vm_manifest or gdrive_synced key
            jms = jobs["job-manstop"]
            self.assertFalse(jms["is_live"])
            self.assertEqual(jms["overall_state"], "stopped")
            self.assertEqual(jms["stages"][3]["status"], "aborted")
            self.assertEqual(jms["stages"][4]["status"], "done")
            self.assertEqual(jms["stages"][5]["status"], "done")

            # 7) ALLOCATION_FAILED -> 0 CCU
            jaf = jobs["job-allocfail"]
            self.assertFalse(jaf["is_live"])
            self.assertEqual(jaf["overall_state"], "failed")
            self.assertEqual(jaf["est_ccu_burned"], 0.0)
            self.assertEqual([s["status"] for s in jaf["stages"]], ["failed", "skipped", "skipped", "skipped", "skipped", "done"])

            # 8) Dead runner PID -> PROCESS_LOST
            jlost = jobs["job-lost"]
            self.assertFalse(jlost["is_live"])
            self.assertTrue(jlost["process_lost"])
            self.assertEqual(jlost["overall_state"], "lost")

            # 9) DRY_RUN_OK -> 0 CCU, stages 2..5 skipped, 1 & 6 done
            jdry = jobs["job-dryrun"]
            self.assertFalse(jdry["is_live"])
            self.assertEqual(jdry["overall_state"], "succeeded")
            self.assertEqual(jdry["est_ccu_burned"], 0.0)
            self.assertEqual([s["status"] for s in jdry["stages"]], ["done", "skipped", "skipped", "skipped", "skipped", "done"])

            # Summary & diagnostic kinds
            self.assertEqual(res["summary"]["colab_grabbing_count"], 1)
            self.assertEqual(res["summary"]["colab_warm_hold_count"], 2)
            diag_kinds = {d["kind"] for d in res["diagnostics"]}
            self.assertIn("colab_warm_hold", diag_kinds)
            self.assertIn("colab_keep_warm", diag_kinds)
            self.assertIn("colab_sync_warning", diag_kinds)

            # CLI + HTTP verification
            cli_out = render_cli_report(res)
            self.assertIn("[job-grab]", cli_out)
            self.assertIn("[1/6]", cli_out)
            self.assertNotIn(fake_hf, cli_out)

            handler_cls = create_handler(collector)

            def invoke_get(path: str) -> bytes:
                raw_req = f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("utf-8")
                out_buf = io.BytesIO()

                class DummySocket:
                    def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                        return io.BytesIO(raw_req) if "r" in mode else out_buf

                    def sendall(self, data: bytes) -> None:
                        out_buf.write(data)

                handler_cls(DummySocket(), ("127.0.0.1", 12345), None)  # type: ignore[arg-type]
                return out_buf.getvalue().split(b"\r\n\r\n", 1)[1]

            api_out = json.loads(invoke_get("/api/stats?window=5h").decode("utf-8"))
            self.assertEqual(len(api_out["colab"]["agent_jobs_all"]), 9)
            diag_kinds_full = {d["kind"] for d in api_out["diagnostics"]}
            self.assertIn("colab_process_lost", diag_kinds_full)
            self.assertIn("colab_alloc_failed", diag_kinds_full)
            html_out = invoke_get("/").decode("utf-8")
            self.assertIn('id="colab-lifecycle-panel"', html_out)
            self.assertIn('id="colab-jobs-list"', html_out)
            self.assertIn('id="colab-slots-pill"', html_out)
            self.assertLess(
                html_out.index('id="colab-vms-grid"'),
                html_out.index('id="colab-lifecycle-panel"'),
            )

    def test_colab_phase2_history_substeps_slots_and_offline_crosscheck(self) -> None:
        now_ep = int(time.time())
        iso_at = lambda ep: datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        fake_sk = "sk-" + "TestSecretOpenAI1234567890"
        fake_aiza = "AIza" + "TestSecretGoogle1234567890"

        with tempfile.TemporaryDirectory() as tmpdir:
            for d in ("annotations", "presence", "log"):
                os.makedirs(os.path.join(tmpdir, d), exist_ok=True)
            colab_dir = os.path.join(tmpdir, "colab-cli")
            cr_dir = os.path.join(tmpdir, "colab-run-state")
            run_logs_dir = os.path.join(tmpdir, "run-logs")
            os.makedirs(os.path.join(colab_dir, "history"), exist_ok=True)
            os.makedirs(cr_dir, exist_ok=True)
            os.makedirs(run_logs_dir, exist_ok=True)

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            conn.commit()
            conn.close()

            # Shared runner log with 3 distinct run_id sections + HB lines + leaked tokens
            shared_log = os.path.join(run_logs_dir, "colab_run_exp-hist.log")
            with open(shared_log, "w", encoding="utf-8") as f:
                f.write(
                    f"=== colab-run session=exp-hist run_id=rid-1 attempt=1 started 2026-12-04 10:00:00 ===\n"
                    "attempt 1 crashed during warm-up\n"
                    f"=== colab-run session=exp-hist run_id=rid-2 attempt=2 started 2026-12-04 11:00:00 ===\n"
                    "attempt 2 finished training\n"
                    f"WARNING: rclone push exited 1 token={fake_aiza}\n"
                    f"=== colab-run session=exp-hist run_id=rid-3 attempt=3 started 2026-12-04 12:00:00 ===\n"
                    f"key={fake_sk}\n"
                    '[COLAB-RUN-HB] {"stage":"train","sync_seq":4}\n'
                    "epoch 7 loss=0.184\n"
                )

            # runs_history.jsonl: rid-1 updated twice (upsert -> FAILED_AUTO_REAPED) + rid-2 SUCCEEDED
            hist_path = os.path.join(cr_dir, "runs_history.jsonl")
            hist_rows = [
                {
                    "session": "exp-hist",
                    "run_id": "rid-1",
                    "attempt": 1,
                    "phase": "FAILED_HELD_WARM",
                    "pid": 51001,
                    "allocated_gpu": "T4",
                    "session_line": "[exp-hist] ep-h1 | Hardware: T4 | Shape: Standard | Variant: GPU",
                    "vm_released": False,
                    "log_file": shared_log,
                    "started_utc": iso_at(now_ep - 7200),
                    "updated_utc": iso_at(now_ep - 6900),
                },
                {
                    "session": "exp-hist",
                    "run_id": "rid-1",
                    "attempt": 1,
                    "phase": "FAILED_AUTO_REAPED",
                    "pid": 51001,
                    "allocated_gpu": "T4",
                    "session_line": "[exp-hist] ep-h1 | Hardware: T4 | Shape: Standard | Variant: GPU",
                    "vm_released": True,
                    "log_file": shared_log,
                    "started_utc": iso_at(now_ep - 7200),
                    "updated_utc": iso_at(now_ep - 6300),
                    "finished_utc": iso_at(now_ep - 6300),
                },
                {
                    "session": "exp-hist",
                    "run_id": "rid-2",
                    "attempt": 2,
                    "reused_from_run_id": "rid-1",
                    "phase": "SUCCEEDED",
                    "pid": 51002,
                    "allocated_gpu": "T4",
                    "session_line": "[exp-hist] ep-h1 | Hardware: T4 | Shape: Standard | Variant: GPU",
                    "sync_mode": "host_rclone_bridge",
                    "host_pulled_seq": 2,
                    "gdrive_synced_seq": 2,
                    "gdrive_synced": True,
                    "rclone_push_error": f"copy failBearer {fake_aiza}",
                    "vm_released": True,
                    "exit_code": 0,
                    "log_file": shared_log,
                    "started_utc": iso_at(now_ep - 5000),
                    "updated_utc": iso_at(now_ep - 3800),
                    "finished_utc": iso_at(now_ep - 3800),
                },
            ]
            with open(hist_path, "w", encoding="utf-8") as f:
                for row in hist_rows:
                    f.write(json.dumps(row) + "\n")

            state_payloads = {
                "exp-hist": {
                    "session": "exp-hist",
                    "run_id": "rid-3",
                    "attempt": 3,
                    "project": "p2",
                    "phase": "RUNNING",
                    "pid": 51003,
                    "allocated_gpu": "A100-hm",
                    "session_line": "[exp-hist] ep-h3 | Hardware: A100 | Shape: High-RAM | Variant: GPU",
                    "sync_mode": "host_rclone_bridge",
                    "vm_sync_seq": 4,
                    "host_pulled_seq": 4,
                    "gdrive_synced_seq": 3,
                    "synced_files": 8,
                    "log_file": shared_log,
                    "stage_timestamps": {
                        "grabbing_gpu": now_ep - 300,
                        "allocated": now_ep - 280,
                        "running": now_ep - 240,
                    },
                    "started_utc": iso_at(now_ep - 300),
                    "updated_utc": iso_at(now_ep - 5),
                },
                "job-prestage": {
                    "session": "job-prestage",
                    "run_id": "rid-pre",
                    "phase": "INITIALIZING",
                    "substep": "pre_staging_gdrive_in",
                    "pid": 51004,
                    "gpu_ladder": ["L4", "T4"],
                    "gdrive_inputs_requested": ["gdrive:data/raw.tar.gz"],
                    "started_utc": iso_at(now_ep - 30),
                    "updated_utc": iso_at(now_ep - 2),
                },
                "job-up": {
                    "session": "job-up",
                    "run_id": "rid-up",
                    "phase": "BOOTSTRAPPING",
                    "substep": "uploading_bundles",
                    "bootstrap_upload_idx": 2,
                    "bootstrap_upload_total": 3,
                    "bootstrap_upload_file": "weights.tar.gz",
                    "upload_total_bytes": 12582912,
                    "pid": 51005,
                    "allocated_gpu": "T4",
                    "started_utc": iso_at(now_ep - 60),
                    "updated_utc": iso_at(now_ep - 2),
                },
                "job-rel": {
                    "session": "job-rel",
                    "run_id": "rid-rel",
                    "phase": "RUNNING",
                    "substep": "releasing_vm",
                    "exit_code": 0,
                    "pid": 51006,
                    "allocated_gpu": "L4",
                    "gdrive_synced": True,
                    "host_pulled_seq": 2,
                    "gdrive_synced_seq": 2,
                    "stage_timestamps": {
                        "grabbing_gpu": now_ep - 200,
                        "allocated": now_ep - 180,
                        "running": now_ep - 140,
                        "vm_done": now_ep - 40,
                        "final_syncing": now_ep - 35,
                        "releasing": now_ep - 10,
                    },
                    "started_utc": iso_at(now_ep - 200),
                    "updated_utc": iso_at(now_ep - 2),
                },
                "stale-hold": {
                    "session": "stale-hold",
                    "run_id": "rid-stale",
                    "phase": "FAILED_HELD_WARM",
                    "pid": 99991,
                    "allocated_gpu": "T4",
                    "vm_released": False,
                    "started_utc": iso_at(now_ep - 500),
                    "updated_utc": iso_at(now_ep - 60),
                },
            }
            for sname, payload in state_payloads.items():
                with open(os.path.join(cr_dir, f"{sname}.json"), "w", encoding="utf-8") as f:
                    json.dump(payload, f)

            # sessions.json offline cross-check: contains exp-hist + raw-cli, NOT stale-hold
            with open(os.path.join(colab_dir, "sessions.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "exp-hist": {"name": "exp-hist", "endpoint": "ep-h3", "accelerator": "A100", "variant": "GPU", "machine_shape": "HIGH_RAM"},
                        "raw-cli": {"name": "raw-cli", "endpoint": "ep-cli", "accelerator": "L4", "variant": "GPU", "machine_shape": "STANDARD"},
                    },
                    f,
                )

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                colab_dir=colab_dir,
                colab_cache_path=os.path.join(tmpdir, "colab_cache.json"),
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=False,
                colab_run_state_dir=cr_dir,
            )
            collector.quota_fetcher._fetching = True
            collector.colab_monitor._ps_cache_at = 9999999999.0
            collector.colab_monitor._ps_cached = collector.colab_monitor._scan_host_processes(
                ps_override=(
                    "  PID  PPID ELAPSED COMMAND\n"
                    "51003     1   05:00 python /Users/u/.local/bin/colab-run run -s exp-hist\n"
                    "51004     1   00:30 python /Users/u/.local/bin/colab-run run -s job-prestage\n"
                    "51005     1   01:00 python /Users/u/.local/bin/colab-run run -s job-up\n"
                    "51006     1   03:20 python /Users/u/.local/bin/colab-run run -s job-rel\n"
                )
            )

            res = collector.collect(window="5h", now_epoch=now_ep)
            col = res["colab"]
            jobs_all = col["agent_jobs_all"]
            by_jid = {j["job_id"]: j for j in jobs_all}

            # 3 attempts of exp-hist + prestage + up + rel + stale-hold + raw-cli = 8 distinct jobs
            self.assertEqual(len(jobs_all), 8)
            self.assertEqual(len(by_jid), 8)

            j1 = by_jid["colab-run:exp-hist:rid-1"]
            self.assertTrue(j1["is_archived_attempt"])
            self.assertFalse(j1["is_live"])
            self.assertEqual(j1["effective_phase"], "FAILED_AUTO_REAPED")
            self.assertIn("attempt 1 crashed during warm-up", j1["log_tail"])
            self.assertFalse(any("attempt 2" in ln or "epoch 7" in ln for ln in j1["log_tail"]))

            j2 = by_jid["colab-run:exp-hist:rid-2"]
            self.assertTrue(j2["is_archived_attempt"])
            self.assertTrue(j2["sync_issue"])
            self.assertEqual(j2["reused_from_run_id"], "rid-1")
            self.assertEqual(j2["stages"][4]["status"], "warn")
            self.assertIn("attempt 2 finished training", j2["log_tail"])
            self.assertFalse(any("attempt 1" in ln or "epoch 7" in ln for ln in j2["log_tail"]))
            self.assertNotIn(fake_aiza, json.dumps(res))

            j3 = by_jid["colab-run:exp-hist:rid-3"]
            self.assertFalse(j3["is_archived_attempt"])
            self.assertTrue(j3["is_live"])
            self.assertEqual(j3["endpoint"], "ep-h3")
            self.assertEqual(j3["stage_text"], "epoch 7 loss=0.184")
            self.assertIn("epoch 7 loss=0.184", j3["log_tail"])
            self.assertFalse(any("[COLAB-RUN-HB]" in ln or "attempt 1" in ln or "attempt 2" in ln for ln in j3["log_tail"]))
            self.assertNotIn(fake_sk, json.dumps(res))
            self.assertEqual(j3["stages"][0]["duration_sec"], 20)
            self.assertEqual(j3["stages"][1]["duration_sec"], 40)
            self.assertEqual(j3["stages"][0]["started_epoch"], now_ep - 300)
            self.assertEqual(j3["stages"][0]["ended_epoch"], now_ep - 280)
            self.assertEqual(j3["stages"][1]["started_epoch"], now_ep - 280)
            self.assertEqual(j3["stages"][1]["ended_epoch"], now_ep - 240)
            self.assertEqual(j3["stages"][2]["started_epoch"], now_ep - 240)
            self.assertIsNone(j3["stages"][2]["ended_epoch"])
            self.assertEqual(j3["stages"][3]["started_epoch"], now_ep - 240)
            self.assertIsNone(j3["stages"][3]["ended_epoch"])
            self.assertIsNone(j3["stages"][4]["started_epoch"])
            self.assertIsNone(j3["stages"][4]["ended_epoch"])

            self.assertIn("Rclone 预拉取", by_jid["colab-run:job-prestage:rid-pre"]["stages"][0]["summary"])
            self.assertIn("(2/3) weights.tar.gz", by_jid["colab-run:job-up:rid-up"]["stages"][1]["summary"])

            jrel = by_jid["colab-run:job-rel:rid-rel"]
            self.assertEqual(jrel["effective_phase"], "RELEASING_GPU")
            self.assertEqual(jrel["stages"][0]["duration_sec"], 20)
            self.assertEqual(jrel["stages"][1]["duration_sec"], 40)
            self.assertEqual(jrel["stages"][3]["duration_sec"], 100)
            self.assertEqual(jrel["stages"][4]["duration_sec"], 25)
            self.assertEqual(jrel["stages"][0]["started_epoch"], now_ep - 200)
            self.assertEqual(jrel["stages"][0]["ended_epoch"], now_ep - 180)
            self.assertEqual(jrel["stages"][1]["started_epoch"], now_ep - 180)
            self.assertEqual(jrel["stages"][1]["ended_epoch"], now_ep - 140)
            self.assertEqual(jrel["stages"][2]["started_epoch"], now_ep - 140)
            self.assertEqual(jrel["stages"][2]["ended_epoch"], now_ep - 40)
            self.assertEqual(jrel["stages"][3]["started_epoch"], now_ep - 140)
            self.assertEqual(jrel["stages"][3]["ended_epoch"], now_ep - 40)
            self.assertEqual(jrel["stages"][4]["started_epoch"], now_ep - 35)
            self.assertEqual(jrel["stages"][4]["ended_epoch"], now_ep - 10)
            self.assertEqual(jrel["stages"][5]["started_epoch"], now_ep - 10)
            self.assertIsNone(jrel["stages"][5]["ended_epoch"])

            # stale-hold cleared by sessions.json offline cross-check
            jstale = by_jid["colab-run:stale-hold:rid-stale"]
            self.assertFalse(jstale["is_live"])
            self.assertEqual(jstale["effective_phase"], "RELEASED")

            # Fleet slots + diagnostics + CLI
            self.assertEqual(col["fleet"]["slots_used"], 2)
            self.assertEqual(col["fleet"]["slots_limit"], 5)
            self.assertEqual(col["fleet"]["a100_hm_used"], 1)
            self.assertEqual(col["fleet"]["a100_hm_limit"], 2)
            diag_kinds = {d["kind"] for d in res["diagnostics"]}
            self.assertIn("colab_raw_cli", diag_kinds)

            cli_out = render_cli_report(res)
            self.assertIn("2/5", cli_out)
            self.assertNotIn(fake_sk, cli_out)
            self.assertNotIn(fake_aiza, cli_out)

    def test_pending_tool_confirmation_detection_alerts_and_resolution(self) -> None:
        now_ep = int(time.time())
        dt_now = datetime.fromtimestamp(now_ep)
        ts_file = dt_now.strftime("%Y%m%d_%H%M%S")
        ts_log = dt_now.strftime("%m%d %H:%M:%S")
        ts_iso = datetime.fromtimestamp(now_ep - 20, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with tempfile.TemporaryDirectory() as tmpdir:
            for d in ("annotations", "presence", "log"):
                os.makedirs(os.path.join(tmpdir, d), exist_ok=True)

            cid_pending = "aaaaaaaa-1111-2222-3333-444444444401"
            cid_root_sub = "aaaaaaaa-1111-2222-3333-444444444400"
            cid_sub = "aaaaaaaa-1111-2222-3333-444444444402"
            cid_resolved = "aaaaaaaa-1111-2222-3333-444444444403"
            cid_unlocked = "aaaaaaaa-1111-2222-3333-444444444404"
            cid_progressed = "aaaaaaaa-1111-2222-3333-444444444405"

            for cid in (cid_pending, cid_root_sub, cid_sub, cid_resolved, cid_unlocked, cid_progressed):
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"), exist_ok=True)

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            mod_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (cid_pending, "Pending CLI Task", "run tests", 8, mod_str, '["file:///work/proj-a"]', "CASCADE_RUN_STATUS_RUNNING", "", 0, "", "antigravity-cli", ""),
                    (cid_root_sub, "Parent Orchestrator", "spawn worker", 4, mod_str, '["file:///work/proj-b"]', "CASCADE_RUN_STATUS_RUNNING", "", 0, "", "antigravity-cli", ""),
                    (cid_sub, "Child Worker", "edit code", 4, mod_str, '["file:///work/proj-b"]', "CASCADE_RUN_STATUS_RUNNING", cid_root_sub, 1, "ResearchWorker", "antigravity-cli", ""),
                    (cid_resolved, "Resolved Task", "write file", 3, mod_str, '["file:///work/proj-c"]', "CASCADE_RUN_STATUS_RUNNING", "", 0, "", "antigravity-cli", ""),
                    (cid_unlocked, "Dead Terminal", "stale", 2, mod_str, '["file:///work/proj-d"]', "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    (cid_progressed, "Already Progressed", "progressed", 6, mod_str, '["file:///work/proj-e"]', "CASCADE_RUN_STATUS_RUNNING", "", 0, "", "antigravity-cli", ""),
                ],
            )
            conn.commit()
            conn.close()

            def write_tr(cid: str, max_step: int, prompt_txt: str) -> None:
                tp = os.path.join(tmpdir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
                rows = [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": ts_iso, "content": f"<USER_REQUEST>{prompt_txt}</USER_REQUEST>"},
                ]
                for sidx in range(1, max_step + 1):
                    rows.append(
                        {
                            "step_index": sidx,
                            "type": "PLANNER_RESPONSE",
                            "created_at": ts_iso,
                            "model": "claude-opus-4-6-thinking",
                            "status": "RUNNING" if sidx == max_step else "DONE",
                            "input_tokens": 200,
                            "cache_read_tokens": 500,
                            "output_tokens": 40,
                        }
                    )
                with open(tp, "w", encoding="utf-8") as f:
                    for r in rows:
                        f.write(json.dumps(r) + "\n")

            write_tr(cid_pending, 7, "Execute pytest suite")
            write_tr(cid_root_sub, 2, "Coordinate subagent edits")
            write_tr(cid_sub, 3, "Edit target file")
            write_tr(cid_resolved, 2, "Write config")
            write_tr(cid_unlocked, 1, "Dead session")
            # Transcript progressed to step 5 while log surfaced step 4 -> cleared
            write_tr(cid_progressed, 5, "Progressed session")

            # Acquire active flock on live locks; keep cid_unlocked unlocked on disk
            held_fhs: list = []
            try:
                for lock_cid in (cid_pending, cid_root_sub, cid_resolved, cid_progressed):
                    lp = os.path.join(tmpdir, "presence", f"{lock_cid}.lock")
                    fh = open(lp, "w", encoding="utf-8")
                    fh.write(lock_cid)
                    fh.flush()
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held_fhs.append(fh)
                with open(os.path.join(tmpdir, "presence", f"{cid_unlocked}.lock"), "w", encoding="utf-8") as f:
                    f.write(cid_unlocked)

                p_log_pending = os.path.join(tmpdir, "log", f"cli-{ts_file}-p1.log")
                with open(p_log_pending, "w", encoding="utf-8") as f:
                    f.write(f"I{ts_log}.100 server.go] Resuming conversation {cid_pending}\n")
                    f.write(f"I{ts_log}.110 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=consumer, quotaProject=\n")
                    f.write(f'I{ts_log}.200 client.go] Surfacing tool confirmation: "run_command" at step 7\n')

                p_log_sub = os.path.join(tmpdir, "log", f"cli-{ts_file}-p2.log")
                with open(p_log_sub, "w", encoding="utf-8") as f:
                    f.write(f"I{ts_log}.100 server.go] Loaded conversation {cid_sub}\n")
                    f.write(f"I{ts_log}.110 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=consumer, quotaProject=\n")
                    f.write(f'I{ts_log}.200 client.go] Surfacing tool confirmation: "edit_file" at step 3\n')

                p_log_res = os.path.join(tmpdir, "log", f"cli-{ts_file}-p3.log")
                with open(p_log_res, "w", encoding="utf-8") as f:
                    f.write(f"I{ts_log}.100 server.go] Loaded conversation {cid_resolved}\n")
                    f.write(f"I{ts_log}.110 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=consumer, quotaProject=\n")
                    f.write(f'I{ts_log}.200 client.go] Surfacing tool confirmation: "write_to_file" at step 2\n')
                    f.write(f"I{ts_log}.210 server.go] Responding to tool confirmation: convID={cid_resolved}, stepIdx=2\n")

                p_log_dead = os.path.join(tmpdir, "log", f"cli-{ts_file}-p4.log")
                with open(p_log_dead, "w", encoding="utf-8") as f:
                    f.write(f"I{ts_log}.100 server.go] Loaded conversation {cid_unlocked}\n")
                    f.write(f'I{ts_log}.200 client.go] Surfacing tool confirmation: "run_command" at step 1\n')

                p_log_prog = os.path.join(tmpdir, "log", f"cli-{ts_file}-p5.log")
                with open(p_log_prog, "w", encoding="utf-8") as f:
                    f.write(f"I{ts_log}.100 server.go] Loaded conversation {cid_progressed}\n")
                    f.write(f'I{ts_log}.200 client.go] Surfacing tool confirmation: "read_file" at step 4\n')

                collector = AgyTokenCollector(
                    cli_dir=tmpdir,
                    desktop_dir=os.path.join(tmpdir, "empty-desktop"),
                    include_desktop=False,
                    quota_cache_path=os.path.join(tmpdir, "q.json"),
                    colab_dir=os.path.join(tmpdir, "colab-none"),
                    colab_cache_path=os.path.join(tmpdir, "cc.json"),
                    colab_ledger_path=os.path.join(tmpdir, "cl.jsonl"),
                    enable_colab_cloud=False,
                    colab_run_state_dir=os.path.join(tmpdir, "cr-none"),
                    review_hooks_json_path=os.path.join(tmpdir, "hooks.json"),
                )
                collector.quota_fetcher._fetching = True

                # Direct collect() enrichment + thread/child propagation + diagnostics
                stats = collector.collect(window="5h", now_epoch=now_ep + 12)
                self.assertEqual(stats["summary"]["pending_approval_count"], 2)
                self.assertFalse(stats["summary"]["approval_os_notify"])
                pa_by_cid = {p["conv_id"]: p for p in stats["pending_approvals"]}
                self.assertEqual(set(pa_by_cid.keys()), {cid_pending, cid_sub})
                self.assertEqual(pa_by_cid[cid_pending]["tool_name"], "run_command")
                self.assertEqual(pa_by_cid[cid_pending]["step_idx"], 7)
                self.assertEqual(pa_by_cid[cid_sub]["tool_name"], "edit_file")
                self.assertEqual(pa_by_cid[cid_sub]["root_id"], cid_root_sub)

                t_by_id = {t["id"]: t for t in stats["threads"]}
                self.assertEqual(t_by_id[cid_pending]["pending_approval"]["tool_name"], "run_command")
                self.assertEqual(t_by_id[cid_root_sub]["pending_approval"]["tool_name"], "edit_file")
                self.assertEqual(t_by_id[cid_root_sub]["children"][0]["pending_approval"]["tool_name"], "edit_file")
                self.assertTrue(any(d["kind"] == "pending_tool_confirmation" and d["severity"] == "high" for d in stats["diagnostics"]))

                # Review & session detail pending overlay
                rev = collector.collect_reviews(range_key="all", force_sync=True, now_epoch=now_ep + 12)
                self.assertEqual(rev["summary"]["pending_approval_count"], 2)
                rev_by_id = {s["session_id"]: s for s in rev["sessions"]}
                self.assertEqual(rev_by_id[cid_pending]["pending_approval"]["tool_name"], "run_command")
                det = collector.get_review_session(cid_pending)
                assert det is not None
                self.assertEqual(det["pending_approval"]["tool_name"], "run_command")
                self.assertEqual(det["turns"][-1]["pending_approval"]["tool_name"], "run_command")

                # Resolving cid_pending in cli log clears its pending alert immediately
                with open(p_log_pending, "a", encoding="utf-8") as f:
                    f.write(f"I{ts_log}.250 server.go] Responding to tool confirmation: convID={cid_pending}, stepIdx=7\n")
                after_poll = collector.poll_pending_approvals(now_epoch=now_ep + 15)
                self.assertEqual([p["conv_id"] for p in after_poll], [cid_sub])

                # ApprovalNotifier watermark + opt-in toggle + dedup + AppleScript escaping
                self.assertEqual(_escape_applescript_str('a\\"b\nc'), 'a\\\\\\"b c')
                sent: list[tuple[str, str, str, str]] = []
                notifier = ApprovalNotifier(
                    allow_osascript=False,
                    notify_fn=lambda title, sub, body, item: sent.append((title, sub, body, item["key"])),
                    boot_epoch=now_ep + 100,
                )
                pre_boot = [{"key": "k-old", "conv_id": cid_sub, "short_id": cid_sub[:8], "tool_name": "edit_file", "step_idx": 3, "surfaced_at": now_ep}]
                self.assertEqual(notifier.process(pre_boot, enabled=True), [])
                self.assertEqual(len(sent), 0)

                live_item = [{"key": "k-live", "conv_id": cid_sub, "short_id": cid_sub[:8], "tool_name": "edit_file", "step_idx": 3, "surfaced_at": now_ep + 105, "title": "Child"}]
                # Disabled by default -> queued nowhere, not marked seen yet
                self.assertEqual(notifier.process(live_item, enabled=False), [])
                # Toggled ON -> fires once, then deduplicated
                self.assertEqual(notifier.process(live_item, enabled=True), ["k-live"])
                self.assertEqual(notifier.process(live_item, enabled=True), [])
                self.assertEqual(len(sent), 1)
            finally:
                for fh in held_fhs:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                    try:
                        fh.close()
                    except OSError:
                        pass

    def test_projects_rollup_five_channels_codex_and_deepseek(self) -> None:
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "annotations"))
            os.makedirs(os.path.join(tmpdir, "presence"))
            os.makedirs(os.path.join(tmpdir, "log"))

            ws_dir = "/Users/test/omni-proj"
            ws_json = json.dumps([f"file://{ws_dir}"])
            now_dt = datetime(2026, 12, 4, 15, 30, 0, tzinfo=timezone.utc)
            now_ep = int(now_dt.timestamp())
            step_iso = datetime.fromtimestamp(now_ep - 600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            cid_sub = "aaaaaaaa-0001-0001-0001-000000000001"
            cid_vtx = "bbbbbbbb-0002-0002-0002-000000000002"
            cid_ais = "cccccccc-0003-0003-0003-000000000003"
            for cid in (cid_sub, cid_vtx, cid_ais):
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"))

            db_path = os.path.join(tmpdir, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    title text NOT NULL DEFAULT "",
                    preview text NOT NULL DEFAULT "",
                    step_count integer NOT NULL DEFAULT 0,
                    last_modified_time datetime NOT NULL,
                    workspace_uris text NOT NULL,
                    status text NOT NULL DEFAULT "",
                    parent_conversation_id text NOT NULL DEFAULT "",
                    nesting_depth integer NOT NULL DEFAULT 0,
                    agent_name text NOT NULL DEFAULT "",
                    app_data_dir text NOT NULL DEFAULT "antigravity-cli",
                    group_id text NOT NULL DEFAULT ""
                )
                """
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (cid_sub, "omni-sub", "", 1, "2026-12-04 15:20:00+00:00", ws_json, "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    (cid_vtx, "omni-vtx", "", 1, "2026-12-04 15:20:00+00:00", ws_json, "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                    (cid_ais, "omni-ais", "", 1, "2026-12-04 15:20:00+00:00", ws_json, "CASCADE_RUN_STATUS_IDLE", "", 0, "", "antigravity-cli", ""),
                ],
            )
            conn.commit()
            conn.close()

            with open(os.path.join(tmpdir, "brain", cid_sub, ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": step_iso, "model": "gemini-4-carbon-high", "input_tokens": 5000, "cache_read_tokens": 10000, "output_tokens": 500}) + "\n")
            with open(os.path.join(tmpdir, "brain", cid_vtx, ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": step_iso, "model": "claude-opus-4-6", "input_tokens": 4000, "cache_read_tokens": 20000, "output_tokens": 800}) + "\n")
            with open(os.path.join(tmpdir, "brain", cid_ais, ".system_generated", "logs", "transcript.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": step_iso, "model": "gemini-api://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-pro-preview", "input_tokens": 6000, "cache_read_tokens": 15000, "output_tokens": 600}) + "\n")

            dt_vtx = datetime.fromtimestamp(now_ep - 700)
            dt_vtx_end = datetime.fromtimestamp(now_ep - 500)
            with open(os.path.join(tmpdir, "log", f"cli-{dt_vtx.strftime('%Y%m%d_%H%M%S')}_vtx.log"), "w", encoding="utf-8") as f:
                f.write(f"I{dt_vtx.strftime('%m%d %H:%M:%S')}.000 1 server.go] Resuming conversation {cid_vtx}\n")
                f.write(f"I{dt_vtx.strftime('%m%d %H:%M:%S')}.100 1 server_oauth.go] applyAuthResult: email=u@test.com, authMethod=adc, quotaProject=proj-vtx\n")
                f.write(f"I{dt_vtx_end.strftime('%m%d %H:%M:%S')}.000 1 conversation_manager.go] Stopping conversation stream\n")

            # Codex thread in same workspace
            codex_dir = os.path.join(tmpdir, "codex")
            cdx_sid = "dddddddd-0004-0004-0004-000000000004"
            cdx_path = os.path.join(codex_dir, "sessions", "2026", "12", "04", f"rollout-2026-12-04T15-20-00-{cdx_sid}.jsonl")
            os.makedirs(os.path.dirname(cdx_path), exist_ok=True)
            with open(cdx_path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": step_iso, "type": "session_meta", "payload": {"id": cdx_sid, "cwd": ws_dir, "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({"timestamp": step_iso, "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\n")
                f.write(json.dumps({"timestamp": step_iso, "type": "event_msg", "payload": {"type": "user_message", "message": "Implement feature"}}) + "\n")
                f.write(json.dumps({"timestamp": step_iso, "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 12000, "cached_input_tokens": 8000, "output_tokens": 900}, "last_token_usage": {"input_tokens": 12000, "cached_input_tokens": 8000, "output_tokens": 900}}}}) + "\n")

            # DeepSeek thread in same workspace (with secret in title to ensure redaction)
            dsh_dir = os.path.join(tmpdir, "dsh")
            dsh_path = os.path.join(dsh_dir, "sessions", "omni", "session-ds99", "session.v4.jsonl")
            os.makedirs(os.path.dirname(dsh_path), exist_ok=True)
            step_ms = (now_ep - 600) * 1000
            with open(dsh_path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "session", "id": "session-ds99", "cwd": ws_dir, "createdAt": step_ms - 5000}) + "\n")
                f.write(json.dumps({"type": "session/title", "data": {"title": "Optimize sk-dshleak998877665544"}}) + "\n")
                f.write(json.dumps({"type": "request/context", "data": {"model": "deepseek-pro", "provider": "deepseek-account"}}) + "\n")
                f.write(json.dumps({"type": "assistant/message", "time": step_ms, "data": {"model": "deepseek-pro", "usage": {"inputTokens": 4000, "cacheReadTokens": 12000, "cacheWriteTokens": 500, "outputTokens": 700}}}) + "\n")

            child_id = "eeeeeeee-0005-0005-0005-000000000005"
            with open(cdx_path.replace(cdx_sid, child_id), "w", encoding="utf-8") as child:
                child.write(json.dumps({"type": "session_meta", "payload": {"id": child_id, "parent_thread_id": cdx_sid, "cwd": ws_dir}}) + "\n")
                for command in ("~/.local/bin/colab-run run -s active-gpu -- train", "colab-run run -s disputed", "colab-run status -s unknown"):
                    child.write(json.dumps({"type": "response_item", "timestamp": step_iso, "payload": {"type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": command})}}) + "\n")
            with open(dsh_path, "a", encoding="utf-8") as session_log:
                for name in ("finished-gpu", "disputed"):
                    session_log.write(json.dumps({"type": "tool/call", "time": step_ms, "data": {"name": "bash", "arguments": json.dumps({"command": f"colab-run run --session={name} -- train"})}}) + "\n")

            os.makedirs(os.path.join(tmpdir, "cr"))
            os.makedirs(os.path.join(tmpdir, "colab", "history"))
            with open(os.path.join(tmpdir, "colab", "sessions.json"), "w") as store:
                json.dump({"active-gpu": {"name": "active-gpu", "endpoint": "ep-live", "accelerator": "L4", "variant": "GPU"}}, store)
            with open(os.path.join(tmpdir, "colab", "history", "finished-gpu.jsonl"), "w") as history:
                history.write(json.dumps({"timestamp": step_iso, "event_type": "session_created", "endpoint": "ep-done", "accelerator": "L4", "variant": "GPU"}) + "\n")
                history.write(json.dumps({"timestamp": now_dt.isoformat(), "event_type": "session_terminated"}) + "\n")
            for name, endpoint in (("active-gpu", "ep-live"), ("finished-gpu", "ep-done"), ("unknown", ""), ("disputed", "")):
                record = {"run_id": name, "session": name, "repo_root": ws_dir, "started_utc": step_iso, "updated_utc": now_dt.isoformat(), "elapsed_sec": 600,
                          "phase": "RUNNING" if endpoint == "ep-live" else "SUCCEEDED", "session_line": f"[{name}] {endpoint} | Hardware: L4" if endpoint else ""}
                with open(os.path.join(tmpdir, "cr", name + ".json"), "w") as state_file:
                    json.dump(record, state_file)
            old_start = (now_dt - timedelta(hours=2)).isoformat()
            with open(os.path.join(tmpdir, "cr", "runs_history.jsonl"), "w") as archive:
                archive.write(json.dumps({"run_id": "old-finished", "session": "finished-gpu", "phase": "SUCCEEDED", "started_utc": old_start, "updated_utc": old_start}) + "\n")
                nearby_start = (now_dt - timedelta(seconds=530)).isoformat()
                archive.write(json.dumps({"run_id": "other-finished", "session": "finished-gpu", "phase": "SUCCEEDED", "started_utc": nearby_start, "updated_utc": nearby_start}) + "\n")

            collector = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                quota_cache_path=os.path.join(tmpdir, "qcache.json"),
                colab_dir=os.path.join(tmpdir, "colab"),
                colab_cache_path=os.path.join(tmpdir, "ccache.json"),
                colab_ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_colab_cloud=False,
                colab_run_state_dir=os.path.join(tmpdir, "cr"),
                codex_dir=codex_dir,
                dsh_dir=dsh_dir,
            )
            collector.quota_fetcher._fetching = True
            res = collector.collect(window="5h", now_epoch=now_ep)

            self.assertEqual(res["summary"]["project_count"], 1)
            self.assertEqual(res["summary"]["cross_channel_project_count"], 1)
            proj = res["projects"][0]
            self.assertEqual(proj["workspace_short"], "omni-proj")
            self.assertEqual(proj["providers"], ["aistudio", "codex", "deepseek", "subscription", "vertex"])
            self.assertEqual(proj["quota_projects"], ["proj-vtx"])
            self.assertEqual(proj["sub_threads"], 1)
            self.assertEqual(proj["vtx_threads"], 1)
            self.assertEqual(proj["ais_threads"], 1)
            self.assertEqual(proj["cdx_threads"], 1)
            self.assertEqual(proj["dsh_threads"], 1)
            self.assertGreater(proj["cdx_weighted"], 0.0)
            self.assertGreater(proj["cdx_cost_usd"], 0.0)
            self.assertGreater(proj["dsh_weighted"], 0.0)
            self.assertGreater(proj["dsh_cost_usd"], 0.0)
            self.assertGreater(proj["dsh_cost_cny"], 0.0)
            self.assertEqual(proj["combined_calls"], 5)
            self.assertAlmostEqual(proj["token_share"], 1.0, places=4)
            self.assertEqual(len(proj["members"]), 5)
            by_prov = {m["provider"]: m for m in proj["members"]}
            self.assertEqual(set(by_prov.keys()), {"subscription", "vertex", "aistudio", "codex", "deepseek"})
            self.assertGreater(by_prov["deepseek"]["est_cost_cny"], 0.0)
            self.assertNotIn("sk-dshleak998877665544", by_prov["deepseek"]["title"])
            colab = res["colab"]
            owners = {job["run_id"]: (job["thread_provider"], job["thread_id"]) for job in colab["agent_jobs_all"]}
            self.assertEqual(owners["old-finished"], ("", ""))
            self.assertEqual(owners["other-finished"], ("", ""))
            self.assertEqual(owners["active-gpu"], ("codex", cdx_sid))
            self.assertEqual(owners["finished-gpu"], ("deepseek", "ds99"))
            self.assertEqual(owners["unknown"], ("", ""))
            self.assertEqual(owners["disputed"], ("", ""))
            self.assertEqual(colab["active_vms"][0]["thread_provider"], "codex")
            self.assertEqual(colab["history_all"][0]["thread_provider"], "deepseek")
            self.assertEqual(res["codex"]["threads"][0]["active_gpu_count"], 1)
            self.assertEqual(res["deepseek"]["threads"][0]["provider"], "deepseek-account")
            for provider in ("codex", "deepseek"):
                usage = colab["ccu"]["by_provider"][provider]["win_ccu"]
                self.assertGreater(usage, 0)
                self.assertEqual(by_prov[provider]["win_ccu"], usage)
            self.assertEqual(proj["colab_win_ccu"], by_prov["codex"]["win_ccu"] + by_prov["deepseek"]["win_ccu"])

            with open(os.path.join(tmpdir, "cr", "runs_history.jsonl"), "a") as archive:
                archive.write(json.dumps({"run_id": "prior-warm", "session": "active-gpu", "phase": "SUCCEEDED", "started_utc": old_start,
                                          "updated_utc": old_start, "session_line": "[active-gpu] ep-live | Hardware: L4"}) + "\n")
            shared = collector.collect(window="5h", now_epoch=now_ep)["colab"]
            self.assertEqual(shared["active_vms"][0]["thread_id"], "")
            self.assertEqual(next(job for job in shared["agent_jobs_all"] if job["run_id"] == "active-gpu")["thread_id"], cdx_sid)
            self.assertEqual(shared["ccu"]["by_provider"]["unattributed"]["win_ccu"], by_prov["codex"]["win_ccu"])

    def test_auth_spans_persist_across_cli_log_rotation_and_acp_server_logs(self) -> None:
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            cid_cli = "aaaaaaaa-1111-2222-3333-444444444444"
            cid_acp = "bbbbbbbb-1111-2222-3333-444444444444"
            os.makedirs(os.path.join(tmpdir, "log"))
            for cid in (cid_cli, cid_acp):
                os.makedirs(os.path.join(tmpdir, "brain", cid, ".system_generated", "logs"))

            t_step_utc = datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc)
            t_step_ep = int(t_step_utc.timestamp())
            t_start_loc = datetime.fromtimestamp(t_step_ep - 60)
            t_end_loc = datetime.fromtimestamp(t_step_ep + 120)

            for cid in (cid_cli, cid_acp):
                tp = os.path.join(tmpdir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
                with open(tp, "w", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "step_index": 1,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2026-12-04T10:00:00Z",
                                "model": "gemini-4-argon-high",
                                "input_tokens": 10000,
                                "cache_read_tokens": 50000,
                                "output_tokens": 1200,
                            }
                        )
                        + "\n"
                    )

            cli_log_p = os.path.join(tmpdir, "log", f"cli-{t_start_loc.strftime('%Y%m%d_%H%M%S')}.log")
            with open(cli_log_p, "w", encoding="utf-8") as f:
                f.write(f"I{t_start_loc.strftime('%m%d %H:%M:%S')}.000 1 server.go] Resuming conversation {cid_cli}\n")
                f.write(
                    f"I{t_start_loc.strftime('%m%d %H:%M:%S')}.100 1 server_oauth.go] applyAuthResult: email=dev@example.com, authMethod=adc, quotaProject=gcp-demo-proj\n"
                )
                f.write(f"I{t_end_loc.strftime('%m%d %H:%M:%S')}.000 1 conversation_manager.go] Stopping conversation stream\n")

            acp_log_p = os.path.join(tmpdir, "log", f"acp-server-{t_start_loc.strftime('%Y%m%d_%H%M%S')}-12345.log")
            with open(acp_log_p, "w", encoding="utf-8") as f:
                f.write(
                    f"I{t_start_loc.strftime('%m%d %H:%M:%S')}.050 1 server_oauth.go] applyAuthResult: email=dev@example.com, authMethod=adc, quotaProject=gcp-demo-proj\n"
                )
                f.write(
                    f"I{t_start_loc.strftime('%m%d %H:%M:%S')}.200 1 session_handlers.go] Loading/Resuming session: {cid_acp}, cwd: /tmp/work\n"
                )
                f.write(
                    f"I{t_end_loc.strftime('%m%d %H:%M:%S')}.000 1 server.go] Starting conversation update stream for {cid_acp}\n"
                )

            spans_archive_p = os.path.join(tmpdir, "auth_spans.json")
            c1 = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                auth_spans_cache_path=spans_archive_p,
                enable_colab_cloud=False,
            )
            c1.quota_fetcher._fetching = True
            r1 = c1.collect(window="all", now_epoch=t_step_ep + 300)
            self.assertEqual(r1["vertex"]["summary"]["calls"], 2)
            self.assertEqual(r1["vertex"]["summary"]["quota_projects"], ["gcp-demo-proj"])
            self.assertTrue(os.path.isfile(spans_archive_p))
            with open(spans_archive_p, "r", encoding="utf-8") as af:
                self.assertNotIn("dev@example.com", af.read())

            # Simulate agy CLI auto-pruning old cli-*.log / acp-server-*.log files + server restart
            os.remove(cli_log_p)
            os.remove(acp_log_p)

            c2 = AgyTokenCollector(
                cli_dir=tmpdir,
                include_desktop=False,
                auth_spans_cache_path=spans_archive_p,
                enable_colab_cloud=False,
            )
            c2.quota_fetcher._fetching = True
            r2 = c2.collect(window="all", now_epoch=t_step_ep + 86400 * 20)
            self.assertEqual(r2["vertex"]["summary"]["calls"], 2)
            self.assertEqual(r2["vertex"]["summary"]["quota_projects"], ["gcp-demo-proj"])
            self.assertEqual(r2["summary"]["calls"], 0)

    def test_codex_quota_rate_limits_capacity_and_stale_reset(self) -> None:
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            codex_dir = os.path.join(tmpdir, "codex")
            sess_dir = os.path.join(codex_dir, "sessions", "2026", "12", "30")
            os.makedirs(sess_dir, exist_ok=True)
            cache_path = os.path.join(tmpdir, "codex_cache.json")

            with open(os.path.join(codex_dir, "config.toml"), "w", encoding="utf-8") as f:
                f.write('model_provider = "openai"\nmodel = "gpt-6.3-astra"\n')

            now_ep = int(datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp())
            reset_7d = now_ep + 5 * 86400  # 5 days left in 7-day cycle (started 2 days ago)

            def iso(ep: int) -> str:
                return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1. Official OpenAI Pro session (3 steps with gpt-6.3-astra + windowless "premium" + info:null refresh)
            oa_sid = "11111111-aaaa-4444-8888-000000000001"
            oa_rollout = os.path.join(sess_dir, f"rollout-2026-12-30T10-00-00-{oa_sid}.jsonl")
            with open(oa_rollout, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 3600),
                    "type": "session_meta",
                    "payload": {"id": oa_sid, "cwd": "/tmp/ws-pro", "model_provider": "openai"},
                }) + "\n")
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 3599),
                    "type": "turn_context",
                    "payload": {"model": "gpt-6.3-astra"},
                }) + "\n")
                for idx in range(1, 4):
                    f.write(json.dumps({
                        "timestamp": iso(now_ep - 3600 + idx * 300),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {
                                    "input_tokens": 50_000 * idx,
                                    "cached_input_tokens": 40_000 * idx,
                                    "output_tokens": 2_000 * idx,
                                    "reasoning_output_tokens": 500 * idx,
                                },
                                "last_token_usage": {
                                    "input_tokens": 50_000,
                                    "cached_input_tokens": 40_000,
                                    "output_tokens": 2_000,
                                    "reasoning_output_tokens": 500,
                                },
                            },
                            "rate_limits": {
                                "limit_id": "codex",
                                "primary": {"used_percent": 6.0 * idx, "window_minutes": 10080, "resets_at": reset_7d},
                                "secondary": None,
                                "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
                                "plan_type": "pro",
                            },
                        },
                    }) + "\n")
                # Windowless "premium" ping + info:null rate-limit update to 20.0% used (80.0% left)
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 300),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {"limit_id": "premium", "primary": None, "secondary": None, "plan_type": "pro"},
                    },
                }) + "\n")
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 120),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": reset_7d},
                            "secondary": None,
                            "credits": {"has_credits": False, "unlimited": False, "balance": "sk-SyntheticLeakIgnored"},
                            "plan_type": "pro",
                        },
                    },
                }) + "\n")

            # 2. Custom third-party relay session (example_relay) in same window — MUST be excluded from OpenAI pool capacity!
            relay_sid = "22222222-bbbb-4444-8888-000000000002"
            relay_rollout = os.path.join(sess_dir, f"rollout-2026-12-30T11-00-00-{relay_sid}.jsonl")
            with open(relay_rollout, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 1800),
                    "type": "session_meta",
                    "payload": {"id": relay_sid, "cwd": "/tmp/ws-relay", "model_provider": "example_relay"},
                }) + "\n")
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 1700),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 900_000, "cached_input_tokens": 100_000, "output_tokens": 50_000},
                            "last_token_usage": {"input_tokens": 900_000, "cached_input_tokens": 100_000, "output_tokens": 50_000},
                        },
                    },
                }) + "\n")

            c1 = CodexCollector(codex_dir=codex_dir, cache_path=cache_path)
            res1 = c1.collect(window="5h", now_epoch=now_ep)
            q1 = res1["quota"]
            self.assertTrue(q1["available"])
            self.assertTrue(q1["is_official_provider"])
            self.assertEqual(q1["plan_type"], "pro")
            self.assertEqual(q1["plan_label"], "ChatGPT Pro")
            # Non-numeric balance string must be sanitized to empty string
            self.assertEqual(q1["credits"]["balance"], "")
            self.assertEqual(len(q1["buckets"]), 1)
            b0 = q1["buckets"][0]
            self.assertEqual(b0["limit_id"], "codex")
            self.assertEqual(b0["window"], "weekly")
            self.assertAlmostEqual(b0["used_percent"], 20.0)
            self.assertAlmostEqual(b0["remaining_percent"], 80.0)
            self.assertFalse(b0["is_stale_reset"])

            # Verify 100% capacity back-calculation uses ONLY the 3 OpenAI steps (3 * 52,000 = 156,000 gross -> / 0.20 = 780,000)
            # gpt-6.3-astra per step: 10K uncached ($8/M=$0.08) + 40K cache ($0.4/M=$0.016) + 2K out ($40/M=$0.08) = $0.176 * 3 = $0.528 -> /0.20 = $2.64
            est = q1["primary_estimate"]
            assert est is not None
            self.assertEqual(est["used"]["calls"], 3)
            self.assertEqual(est["used"]["gross_tokens"], 156_000)
            self.assertAlmostEqual(est["used"]["est_cost_usd"], 0.528, places=4)
            self.assertEqual(est["total"]["gross_tokens"], 780_000)
            self.assertEqual(est["remaining"]["gross_tokens"], 624_000)
            self.assertAlmostEqual(est["total"]["est_cost_usd"], 2.64, places=2)

            # Verify disk cache reload preserves quota & CLI report renders Codex PRO Weekly
            c2 = CodexCollector(codex_dir=codex_dir, cache_path=cache_path)
            res2 = c2.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(res2["quota"]["buckets"][0]["remaining_percent"], 80.0)
            cli_txt = render_cli_report(
                {
                    "generated_at": now_ep,
                    "window": "5h",
                    "elapsed_ms": 2,
                    "summary": {
                        "active_terminal_count": 0,
                        "root_thread_count": 0,
                        "total_subagent_runs": 0,
                        "weighted_tokens": 0,
                        "in_tokens": 0,
                        "cache_tokens": 0,
                        "cache_hit_rate": 0.0,
                        "out_tokens": 0,
                        "calls": 0,
                        "est_cost_usd": 0.0,
                        "all_est_cost_usd": 0.0,
                    },
                    "quota": {"available": False, "groups": []},
                    "codex": res2,
                    "threads": [],
                    "models": [],
                }
            )
            self.assertIn("Codex PRO Weekly:", cli_txt)
            self.assertIn("PRO 80.0% left", cli_txt)

            # Advance clock past reset_7d -> stale reset marks remaining_percent=None & status="quota_stale"
            res_stale = c2.collect(window="5h", now_epoch=reset_7d + 60)
            b_stale = res_stale["quota"]["buckets"][0]
            self.assertTrue(b_stale["is_stale_reset"])
            self.assertIsNone(b_stale["remaining_percent"])
            self.assertIsNone(b_stale["used_percent"])
            self.assertEqual(b_stale["recorded_used_percent"], 20.0)
            self.assertEqual(b_stale["recorded_remaining_percent"], 80.0)
            self.assertEqual(b_stale["estimate"]["status"], "quota_stale")
            cli_stale = render_cli_report({"summary": {}, "codex": res_stale})
            self.assertIn("awaiting sync", cli_stale)
            self.assertNotIn("100% left", cli_stale)

            # Dual-window Plus (5h + 7d) with low remaining quota triggers diagnostic
            with open(oa_rollout, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 10),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 96.0, "window_minutes": 300, "resets_at": now_ep + 3600},
                            "secondary": {"used_percent": 45.0, "window_minutes": 10080, "resets_at": reset_7d},
                            "plan_type": "plus",
                        },
                    },
                }) + "\n")
            res_plus = c2.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(res_plus["quota"]["plan_label"], "ChatGPT Plus")
            self.assertEqual([b["window"] for b in res_plus["quota"]["buckets"]], ["5h", "weekly"])
            self.assertEqual(res_plus["quota"]["buckets"][0]["remaining_percent"], 4.0)
            self.assertEqual(res_plus["quota"]["buckets"][1]["remaining_percent"], 55.0)
            self.assertTrue(any(d["kind"] == "codex_quota_critical" for d in res_plus["diagnostics"]))

    def test_codex_quota_redteam_regression_matrix_and_live_http(self) -> None:
        import threading
        import urllib.request
        from datetime import datetime, timezone
        from unittest import mock
        from agy_dashboard.external_collectors import (
            _extract_codex_rpc_rate_limits,
            _normalize_codex_rate_window,
        )
        from agy_dashboard.server import ThreadingHTTPServer, create_handler

        now_ep = int(datetime(2026, 12, 31, 3, 0, 0, tzinfo=timezone.utc).timestamp())
        reset_ep = now_ep + 5 * 86400

        def iso(ep: int) -> str:
            return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 1. M-04 & B-02: Non-finite floats, negative window, negative pct, giant ints
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": "NaN", "window_minutes": 300}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": "inf", "window_minutes": 300}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": -4, "window_minutes": 300}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": 10, "window_minutes": -5}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": 10**400, "window_minutes": 300}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": 10, "window_minutes": 300, "resets_at": 10**30}))

        # M-01 Case 4: RPC rateLimitsByLimitId takes precedence over legacy summary rateLimits
        rpc_parsed = _extract_codex_rpc_rate_limits(
            {
                "rateLimitsByLimitId": {
                    "codex": {"primary": {"usedPercent": 20.0, "windowDurationMins": 10080, "resetsAt": reset_ep}},
                },
                "rateLimits": {
                    "limitId": "codex",
                    "primary": {"usedPercent": 6.0, "windowDurationMins": 10080, "resetsAt": reset_ep},
                },
            },
            now_ep,
        )
        self.assertAlmostEqual(rpc_parsed["codex"]["primary"]["used_percent"], 20.0)

        # 2. H-02, H-03, H-04, H-05, M-01, M-02, M-04 (0.96% idle), M-05 (sublimit isolation)
        with tempfile.TemporaryDirectory() as tmpdir:
            codex_dir = os.path.join(tmpdir, "codex")
            sess_dir = os.path.join(codex_dir, "sessions", "2026", "12", "31")
            arch_dir = os.path.join(codex_dir, "archived_sessions")
            os.makedirs(sess_dir, exist_ok=True)
            os.makedirs(arch_dir, exist_ok=True)
            cache_p = os.path.join(tmpdir, "codex_cache.json")

            # H-02: Session with missing model_provider must NOT flip to official when config.toml changes
            unk_sid = "aaaaaaaa-0000-4000-8000-000000000010"
            unk_p = os.path.join(sess_dir, f"rollout-2026-12-31T01-00-00-{unk_sid}.jsonl")
            with open(unk_p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso(now_ep - 3600), "type": "session_meta", "payload": {"id": unk_sid, "cwd": "/tmp/unk"}}) + "\n")
                for i in range(1, 4):
                    f.write(json.dumps({
                        "timestamp": iso(now_ep - 3600 + i * 60),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                        },
                    }) + "\n")

            # Official session with 4 steps (each 100 tokens = 400 tokens total) at 20% -> 100% = 2000
            oa_sid = "bbbbbbbb-0000-4000-8000-000000000020"
            oa_p = os.path.join(sess_dir, f"rollout-2026-12-31T01-30-00-{oa_sid}.jsonl")
            snap_ep = now_ep - 1800
            with open(oa_p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso(now_ep - 2400), "type": "session_meta", "payload": {"id": oa_sid, "cwd": "/tmp/oa", "model_provider": "openai"}}) + "\n")
                for i in range(1, 5):
                    f.write(json.dumps({
                        "timestamp": iso(now_ep - 2400 + i * 100),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                            "rate_limits": (
                                {
                                    "limit_id": "codex",
                                    "primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": reset_ep},
                                    "plan_type": "pro",
                                }
                                if i == 4
                                else None
                            ),
                        },
                    }) + "\n")

            # H-04: Forked session replaying 3 ancestor steps from oa_sid -> MUST NOT inflate capacity from 2000 to 3500!
            fk_sid = "cccccccc-0000-4000-8000-000000000030"
            fk_p = os.path.join(sess_dir, f"rollout-2026-12-31T01-40-00-{fk_sid}.jsonl")
            with open(fk_p, "w", encoding="utf-8") as f:
                # Replayed ancestor session_meta at line 1 without own session_meta yet
                f.write(json.dumps({"timestamp": iso(now_ep - 2400), "type": "session_meta", "payload": {"id": oa_sid, "cwd": "/tmp/oa", "model_provider": "openai"}}) + "\n")
                for i in range(1, 4):
                    f.write(json.dumps({
                        "timestamp": iso(now_ep - 2400 + i * 100),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                        },
                    }) + "\n")

            # H-03: Third-party session carrying newer "codex" rate_limits (90% used) -> MUST be ignored!
            tp_sid = "dddddddd-0000-4000-8000-000000000040"
            tp_p = os.path.join(sess_dir, f"rollout-2026-12-31T02-50-00-{tp_sid}.jsonl")
            with open(tp_p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso(now_ep - 60), "type": "session_meta", "payload": {"id": tp_sid, "cwd": "/tmp/tp", "model_provider": "example_relay"}}) + "\n")
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 30),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 90.0, "window_minutes": 10080, "resets_at": reset_ep},
                            "plan_type": "pro",
                        },
                    },
                }) + "\n")

            # M-01: Archived session at exact same timestamp as oa_sid step 4 (now_ep - 2000) with older 6% -> Active 20% MUST win!
            arch_sid = "eeeeeeee-0000-4000-8000-000000000050"
            arch_p = os.path.join(arch_dir, f"rollout-2026-12-31T01-35-00-{arch_sid}.jsonl")
            with open(arch_p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso(now_ep - 2400), "type": "session_meta", "payload": {"id": arch_sid, "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 2000),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 6.0, "window_minutes": 10080, "resets_at": reset_ep},
                            "plan_type": "pro",
                        },
                    },
                }) + "\n")

            with open(os.path.join(codex_dir, "config.toml"), "w", encoding="utf-8") as f:
                f.write('model_provider = "example_relay"\nmodel = "gpt-6.3-astra"\n')
            col_a = CodexCollector(codex_dir=codex_dir, cache_path=cache_p, enable_rpc_quota=False)
            out_relay_cfg = col_a.collect(window="5h", now_epoch=now_ep)

            with open(os.path.join(codex_dir, "config.toml"), "w", encoding="utf-8") as f:
                f.write('model_provider = "openai"\nmodel = "gpt-6.3-astra"\n')
            col_b = CodexCollector(codex_dir=codex_dir, cache_path=cache_p, enable_rpc_quota=False)
            out_oa_cfg = col_b.collect(window="5h", now_epoch=now_ep)

            # H-02: Official calibrated calls (4) and 100% gross capacity (2000) are identical regardless of config.toml!
            est_a = out_relay_cfg["quota"]["primary_estimate"]
            est_b = out_oa_cfg["quota"]["primary_estimate"]
            self.assertEqual(est_a["used"]["calls"], 4)
            self.assertEqual(est_b["used"]["calls"], 4)
            self.assertEqual(est_b["used"]["excluded_unknown_provider_calls"], 3)
            self.assertEqual(est_a["total"]["gross_tokens"], 2000)
            self.assertEqual(est_b["total"]["gross_tokens"], 2000)
            # H-03 & M-01: Active 20% beat archived 6% at same second, and third-party 90% was rejected
            self.assertEqual(out_oa_cfg["quota"]["buckets"][0]["used_percent"], 20.0)

            # H-05: Appending a newer step (+100 tokens) WITHOUT updating rate_limits must NOT drift 100% capacity from 2000 to 2500!
            with open(oa_p, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 100),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 500, "cached_input_tokens": 0, "output_tokens": 0},
                            "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                        },
                    },
                }) + "\n")
            out_h05 = col_b.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(out_h05["quota"]["primary_estimate"]["total"]["gross_tokens"], 2000)
            self.assertEqual(out_h05["quota"]["primary_estimate"]["used"]["post_snapshot_calls"], 1)
            self.assertEqual(out_h05["quota"]["primary_estimate"]["used"]["post_snapshot_gross_tokens"], 100)

            # M-04 (0.96% < 1% threshold must stay "idle") & M-05 (submodel 100% limit must not pollute main pool)
            with open(oa_p, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 50),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {
                            "limit_id": "submodel",
                            "primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": reset_ep},
                            "plan_type": "pro",
                        },
                    },
                }) + "\n")
            out_m05 = col_b.collect(window="5h", now_epoch=now_ep)
            self.assertFalse(out_m05["quota"]["rate_limit_reached"])
            sub_b = next(b for b in out_m05["quota"]["buckets"] if b["limit_id"] == "submodel")
            self.assertEqual(sub_b["estimate"]["status"], "sublimit_unattributed")
            self.assertIsNone(sub_b["estimate"]["total"])
            self.assertTrue(sub_b["bucket_limit_reached"])

            with open(oa_p, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 40),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 0.96, "window_minutes": 10080, "resets_at": reset_ep},
                            "plan_type": "pro",
                        },
                    },
                }) + "\n")
            out_096 = col_b.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(out_096["quota"]["primary_estimate"]["status"], "idle")
            self.assertIsNone(out_096["quota"]["primary_estimate"]["total"])

            # M-02 Repro 1 (partial split JSON write ending with inner '}') & Repro 2 (same-size file rewrite)
            split_line = json.dumps({
                "timestamp": iso(now_ep - 20),
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"input_tokens": 600, "cached_input_tokens": 0, "output_tokens": 0},
                        "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                    },
                    "rate_limits": {
                        "limit_id": "codex",
                        "primary": {"used_percent": 25.0, "window_minutes": 10080, "resets_at": reset_ep},
                        "plan_type": "pro",
                    },
                },
            })
            inner_brace_idx = split_line.index("}") + 1
            part_a = split_line[:inner_brace_idx]
            part_b = split_line[inner_brace_idx:] + "\n"
            with open(oa_p, "ab") as fb:
                fb.write(part_a.encode("utf-8"))
            out_part = col_b.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(out_part["quota"]["buckets"][0]["used_percent"], 1.0)
            with open(oa_p, "ab") as fb:
                fb.write(part_b.encode("utf-8"))
            out_joined = col_b.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(out_joined["quota"]["buckets"][0]["used_percent"], 25.0)

            # M-02 Repro 2: Same-size in-place rewrite ("25.0" -> "40.0")
            with open(oa_p, "rb") as rf_oa:
                raw_oa_bytes = rf_oa.read()
            rewritten_bytes = raw_oa_bytes.replace(b'"used_percent": 25.0', b'"used_percent": 40.0')
            self.assertEqual(len(raw_oa_bytes), len(rewritten_bytes))
            with open(oa_p, "wb") as fb:
                fb.write(rewritten_bytes)
            st_now = os.stat(oa_p)
            os.utime(oa_p, ns=(st_now.st_atime_ns, st_now.st_mtime_ns + 1_000_000))
            out_rewritten = col_b.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(out_rewritten["quota"]["buckets"][0]["used_percent"], 40.0)

        # 3. M-03: 4098 rollouts exceeding 4096 LRU must NOT evict newest rate_limits from file #0000
        with tempfile.TemporaryDirectory() as tmp_lru:
            cdx_lru = os.path.join(tmp_lru, "codex")
            s_lru = os.path.join(cdx_lru, "sessions")
            os.makedirs(s_lru, exist_ok=True)
            for idx in range(4098):
                uid = f"00000000-0000-4000-8000-{idx:012d}"
                fp_i = os.path.join(s_lru, f"r-{idx:04d}-{uid}.jsonl")
                ts_i = iso(now_ep - 10) if idx == 0 else iso(now_ep - 3600)
                pct_i = 60.0 if idx == 0 else 10.0
                with open(fp_i, "w", encoding="utf-8") as f:
                    f.write(
                        json.dumps({"timestamp": ts_i, "type": "session_meta", "payload": {"id": uid, "model_provider": "openai"}})
                        + "\n"
                        + json.dumps({
                            "timestamp": ts_i,
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": None,
                                "rate_limits": {
                                    "limit_id": "codex",
                                    "primary": {"used_percent": pct_i, "window_minutes": 10080, "resets_at": reset_ep},
                                    "plan_type": "pro",
                                },
                            },
                        })
                        + "\n"
                    )
            col_lru = CodexCollector(codex_dir=cdx_lru, enable_rpc_quota=False)
            out_lru = col_lru.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(out_lru["quota"]["buckets"][0]["used_percent"], 60.0)

        # 4. B-01 (Credits-only), B-02 (10**30 / 10**400), H-01 (email & Feishu ID PII), M-01 (window -> null Unlimited Credits) over LIVE HTTP /api/stats & /api/mobile/overview!
        with tempfile.TemporaryDirectory() as tmp_http:
            cli_dir = os.path.join(tmp_http, "cli")
            cdx_http = os.path.join(tmp_http, "codex")
            s_http = os.path.join(cdx_http, "sessions")
            os.makedirs(cli_dir, exist_ok=True)
            os.makedirs(s_http, exist_ok=True)
            cdx_cache_http = os.path.join(tmp_http, "codex_cache.json")

            sid_h = "ffffffff-0000-4000-8000-000000000099"
            p_h = os.path.join(s_http, f"rollout-2026-12-31T02-00-00-{sid_h}.jsonl")
            fake_email = "sample@example.invalid"
            fake_feishu = "ou_" + ("a1b2" * 5) + "test"  # synthetic marker 'test' for CI scanner, matches Feishu ID shape
            with open(p_h, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso(now_ep - 500), "type": "session_meta", "payload": {"id": sid_h, "model_provider": "openai"}}) + "\n")
                # Corrupt huge numbers (B-02)
                f.write(
                    '{"timestamp":"'
                    + iso(now_ep - 400)
                    + '","type":"event_msg","payload":{"type":"token_count","info":null,"rate_limits":{"limit_id":"codex","primary":{"used_percent":1e400,"window_minutes":10080,"resets_at":1000000000000000000000000000000}}}}\n'
                )
                # Initial active window with PII in metadata (H-01)
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 300),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {
                            "limit_id": "codex",
                            "limit_name": f"User {fake_email} {fake_feishu}",
                            "primary": {"used_percent": 30.0, "window_minutes": 10080, "resets_at": reset_ep},
                            "plan_type": fake_email,
                            "rate_limit_reached_type": fake_feishu,
                        },
                    },
                }) + "\n")
                # M-01 & B-01: Newer transition on same pool 'codex' clearing window (primary=None) & enabling Unlimited Credits!
                f.write(json.dumps({
                    "timestamp": iso(now_ep - 100),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {
                            "limit_id": "codex",
                            "limit_name": f"{fake_email}",
                            "primary": None,
                            "secondary": None,
                            "credits": {"has_credits": True, "unlimited": True, "balance": "0"},
                            "plan_type": fake_feishu,
                            "rate_limit_reached_type": fake_email,
                        },
                    },
                }) + "\n")

            agg = AgyTokenCollector(
                cli_dir=cli_dir,
                include_desktop=False,
                enable_colab_cloud=False,
                enable_quota_probe=False,
                codex_dir=cdx_http,
                codex_cache_path=cdx_cache_http,
            )
            agg.quota_fetcher._fetching = True
            handler = create_handler(agg)
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = httpd.server_address[1]
            t_srv = threading.Thread(target=httpd.serve_forever, daemon=True)
            t_srv.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats?window=5h", timeout=5) as r_st:
                    self.assertEqual(r_st.status, 200)
                    raw_stats = r_st.read().decode("utf-8")
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/mobile/overview?window=5h", timeout=5) as r_ov:
                    self.assertEqual(r_ov.status, 200)
                    raw_ov = r_ov.read().decode("utf-8")

                st_obj = json.loads(raw_stats)
                ov_obj = json.loads(raw_ov)
                cq_http = st_obj["codex"]["quota"]
                self.assertTrue(cq_http["available"])
                self.assertEqual(cq_http["buckets"], [])
                self.assertTrue(cq_http["credits"]["unlimited"])
                self.assertIsNone(cq_http["primary_estimate"])
                self.assertTrue(ov_obj["channels"]["codex"]["quota"]["credits"]["unlimited"])

                # H-01: Zero email or Feishu ID leaked into codex_cache.json, /api/stats, or /api/mobile/overview!
                with open(cdx_cache_http, "r", encoding="utf-8") as cf_disk:
                    raw_disk = cf_disk.read()
                for blob in (raw_disk, raw_stats, raw_ov):
                    self.assertNotIn(fake_email, blob)
                    self.assertNotIn(fake_feishu, blob)
            finally:
                httpd.shutdown()
                httpd.server_close()

        # 5. L-01: 40-column narrow terminal wrapping (no truncation of 6+ buckets + Codex) & summary={} safety
        many_groups = [
            {
                "name": "Gemini",
                "buckets": [{"window": "5h", "remaining_fraction": 0.9} for _ in range(3)],
            },
            {
                "name": "Claude",
                "buckets": [{"window": "weekly", "remaining_fraction": 0.8} for _ in range(3)],
            },
        ]
        with mock.patch("agy_dashboard.cli.shutil.get_terminal_size", return_value=os.terminal_size((40, 24))):
            narrow_out = render_cli_report(
                {
                    "summary": {},
                    "quota": {"available": True, "groups": many_groups},
                    "codex": {
                        "available": True,
                        "quota": {
                            "available": True,
                            "is_official_provider": True,
                            "plan_type": "pro",
                            "buckets": [{"is_main_pool": True, "window": "weekly", "remaining_fraction": 0.78, "remaining_percent": 78.0}],
                        },
                    },
                }
            )
        self.assertIn("Codex PRO Weekly:", narrow_out)

    def test_codex_quota_round2_audit_edge_cases(self) -> None:
        import threading
        import urllib.request
        from datetime import datetime, timezone
        from unittest import mock
        from agy_dashboard.cli import _vis_len
        from agy_dashboard.external_collectors import _extract_codex_rpc_rate_limits
        from agy_dashboard.server import ThreadingHTTPServer, create_handler

        now_ep = int(datetime(2026, 12, 31, 4, 0, 0, tzinfo=timezone.utc).timestamp())
        reset_ep = now_ep + 5 * 86400

        def iso_ms(ep_sec: int, ms: int = 0) -> str:
            base = datetime.fromtimestamp(ep_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            return f"{base}.{ms:03d}Z"

        # 1. H-01 & L-01: RPC rateLimitsByLimitId fallback secret key + invalid fallback + string "false" booleans
        fake_rpc_key = "sk-SyntheticFallbackSecretKey123456"
        rpc_out = _extract_codex_rpc_rate_limits(
            {
                "rateLimitsByLimitId": {
                    fake_rpc_key: {
                        "primary": {"usedPercent": 15.0, "windowDurationMins": 300, "resetsAt": reset_ep},
                        "credits": {"hasCredits": "false", "unlimited": "false", "balance": "0"},
                        "spendControlReached": "false",
                    },
                    "invalid fallback!": {
                        "primary": {"usedPercent": 25.0, "windowDurationMins": 300, "resetsAt": reset_ep},
                    },
                }
            },
            now_ep,
        )
        self.assertNotIn(fake_rpc_key, json.dumps(rpc_out))
        self.assertNotIn("codex", rpc_out)
        self.assertIn("sublimit", rpc_out)
        self.assertFalse(rpc_out["sublimit"]["credits"]["unlimited"])
        self.assertFalse(rpc_out["sublimit"]["credits"]["has_credits"])
        self.assertFalse(rpc_out["sublimit"]["spend_control_reached"])

        # Live HTTP check confirming /api/stats never leaks RPC fallback secret key
        with tempfile.TemporaryDirectory() as tmp_rpc:
            cli_d = os.path.join(tmp_rpc, "cli")
            cdx_d = os.path.join(tmp_rpc, "codex")
            os.makedirs(cli_d, exist_ok=True)
            os.makedirs(os.path.join(cdx_d, "app-server-control"), exist_ok=True)
            sock_stub = os.path.join(cdx_d, "app-server-control", "app-server-control.sock")
            open(sock_stub, "w").close()
            agg = AgyTokenCollector(
                cli_dir=cli_d,
                include_desktop=False,
                enable_colab_cloud=False,
                codex_dir=cdx_d,
            )
            agg.quota_fetcher._fetching = True
            with mock.patch(
                "agy_dashboard.external_collectors.read_codex_rate_limits_rpc",
                return_value={
                    "rateLimitsByLimitId": {
                        fake_rpc_key: {
                            "primary": {"usedPercent": 15.0, "windowDurationMins": 300, "resetsAt": reset_ep},
                            "spendControlReached": "false",
                        }
                    }
                },
            ):
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(agg))
                port = httpd.server_address[1]
                threading.Thread(target=httpd.serve_forever, daemon=True).start()
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats?window=5h&refresh=1", timeout=5) as resp:
                        body = resp.read().decode("utf-8")
                    self.assertNotIn(fake_rpc_key, body)
                    parsed_st = json.loads(body)
                    self.assertFalse(parsed_st["codex"]["quota"]["rate_limit_reached"])
                    self.assertEqual(parsed_st["codex"]["quota"]["buckets"][0]["limit_id"], "sublimit")
                finally:
                    httpd.shutdown()
                    httpd.server_close()

        # 2. H-02 (sub-second T+100ms snapshot vs T+900ms step) + disk cache v5 reload
        with tempfile.TemporaryDirectory() as tmp_ms:
            cdx_ms = os.path.join(tmp_ms, "codex")
            s_ms = os.path.join(cdx_ms, "sessions")
            os.makedirs(s_ms, exist_ok=True)
            cache_ms = os.path.join(tmp_ms, "cache_v5.json")
            sid_ms = "11111111-1111-4111-8111-111111111111"
            p_ms = os.path.join(s_ms, f"rollout-2026-12-31T03-50-00-{sid_ms}.jsonl")
            t_same = now_ep - 100
            with open(p_ms, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_ms(t_same - 10, 0), "type": "session_meta", "payload": {"id": sid_ms, "model_provider": "openai"}}) + "\n")
                for i in range(1, 3):
                    f.write(json.dumps({
                        "timestamp": iso_ms(t_same - 10 + i, 0),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                        },
                    }) + "\n")
                # T + 100ms: 3rd step (total 300 tokens) + 10% quota snapshot -> 100% = 3000
                f.write(json.dumps({
                    "timestamp": iso_ms(t_same, 100),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 300, "cached_input_tokens": 0, "output_tokens": 0},
                            "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                        },
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": reset_ep},
                            "plan_type": "pro",
                        },
                    },
                }) + "\n")
                # T + 900ms (same integer second!): 4th step (+100 tokens) with NO new rate_limits
                f.write(json.dumps({
                    "timestamp": iso_ms(t_same, 900),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 400, "cached_input_tokens": 0, "output_tokens": 0},
                            "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                        },
                    },
                }) + "\n")

            c_ms1 = CodexCollector(codex_dir=cdx_ms, cache_path=cache_ms, enable_rpc_quota=False)
            r_ms1 = c_ms1.collect(window="5h", now_epoch=now_ep)
            est_ms1 = r_ms1["quota"]["primary_estimate"]
            self.assertEqual(est_ms1["used"]["calls"], 3)
            self.assertEqual(est_ms1["used"]["gross_tokens"], 300)
            self.assertEqual(est_ms1["used"]["post_snapshot_calls"], 1)
            self.assertEqual(est_ms1["total"]["gross_tokens"], 3000)

            # Reload from v5 disk cache -> must still be 3000 (not 4000!)
            c_ms2 = CodexCollector(codex_dir=cdx_ms, cache_path=cache_ms, enable_rpc_quota=False)
            r_ms2 = c_ms2.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(r_ms2["quota"]["primary_estimate"]["total"]["gross_tokens"], 3000)
            self.assertEqual(r_ms2["quota"]["primary_estimate"]["used"]["post_snapshot_calls"], 1)

        # 3. H-03: SQLite WAL un-checkpointed provider update ("openai" -> "example_relay")
        with tempfile.TemporaryDirectory() as tmp_wal:
            cdx_wal = os.path.join(tmp_wal, "codex")
            s_wal = os.path.join(cdx_wal, "sessions")
            os.makedirs(s_wal, exist_ok=True)
            db_wal_p = os.path.join(cdx_wal, "state_5.sqlite")
            sid_wal = "22222222-2222-4222-8222-222222222222"

            conn_w = sqlite3.connect(db_wal_p)
            conn_w.execute("PRAGMA journal_mode=WAL")
            conn_w.execute(
                "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, updated_at INTEGER, "
                "source TEXT, model_provider TEXT, cwd TEXT, title TEXT, tokens_used INTEGER, archived INTEGER, "
                "model TEXT, first_user_message TEXT, agent_nickname TEXT, agent_path TEXT)"
            )
            conn_w.execute(
                "INSERT INTO threads VALUES (?, '', ?, ?, 'cli', 'openai', '/tmp/w', 'WAL Sess', 300, 0, 'gpt-6.3-astra', '', '', '')",
                (sid_wal, now_ep - 600, now_ep - 100),
            )
            conn_w.commit()
            conn_w.execute("PRAGMA wal_checkpoint(FULL)")

            # Rollout omits model_provider -> relies on state_5.sqlite
            p_wal = os.path.join(s_wal, f"rollout-2026-12-31T03-40-00-{sid_wal}.jsonl")
            with open(p_wal, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 500), "type": "session_meta", "payload": {"id": sid_wal}}) + "\n")
                for i in range(1, 4):
                    f.write(json.dumps({
                        "timestamp": iso_ms(now_ep - 500 + i * 10),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                            "rate_limits": (
                                {"limit_id": "codex", "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": reset_ep}, "plan_type": "pro"}
                                if i == 3
                                else None
                            ),
                        },
                    }) + "\n")

            c_wal = CodexCollector(codex_dir=cdx_wal, enable_rpc_quota=False)
            self.assertEqual(c_wal.collect(window="5h", now_epoch=now_ep)["quota"]["primary_estimate"]["total"]["gross_tokens"], 3000)

            # Hold reader open so WAL update CANNOT auto-checkpoint into main DB file
            conn_hold = sqlite3.connect(db_wal_p)
            conn_hold.execute("SELECT count(*) FROM threads").fetchall()
            try:
                conn_w.execute("UPDATE threads SET model_provider = 'example_relay' WHERE id = ?", (sid_wal,))
                conn_w.commit()
                # Main DB unchanged, change lives ONLY in state_5.sqlite-wal!
                after_wal = c_wal.collect(window="5h", now_epoch=now_ep)
                self.assertFalse(after_wal["quota"]["available"])
            finally:
                conn_hold.close()
                conn_w.close()

        # 4. M-01 (>80KB middle in-place rewrite), M-02 (fork same-second independent model step), M-04 (plus -> pro window clear), M-05 (diverged active & archived same session_id)
        with tempfile.TemporaryDirectory() as tmp_m:
            cdx_m = os.path.join(tmp_m, "codex")
            s_m = os.path.join(cdx_m, "sessions")
            a_m = os.path.join(cdx_m, "archived_sessions")
            os.makedirs(s_m, exist_ok=True)
            os.makedirs(a_m, exist_ok=True)

            # M-01: >80KB file with quota in middle (>70KB head + >6KB tail), then same-size rewrite 10.0 -> 40.0
            sid_big = "33333333-3333-4333-8333-333333333333"
            p_big = os.path.join(s_m, f"rollout-2026-12-31T03-10-00-{sid_big}.jsonl")
            pad_line = json.dumps({"type": "response_item", "payload": {"type": "note", "text": "x" * 8000}}) + "\n"
            with open(p_big, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 800), "type": "session_meta", "payload": {"id": sid_big, "model_provider": "openai"}}) + "\n")
                for _ in range(9):
                    f.write(pad_line)  # ~72KB
                for i in range(1, 4):
                    f.write(json.dumps({
                        "timestamp": iso_ms(now_ep - 700 + i * 10),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                            "rate_limits": (
                                {"limit_id": "codex", "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": reset_ep}, "plan_type": "plus"}
                                if i == 3
                                else None
                            ),
                        },
                    }) + "\n")
                f.write(pad_line)  # >8KB tail

            cm = CodexCollector(codex_dir=cdx_m, enable_rpc_quota=False)
            self.assertEqual(cm.collect(window="5h", now_epoch=now_ep)["quota"]["buckets"][0]["used_percent"], 10.0)
            with open(p_big, "rb") as rf:
                big_bytes = rf.read()
            rewritten_big = big_bytes.replace(b'"used_percent": 10.0', b'"used_percent": 40.0')
            self.assertEqual(len(big_bytes), len(rewritten_big))
            with open(p_big, "wb") as wf:
                wf.write(rewritten_big)
            st_b = os.stat(p_big)
            os.utime(p_big, ns=(st_b.st_atime_ns, st_b.st_mtime_ns + 1_000_000))
            self.assertEqual(cm.collect(window="5h", now_epoch=now_ep)["quota"]["buckets"][0]["used_percent"], 40.0)

            # M-02: Fork session with independent same-second same-token step on a different model MUST NOT be deleted
            fk2_sid = "44444444-4444-4444-8444-444444444444"
            p_fk2 = os.path.join(s_m, f"rollout-2026-12-31T03-12-00-{fk2_sid}.jsonl")
            with open(p_fk2, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 680), "type": "session_meta", "payload": {"id": fk2_sid, "forked_from_id": sid_big, "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 680), "type": "turn_context", "payload": {"model": "gpt-6.3-sol"}}) + "\n")
                # Same integer second (now_ep - 670) and same 100 tokens as sid_big step 3, but 500ms & gpt-6.3-sol!
                f.write(json.dumps({
                    "timestamp": iso_ms(now_ep - 670, 500),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                        },
                    },
                }) + "\n")
            self.assertEqual(cm.collect(window="5h", now_epoch=now_ep)["summary"]["calls"], 4)

            # M-05: Diverged active (4 steps) & archived (5 steps) sharing first 3 steps -> 6 distinct steps total!
            os.unlink(p_big)
            os.unlink(p_fk2)
            sid_div = "55555555-5555-4555-8555-555555555555"
            p_act = os.path.join(s_m, f"rollout-2026-12-31T03-20-00-{sid_div}.jsonl")
            p_arc = os.path.join(a_m, f"rollout-2026-12-31T03-20-00-{sid_div}.jsonl")
            shared_lines = [
                json.dumps({"timestamp": iso_ms(now_ep - 600), "type": "session_meta", "payload": {"id": sid_div, "model_provider": "openai"}})
            ] + [
                json.dumps({
                    "timestamp": iso_ms(now_ep - 600 + i * 10),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                            "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                        },
                    },
                })
                for i in range(1, 4)
            ]
            with open(p_arc, "w", encoding="utf-8") as f:
                for ln in shared_lines:
                    f.write(ln + "\n")
                for j in (4, 5):
                    f.write(json.dumps({
                        "timestamp": iso_ms(now_ep - 600 + j * 10, 200),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 100 * j, "cached_input_tokens": 0, "output_tokens": 0},
                                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                        },
                    }) + "\n")
            with open(p_act, "w", encoding="utf-8") as f:
                for ln in shared_lines:
                    f.write(ln + "\n")
                f.write(json.dumps({
                    "timestamp": iso_ms(now_ep - 500, 800),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"input_tokens": 400, "cached_input_tokens": 0, "output_tokens": 0},
                            "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                        },
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": reset_ep},
                            "plan_type": "plus",
                        },
                    },
                }) + "\n")
            out_div = cm.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(out_div["summary"]["calls"], 6)
            self.assertEqual(out_div["quota"]["primary_estimate"]["total"]["gross_tokens"], 3000)

            # M-04: Newer record on same limit_id ("codex") changes plan plus -> pro with primary: null, secondary: null
            with open(p_act, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "timestamp": iso_ms(now_ep - 50, 0),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": None,
                        "rate_limits": {
                            "limit_id": "codex",
                            "plan_type": "pro",
                            "primary": None,
                            "secondary": None,
                        },
                    },
                }) + "\n")
            out_m04 = cm.collect(window="5h", now_epoch=now_ep)
            self.assertFalse(out_m04["quota"]["available"])
            self.assertEqual(out_m04["quota"]["buckets"], [])
            self.assertEqual(out_m04["quota"]["plan_type"], "pro")
            self.assertEqual(out_m04["quota"]["plan_label"], "ChatGPT Pro")

        # 5. M-03: Async RPC request A (old 5%) must NOT overwrite newer force_refresh request B (30%)
        with tempfile.TemporaryDirectory() as tmp_race:
            cdx_r = os.path.join(tmp_race, "codex")
            os.makedirs(os.path.join(cdx_r, "app-server-control"), exist_ok=True)
            open(os.path.join(cdx_r, "app-server-control", "app-server-control.sock"), "w").close()
            cr = CodexCollector(codex_dir=cdx_r, enable_rpc_quota=True)
            ev_bg_started = threading.Event()
            ev_release_bg = threading.Event()
            call_idx = 0
            call_lock = threading.Lock()

            def _staged_rpc(home_arg: str, timeout: float = 0.35) -> dict:
                nonlocal call_idx
                with call_lock:
                    call_idx += 1
                    my_idx = call_idx
                if my_idx == 1:
                    ev_bg_started.set()
                    ev_release_bg.wait(timeout=3.0)
                    return {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 5.0, "windowDurationMins": 10080, "resetsAt": reset_ep}}}
                return {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 30.0, "windowDurationMins": 10080, "resetsAt": reset_ep}}}

            with mock.patch("agy_dashboard.external_collectors.read_codex_rate_limits_rpc", side_effect=_staged_rpc):
                # Trigger background request A (gen 1)
                cr._get_rpc_rate_limits(force_refresh=False, is_official_provider=True, now_sec=now_ep)
                self.assertTrue(ev_bg_started.wait(timeout=2.0))
                # Trigger foreground force_refresh B (gen 2 -> 30%)
                fg_res = cr._get_rpc_rate_limits(force_refresh=True, is_official_provider=True, now_sec=now_ep + 1)
                self.assertEqual(fg_res["codex"]["primary"]["used_percent"], 30.0)
                # Release slow background request A (5%) and verify cache retains 30%!
                ev_release_bg.set()
                time.sleep(0.08)
                after_res = cr._get_rpc_rate_limits(force_refresh=False, is_official_provider=True, now_sec=now_ep + 2)
                self.assertEqual(after_res["codex"]["primary"]["used_percent"], 30.0)

        # 6. L-02: COLUMNS=40 CLI quota AND 100% capacity detail lines all fit within <= 40 display columns
        with mock.patch("agy_dashboard.cli.shutil.get_terminal_size", return_value=os.terminal_size((40, 24))):
            cli_40 = render_cli_report(
                {
                    "summary": {},
                    "codex": {
                        "available": True,
                        "quota": {
                            "available": True,
                            "is_official_provider": True,
                            "plan_type": "pro",
                            "buckets": [{"is_main_pool": True, "window": "weekly", "remaining_fraction": 0.76, "remaining_percent": 76.0}],
                            "primary_estimate": {
                                "window": "weekly",
                                "total": {"weighted": 911_400_000, "gross_tokens": 3_838_000_000, "billable_tokens": 43_800_000, "est_cost_usd": 2128},
                                "remaining": {"gross_tokens": 2_917_000_000},
                            },
                        },
                    },
                }
            )
        # Extract the quota section (between the first two horizontal rules)
        cli_lines = cli_40.splitlines()
        hr_indices = [idx for idx, ln in enumerate(cli_lines) if ln.startswith("─" * 20)]
        self.assertGreaterEqual(len(hr_indices), 2)
        quota_block_lines = cli_lines[hr_indices[0] + 1 : hr_indices[1]]
        self.assertGreaterEqual(len(quota_block_lines), 2)
        for q_ln in quota_block_lines:
            self.assertLessEqual(_vis_len(q_ln), 40, f"Line exceeded 40 cols ({_vis_len(q_ln)}): {q_ln!r}")

    def test_codex_quota_round3_cross_provider_and_window_states(self) -> None:
        import threading
        import urllib.request
        from datetime import datetime, timezone
        from agy_dashboard.server import ThreadingHTTPServer, create_handler

        now_ep = int(datetime(2026, 12, 31, 6, 0, 0, tzinfo=timezone.utc).timestamp())
        reset_ep = now_ep + 5 * 86400

        def iso_ms(ep_sec: int, ms: int = 0) -> str:
            base = datetime.fromtimestamp(ep_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            return f"{base}.{ms:03d}Z"

        # 1. H-01: Same session_id mixed across official ("openai") and third-party ("example_relay") files
        # Official capacity MUST stay 3000 (3 steps * 100 tok / 0.10) across cold, hot, disk reload, /api/stats & /api/mobile/overview!
        with tempfile.TemporaryDirectory() as tmp_h1:
            cli_d = os.path.join(tmp_h1, "cli")
            cdx_d = os.path.join(tmp_h1, "codex")
            s_dir = os.path.join(cdx_d, "sessions")
            a_dir = os.path.join(cdx_d, "archived_sessions")
            os.makedirs(cli_d, exist_ok=True)
            os.makedirs(s_dir, exist_ok=True)
            os.makedirs(a_dir, exist_ok=True)
            cache_p = os.path.join(tmp_h1, "codex_v6.json")

            shared_sid = "66666666-6666-4666-8666-666666666666"
            p_oa = os.path.join(s_dir, f"rollout-2026-12-31T05-00-00-{shared_sid}.jsonl")
            p_tp = os.path.join(a_dir, f"rollout-2026-12-31T04-00-00-{shared_sid}.jsonl")

            with open(p_oa, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 600), "type": "session_meta", "payload": {"id": shared_sid, "model_provider": "openai"}}) + "\n")
                for i in range(1, 4):
                    f.write(json.dumps({
                        "timestamp": iso_ms(now_ep - 600 + i * 10, 100),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                            "rate_limits": (
                                {"limit_id": "codex", "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": reset_ep}, "plan_type": "pro"}
                                if i == 3
                                else None
                            ),
                        },
                    }) + "\n")

            with open(p_tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 900), "type": "session_meta", "payload": {"id": shared_sid, "model_provider": "example_relay"}}) + "\n")
                for j in range(1, 4):
                    f.write(json.dumps({
                        "timestamp": iso_ms(now_ep - 900 + j * 10, 200),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 100 * j, "cached_input_tokens": 0, "output_tokens": 0},
                                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                            "rate_limits": {
                                "limit_id": "codex",
                                "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": reset_ep},
                                "plan_type": "pro",
                            },
                        },
                    }) + "\n")

            c_cold = CodexCollector(codex_dir=cdx_d, cache_path=cache_p, enable_rpc_quota=False)
            r_cold = c_cold.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(r_cold["summary"]["calls"], 6)
            self.assertEqual(r_cold["quota"]["primary_estimate"]["used"]["calls"], 3)
            self.assertEqual(r_cold["quota"]["primary_estimate"]["total"]["gross_tokens"], 3000)

            # Hot in-memory cache + fresh disk cache reload
            r_hot = c_cold.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(r_hot["quota"]["primary_estimate"]["total"]["gross_tokens"], 3000)
            c_reload = CodexCollector(codex_dir=cdx_d, cache_path=cache_p, enable_rpc_quota=False)
            r_reload = c_reload.collect(window="5h", now_epoch=now_ep)
            self.assertEqual(r_reload["quota"]["primary_estimate"]["used"]["calls"], 3)
            self.assertEqual(r_reload["quota"]["primary_estimate"]["total"]["gross_tokens"], 3000)

            # M-02: Appending corrupt/invalid windows ("NaN", "inf", negative window, overflow epoch) MUST preserve valid 10% & 3000 capacity!
            for bad_idx, bad_win in enumerate(
                [
                    {"used_percent": "NaN", "window_minutes": 300},
                    {"used_percent": "inf", "window_minutes": 300},
                    {"used_percent": 15.0, "window_minutes": -5},
                    {"used_percent": 15.0, "window_minutes": 300, "resets_at": 10**30},
                ],
                1,
            ):
                with open(p_oa, "a", encoding="utf-8") as f:
                    f.write(
                        json.dumps({
                            "timestamp": iso_ms(now_ep - 100 + bad_idx),
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": None,
                                "rate_limits": {"limit_id": "codex", "plan_type": "plus", "primary": bad_win},
                            },
                        })
                        + "\n"
                    )

            agg = AgyTokenCollector(
                cli_dir=cli_d,
                include_desktop=False,
                enable_colab_cloud=False,
                enable_quota_probe=False,
                codex_dir=cdx_d,
                codex_cache_path=cache_p,
            )
            agg.quota_fetcher._fetching = True
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(agg))
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats?window=5h&refresh=1", timeout=5) as r1:
                    st1 = json.loads(r1.read().decode("utf-8"))
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/mobile/overview?window=5h&refresh=1", timeout=5) as r2:
                    ov1 = json.loads(r2.read().decode("utf-8"))
                for q_obj in (st1["codex"]["quota"], ov1["channels"]["codex"]["quota"]):
                    self.assertTrue(q_obj["available"])
                    self.assertEqual(q_obj["plan_type"], "pro")
                    self.assertEqual(q_obj["buckets"][0]["used_percent"], 10.0)
                    self.assertEqual(q_obj["primary_estimate"]["used"]["calls"], 3)
                    self.assertEqual(q_obj["primary_estimate"]["total"]["gross_tokens"], 3000)

                # 2. M-01: Newest explicit null clear MUST beat older 60% archived window regardless of file scan order!
                sid_old_arc = "77777777-7777-4777-8777-777777777777"
                p_old_arc = os.path.join(a_dir, f"rollout-2026-12-31T05-55-00-{sid_old_arc}.jsonl")
                with open(p_old_arc, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"timestamp": iso_ms(now_ep - 200), "type": "session_meta", "payload": {"id": sid_old_arc, "model_provider": "openai"}}) + "\n")
                    f.write(json.dumps({
                        "timestamp": iso_ms(now_ep - 180),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": None,
                            "rate_limits": {
                                "limit_id": "codex",
                                "plan_type": "plus",
                                "primary": {"used_percent": 60.0, "window_minutes": 10080, "resets_at": reset_ep},
                            },
                        },
                    }) + "\n")
                # Active file clears window at T - 10 (newer than archived T - 180, scanned BEFORE archived_sessions!)
                with open(p_oa, "a", encoding="utf-8") as f:
                    f.write(json.dumps({
                        "timestamp": iso_ms(now_ep - 10),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": None,
                            "rate_limits": {
                                "limit_id": "codex",
                                "plan_type": "pro",
                                "primary": None,
                                "secondary": None,
                            },
                        },
                    }) + "\n")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats?window=5h&refresh=1", timeout=5) as r3:
                    st2 = json.loads(r3.read().decode("utf-8"))
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/mobile/overview?window=5h&refresh=1", timeout=5) as r4:
                    ov2 = json.loads(r4.read().decode("utf-8"))
                for q_cleared in (st2["codex"]["quota"], ov2["channels"]["codex"]["quota"]):
                    self.assertFalse(q_cleared["available"])
                    self.assertEqual(q_cleared["buckets"], [])
                    self.assertEqual(q_cleared["plan_type"], "pro")
            finally:
                httpd.shutdown()
                httpd.server_close()

        # Also verify reverse scan order (archived file has newer explicit clear, active file has older 60% window)
        with tempfile.TemporaryDirectory() as tmp_rev:
            cdx_rev = os.path.join(tmp_rev, "codex")
            s_rev = os.path.join(cdx_rev, "sessions")
            a_rev = os.path.join(cdx_rev, "archived_sessions")
            os.makedirs(s_rev, exist_ok=True)
            os.makedirs(a_rev, exist_ok=True)
            sid_a = "88888888-8888-4888-8888-888888888881"
            sid_b = "88888888-8888-4888-8888-888888888882"
            with open(os.path.join(s_rev, f"rollout-{sid_a}.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 200), "type": "session_meta", "payload": {"id": sid_a, "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 180), "type": "event_msg", "payload": {"type": "token_count", "info": None, "rate_limits": {"limit_id": "codex", "plan_type": "plus", "primary": {"used_percent": 60.0, "window_minutes": 10080, "resets_at": reset_ep}}}}) + "\n")
            with open(os.path.join(a_rev, f"rollout-{sid_b}.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 20), "type": "session_meta", "payload": {"id": sid_b, "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({"timestamp": iso_ms(now_ep - 10), "type": "event_msg", "payload": {"type": "token_count", "info": None, "rate_limits": {"limit_id": "codex", "plan_type": "pro", "primary": None, "secondary": None}}}) + "\n")
            q_rev = CodexCollector(codex_dir=cdx_rev, enable_rpc_quota=False).collect(window="5h", now_epoch=now_ep)["quota"]
            self.assertFalse(q_rev["available"])
            self.assertEqual(q_rev["buckets"], [])
            self.assertEqual(q_rev["plan_type"], "pro")

    def test_codex_quota_round4_replayed_transitions_rpc_and_subms_ordering(self) -> None:
        from unittest import mock
        from agy_dashboard.cli import render_cli_report
        from agy_dashboard.external_collectors import CodexCollector, _normalize_codex_rate_window

        now_ep = 1_798_700_000
        reset_ep = now_ep + 300_000

        def iso_us(ep: int, us: int = 0) -> str:
            base = datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            return f"{base}.{us:06d}Z"

        # MEDIUM-01: Out-of-range percentages (>100), fractional/zero window_minutes, and boolean resets_at rejected
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": 101.0, "window_minutes": 300}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": 10.0, "window_minutes": -0.5}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": 10.0, "window_minutes": 0}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": 10.0, "window_minutes": 300.5}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": 10.0, "window_minutes": 300, "resets_at": False}))
        self.assertIsNone(_normalize_codex_rate_window({"used_percent": 10.0, "window_minutes": 300, "resets_at": True}))

        # HIGH-01 Case A: Duplicate-session rollout with replayed relay metadata + 95% snapshot followed by own OpenAI metadata
        with tempfile.TemporaryDirectory() as tmp_a:
            cdx_a = os.path.join(tmp_a, "codex")
            sess_a = os.path.join(cdx_a, "sessions", "2026", "12", "31")
            os.makedirs(sess_a, exist_ok=True)
            cache_a = os.path.join(tmp_a, "cache_v7_a.json")
            sid_dup = "99999999-9999-4999-8999-999999999991"
            anc_relay = "99999999-9999-4999-8999-999999999990"

            p1 = os.path.join(sess_a, f"rollout-2026-12-31T10-00-00-{sid_dup}.jsonl")
            with open(p1, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_us(now_ep - 300), "type": "session_meta", "payload": {"id": sid_dup, "model_provider": "openai"}}) + "\n")
                for i in (1, 2, 3):
                    f.write(
                        json.dumps(
                            {
                                "timestamp": iso_us(now_ep - 250 + i * 10),
                                "type": "event_msg",
                                "payload": {
                                    "type": "token_count",
                                    "info": {
                                        "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                        "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                                    },
                                    "rate_limits": (
                                        {"limit_id": "codex", "plan_type": "pro", "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": reset_ep}}
                                        if i == 3
                                        else None
                                    ),
                                },
                            }
                        )
                        + "\n"
                    )

            p2 = os.path.join(sess_a, f"rollout-2026-12-31T10-05-00-{sid_dup}.jsonl")
            with open(p2, "w", encoding="utf-8") as f:
                # Replayed relay ancestor metadata + newer 95% relay snapshot, then child's own openai metadata
                f.write(json.dumps({"timestamp": iso_us(now_ep - 150), "type": "session_meta", "payload": {"id": anc_relay, "model_provider": "relay_hub"}}) + "\n")
                f.write(
                    json.dumps(
                        {
                            "timestamp": iso_us(now_ep - 120),
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": None,
                                "rate_limits": {
                                    "limit_id": "codex",
                                    "plan_type": "pro",
                                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": reset_ep},
                                },
                            },
                        }
                    )
                    + "\n"
                )
                f.write(json.dumps({"timestamp": iso_us(now_ep - 100), "type": "session_meta", "payload": {"id": sid_dup, "model_provider": "openai"}}) + "\n")
                # Also append MEDIUM-01 malformed windows onto official rollout to verify 10% preservation
                for bad_idx, bad_win in enumerate(
                    [
                        {"used_percent": 101.0, "window_minutes": 10080, "resets_at": reset_ep},
                        {"used_percent": 50.0, "window_minutes": -0.5, "resets_at": reset_ep},
                        {"used_percent": 50.0, "window_minutes": 10080, "resets_at": False},
                    ],
                    1,
                ):
                    f.write(
                        json.dumps(
                            {
                                "timestamp": iso_us(now_ep - 50 + bad_idx),
                                "type": "event_msg",
                                "payload": {"type": "token_count", "info": None, "rate_limits": {"limit_id": "codex", "primary": bad_win}},
                            }
                        )
                        + "\n"
                    )

            col_a = CodexCollector(codex_dir=cdx_a, cache_path=cache_a, enable_rpc_quota=False)
            cold_a = col_a.collect(window="5h", now_epoch=now_ep)["quota"]
            hot_a = col_a.collect(window="5h", now_epoch=now_ep)["quota"]
            reload_a = CodexCollector(codex_dir=cdx_a, cache_path=cache_a, enable_rpc_quota=False).collect(window="5h", now_epoch=now_ep)["quota"]
            for q_snap in (cold_a, hot_a, reload_a):
                self.assertEqual(q_snap["buckets"][0]["used_percent"], 10.0)
                self.assertEqual(q_snap["primary_estimate"]["total"]["gross_tokens"], 3000)

        # HIGH-01 Case B: Provider transition (openai -> relay) within a single rollout file
        with tempfile.TemporaryDirectory() as tmp_b:
            cdx_b = os.path.join(tmp_b, "codex")
            sess_b = os.path.join(cdx_b, "sessions", "2026", "12", "31")
            os.makedirs(sess_b, exist_ok=True)
            cache_b = os.path.join(tmp_b, "cache_v7_b.json")
            sid_tr = "99999999-9999-4999-8999-999999999992"
            p_tr = os.path.join(sess_b, f"rollout-2026-12-31T11-00-00-{sid_tr}.jsonl")
            with open(p_tr, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_us(now_ep - 300), "type": "session_meta", "payload": {"id": sid_tr, "model_provider": "openai"}}) + "\n")
                for i in (1, 2, 3):
                    f.write(
                        json.dumps(
                            {
                                "timestamp": iso_us(now_ep - 250 + i * 10),
                                "type": "event_msg",
                                "payload": {
                                    "type": "token_count",
                                    "info": {
                                        "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                        "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                                    },
                                    "rate_limits": (
                                        {"limit_id": "codex", "plan_type": "pro", "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": reset_ep}}
                                        if i == 3
                                        else None
                                    ),
                                },
                            }
                        )
                        + "\n"
                    )
                # Mid-rollout resume on third-party relay with extra tokens and 95% relay snapshot
                f.write(json.dumps({"timestamp": iso_us(now_ep - 100), "type": "session_meta", "payload": {"id": sid_tr, "model_provider": "relay_hub"}}) + "\n")
                f.write(
                    json.dumps(
                        {
                            "timestamp": iso_us(now_ep - 80),
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": {
                                    "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 0},
                                    "last_token_usage": {"input_tokens": 700, "cached_input_tokens": 0, "output_tokens": 0},
                                },
                                "rate_limits": {
                                    "limit_id": "codex",
                                    "plan_type": "pro",
                                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": reset_ep},
                                },
                            },
                        }
                    )
                    + "\n"
                )

            col_b = CodexCollector(codex_dir=cdx_b, cache_path=cache_b, enable_rpc_quota=False)
            cold_b = col_b.collect(window="5h", now_epoch=now_ep)["quota"]
            hot_b = col_b.collect(window="5h", now_epoch=now_ep)["quota"]
            reload_b = CodexCollector(codex_dir=cdx_b, cache_path=cache_b, enable_rpc_quota=False).collect(window="5h", now_epoch=now_ep)["quota"]
            for q_snap in (cold_b, hot_b, reload_b):
                self.assertEqual(q_snap["buckets"][0]["used_percent"], 10.0)
                self.assertEqual(q_snap["primary_estimate"]["used"]["calls"], 3)
                self.assertEqual(q_snap["primary_estimate"]["total"]["gross_tokens"], 3000)

        # MEDIUM-02: Invalid RPC response must preserve previously cached valid RPC quota
        with tempfile.TemporaryDirectory() as tmp_rpc:
            cdx_rpc = os.path.join(tmp_rpc, "codex")
            sock_dir = os.path.join(cdx_rpc, "app-server-control")
            os.makedirs(sock_dir, exist_ok=True)
            with open(os.path.join(sock_dir, "app-server-control.sock"), "w", encoding="utf-8") as f:
                f.write("")
            col_rpc = CodexCollector(codex_dir=cdx_rpc, enable_rpc_quota=True)
            rpc_seq = [
                {"rateLimits": {"limitId": "codex", "planType": "pro", "primary": {"usedPercent": 10.0, "windowDurationMins": 10080, "resetsAt": reset_ep}}},
                {"rateLimits": {"limitId": "codex", "planType": "pro", "primary": {"usedPercent": "NaN", "windowDurationMins": 10080, "resetsAt": reset_ep}}},
                {"rateLimitsByLimitId": {"codex": {"primary": {"usedPercent": 105.0, "windowDurationMins": 10080, "resetsAt": reset_ep}}}},
            ]
            with mock.patch("agy_dashboard.external_collectors.read_codex_rate_limits_rpc", side_effect=rpc_seq):
                q_r1 = col_rpc.collect(window="5h", now_epoch=now_ep, refresh_quota=True)["quota"]
                q_r2 = col_rpc.collect(window="5h", now_epoch=now_ep + 10, refresh_quota=True)["quota"]
                q_r3 = col_rpc.collect(window="5h", now_epoch=now_ep + 20, refresh_quota=True)["quota"]
            for qr in (q_r1, q_r2, q_r3):
                self.assertTrue(qr["available"])
                self.assertEqual(qr["source"], "app_server_rpc")
                self.assertEqual(qr["buckets"][0]["used_percent"], 10.0)

        # LOW-01: Sub-millisecond (.000100Z vs .000200Z) explicit null clear & equal-key scan-order determinism
        with tempfile.TemporaryDirectory() as tmp_subms:
            cdx_sm = os.path.join(tmp_subms, "codex")
            s_sm = os.path.join(cdx_sm, "sessions")
            a_sm = os.path.join(cdx_sm, "archived_sessions")
            os.makedirs(s_sm, exist_ok=True)
            os.makedirs(a_sm, exist_ok=True)
            with open(os.path.join(s_sm, "rollout-99999999-9999-4999-8999-999999999993.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_us(now_ep - 50, 50), "type": "session_meta", "payload": {"id": "99999999-9999-4999-8999-999999999993", "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({"timestamp": iso_us(now_ep - 10, 100), "type": "event_msg", "payload": {"type": "token_count", "info": None, "rate_limits": {"limit_id": "codex", "plan_type": "plus", "primary": {"used_percent": 60.0, "window_minutes": 10080, "resets_at": reset_ep}}}}) + "\n")
            with open(os.path.join(a_sm, "rollout-99999999-9999-4999-8999-999999999994.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_us(now_ep - 50, 50), "type": "session_meta", "payload": {"id": "99999999-9999-4999-8999-999999999994", "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({"timestamp": iso_us(now_ep - 10, 200), "type": "event_msg", "payload": {"type": "token_count", "info": None, "rate_limits": {"limit_id": "codex", "plan_type": "pro", "primary": None, "secondary": None}}}) + "\n")
            q_sm = CodexCollector(codex_dir=cdx_sm, enable_rpc_quota=False).collect(window="5h", now_epoch=now_ep)["quota"]
            self.assertFalse(q_sm["available"])
            self.assertEqual(q_sm["buckets"], [])
            self.assertEqual(q_sm["plan_type"], "pro")

        # LOW-04: CLI Codex summary qualifies historical official quota when active provider is a relay
        relay_cli = render_cli_report(
            {
                "generated_at": now_ep,
                "window": "5h",
                "summary": {},
                "codex": {
                    "available": True,
                    "model_provider": "relay_hub",
                    "summary": {"active_terminal_count": 1, "root_thread_count": 1, "all_calls": 5, "calls": 5},
                    "quota": {
                        "available": True,
                        "is_official_provider": False,
                        "plan_type": "pro",
                        "buckets": [{"is_main_pool": True, "remaining_percent": 90.0, "is_stale_reset": False}],
                    },
                },
            }
        )
        self.assertIn("90.0% left", relay_cli)
        self.assertIn("(hist official)", relay_cli)

        # Round-4b counterexamples:
        # (a) HIGH-01 conflicting explicit `rate_limits.model_provider = "relay"` inside an `openai` session (and before late metadata)
        with tempfile.TemporaryDirectory() as tmp_c:
            cdx_c = os.path.join(tmp_c, "codex")
            sess_c = os.path.join(cdx_c, "sessions", "2026", "12", "31")
            os.makedirs(sess_c, exist_ok=True)
            cache_c = os.path.join(tmp_c, "cache_v8_c.json")
            sid_cf = "99999999-9999-4999-8999-999999999995"
            p_cf = os.path.join(sess_c, f"rollout-2026-12-31T12-00-00-{sid_cf}.jsonl")
            with open(p_cf, "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_us(now_ep - 300), "type": "session_meta", "payload": {"id": sid_cf, "model_provider": "openai"}}) + "\n")
                for i in (1, 2, 3):
                    f.write(
                        json.dumps(
                            {
                                "timestamp": iso_us(now_ep - 250 + i * 10),
                                "type": "event_msg",
                                "payload": {
                                    "type": "token_count",
                                    "info": {
                                        "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                        "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                                    },
                                    "rate_limits": (
                                        {"limit_id": "codex", "plan_type": "pro", "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": reset_ep}}
                                        if i == 3
                                        else None
                                    ),
                                },
                            }
                        )
                        + "\n"
                    )
                # Conflicting observation-level `model_provider: "relay"` (95%) must be rejected without displacing 10%
                f.write(
                    json.dumps(
                        {
                            "timestamp": iso_us(now_ep - 100),
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": None,
                                "rate_limits": {
                                    "limit_id": "codex",
                                    "model_provider": "relay",
                                    "plan_type": "pro",
                                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": reset_ep},
                                },
                            },
                        }
                    )
                    + "\n"
                )
            col_c = CodexCollector(codex_dir=cdx_c, cache_path=cache_c, enable_rpc_quota=False)
            for q_cf in (
                col_c.collect(window="5h", now_epoch=now_ep)["quota"],
                col_c.collect(window="5h", now_epoch=now_ep)["quota"],
                CodexCollector(codex_dir=cdx_c, cache_path=cache_c, enable_rpc_quota=False).collect(window="5h", now_epoch=now_ep)["quota"],
            ):
                self.assertEqual(q_cf["buckets"][0]["used_percent"], 10.0)
                self.assertEqual(q_cf["primary_estimate"]["total"]["gross_tokens"], 3000)

        # (b) MEDIUM-01 & MEDIUM-02: Omitted/null duration idempotency (`{"usedPercent": 10}` -> usable 10% bucket, preserved across subsequent NaN)
        norm_omitted = _normalize_codex_rate_window({"used_percent": 80.0})
        self.assertIsNotNone(norm_omitted)
        self.assertEqual(_normalize_codex_rate_window(norm_omitted), norm_omitted)
        with tempfile.TemporaryDirectory() as tmp_rpc2:
            cdx_rpc2 = os.path.join(tmp_rpc2, "codex")
            os.makedirs(os.path.join(cdx_rpc2, "app-server-control"), exist_ok=True)
            with open(os.path.join(cdx_rpc2, "app-server-control", "app-server-control.sock"), "w", encoding="utf-8") as f:
                f.write("")
            col_rpc2 = CodexCollector(codex_dir=cdx_rpc2, enable_rpc_quota=True)
            with mock.patch(
                "agy_dashboard.external_collectors.read_codex_rate_limits_rpc",
                side_effect=[
                    {"rateLimits": {"primary": {"usedPercent": 10.0}}},
                    {"rateLimits": {"primary": {"usedPercent": "NaN"}}},
                ],
            ):
                q_om1 = col_rpc2.collect(window="5h", now_epoch=now_ep, refresh_quota=True)["quota"]
                q_om2 = col_rpc2.collect(window="5h", now_epoch=now_ep + 5, refresh_quota=True)["quota"]
            self.assertTrue(q_om1["available"])
            self.assertEqual(q_om1["buckets"][0]["used_percent"], 10.0)
            self.assertTrue(q_om2["available"])
            self.assertEqual(q_om2["buckets"][0]["used_percent"], 10.0)

        # (c) LOW-01: True 1-nanosecond (.000100001Z vs .000100002Z) ordering on Python 3.9+ & spend_control_reached tie-breaker
        from agy_dashboard.external_collectors import _normalize_codex_rate_limit_record, _should_replace_codex_rate_limit
        from agy_dashboard.utils.timeutil import parse_iso_utc_ns

        ts_ns1 = "2026-12-31T06:25:40.000100001Z"
        ts_ns2 = "2026-12-31T06:25:40.000100002Z"
        self.assertEqual(parse_iso_utc_ns(ts_ns2) - parse_iso_utc_ns(ts_ns1), 1)
        with tempfile.TemporaryDirectory() as tmp_ns:
            cdx_ns = os.path.join(tmp_ns, "codex")
            s_ns = os.path.join(cdx_ns, "sessions")
            a_ns = os.path.join(cdx_ns, "archived_sessions")
            os.makedirs(s_ns, exist_ok=True)
            os.makedirs(a_ns, exist_ok=True)
            with open(os.path.join(s_ns, "rollout-99999999-9999-4999-8999-999999999996.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": ts_ns1, "type": "session_meta", "payload": {"id": "99999999-9999-4999-8999-999999999996", "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({"timestamp": ts_ns1, "type": "event_msg", "payload": {"type": "token_count", "info": None, "rate_limits": {"limit_id": "codex", "plan_type": "plus", "primary": {"used_percent": 60.0, "window_minutes": 10080, "resets_at": reset_ep}}}}) + "\n")
            with open(os.path.join(a_ns, "rollout-99999999-9999-4999-8999-999999999997.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": ts_ns1, "type": "session_meta", "payload": {"id": "99999999-9999-4999-8999-999999999997", "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({"timestamp": ts_ns2, "type": "event_msg", "payload": {"type": "token_count", "info": None, "rate_limits": {"limit_id": "codex", "plan_type": "pro", "primary": None, "secondary": None}}}) + "\n")
            q_ns = CodexCollector(codex_dir=cdx_ns, enable_rpc_quota=False).collect(window="5h", now_epoch=now_ep)["quota"]
            self.assertFalse(q_ns["available"])
            self.assertEqual(q_ns["buckets"], [])
            self.assertEqual(q_ns["plan_type"], "pro")

        r_spend_false = _normalize_codex_rate_limit_record(
            {"limit_id": "codex", "spend_control_reached": False, "primary": {"used_percent": 50.0, "window_minutes": 300, "resets_at": reset_ep}},
            now_ep,
            observed_at_ns=now_ep * 1_000_000_000,
            line_seq=2,
        )
        r_spend_true = _normalize_codex_rate_limit_record(
            {"limit_id": "codex", "spend_control_reached": True, "primary": {"used_percent": 50.0, "window_minutes": 300, "resets_at": reset_ep}},
            now_ep,
            observed_at_ns=now_ep * 1_000_000_000,
            line_seq=2,
        )
        assert r_spend_false is not None and r_spend_true is not None
        win_ab = r_spend_true if _should_replace_codex_rate_limit(r_spend_false, r_spend_true) else r_spend_false
        win_ba = r_spend_false if _should_replace_codex_rate_limit(r_spend_true, r_spend_false) else r_spend_true
        self.assertEqual(win_ab["spend_control_reached"], win_ba["spend_control_reached"])

        # Round-5 counterexamples:
        # (d) HIGH-01 simultaneous conflicting aliases (`model_provider: "openai"` + `modelProvider: "relay"`, and `""` + `"relay"`)
        #     both after established OpenAI metadata AND before late OpenAI metadata
        for late_meta in (False, True):
            with tempfile.TemporaryDirectory() as tmp_sim:
                cdx_sim = os.path.join(tmp_sim, "codex")
                sess_sim = os.path.join(cdx_sim, "sessions", "2026", "12", "31")
                os.makedirs(sess_sim, exist_ok=True)
                cache_sim = os.path.join(tmp_sim, "cache_v9_sim.json")
                sid_sim = "99999999-9999-4999-8999-999999999998"
                p_sim = os.path.join(sess_sim, f"rollout-2026-12-31T13-00-00-{sid_sim}.jsonl")
                with open(p_sim, "w", encoding="utf-8") as f:
                    if not late_meta:
                        f.write(json.dumps({"timestamp": iso_us(now_ep - 300), "type": "session_meta", "payload": {"id": sid_sim, "model_provider": "openai"}}) + "\n")
                    for i in (1, 2, 3):
                        f.write(
                            json.dumps(
                                {
                                    "timestamp": iso_us(now_ep - 250 + i * 10),
                                    "type": "event_msg",
                                    "payload": {
                                        "type": "token_count",
                                        "info": {
                                            "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                            "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                                        },
                                        "rate_limits": (
                                            {"limit_id": "codex", "plan_type": "pro", "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": reset_ep}}
                                            if i == 3
                                            else None
                                        ),
                                    },
                                }
                            )
                            + "\n"
                        )
                    for bad_rl in (
                        {"limit_id": "codex", "model_provider": "openai", "modelProvider": "relay", "primary": {"used_percent": 95.0, "window_minutes": 300, "resets_at": reset_ep}},
                        {"limit_id": "codex", "model_provider": "", "modelProvider": "relay", "primary": {"used_percent": 95.0, "window_minutes": 300, "resets_at": reset_ep}},
                        {"limit_id": "codex", "model_provider": "openai", "provider": None, "primary": {"used_percent": 95.0, "window_minutes": 300, "resets_at": reset_ep}},
                        {"limit_id": "codex", "modelProvider": None, "primary": {"used_percent": 95.0, "window_minutes": 300, "resets_at": reset_ep}},
                        {"limit_id": "codex", "model_provider": None, "primary": {"used_percent": 95.0, "window_minutes": 300, "resets_at": reset_ep}},
                    ):
                        f.write(json.dumps({"timestamp": iso_us(now_ep - 100), "type": "event_msg", "payload": {"type": "token_count", "info": None, "rate_limits": bad_rl}}) + "\n")
                    if late_meta:
                        f.write(json.dumps({"timestamp": iso_us(now_ep - 50), "type": "session_meta", "payload": {"id": sid_sim, "model_provider": "openai"}}) + "\n")
                col_sim = CodexCollector(codex_dir=cdx_sim, cache_path=cache_sim, enable_rpc_quota=False)
                for q_sim in (
                    col_sim.collect(window="5h", now_epoch=now_ep)["quota"],
                    col_sim.collect(window="5h", now_epoch=now_ep)["quota"],
                    CodexCollector(codex_dir=cdx_sim, cache_path=cache_sim, enable_rpc_quota=False).collect(window="5h", now_epoch=now_ep)["quota"],
                ):
                    self.assertEqual(q_sim["buckets"][0]["used_percent"], 10.0)
                    self.assertEqual(q_sim["primary_estimate"]["total"]["gross_tokens"], 3000)

        # (e) MEDIUM-02: Validated RPC quota persists across fresh collector reconstruction / disk reload (beating older rollout, respecting provider)
        with tempfile.TemporaryDirectory() as tmp_rpc_disk:
            cdx_rd = os.path.join(tmp_rpc_disk, "codex")
            sess_rd = os.path.join(cdx_rd, "sessions", "2026", "12", "31")
            os.makedirs(sess_rd, exist_ok=True)
            os.makedirs(os.path.join(cdx_rd, "app-server-control"), exist_ok=True)
            with open(os.path.join(cdx_rd, "app-server-control", "app-server-control.sock"), "w", encoding="utf-8") as f:
                f.write("")
            cache_rd = os.path.join(tmp_rpc_disk, "cache_v9_rpc.json")
            sid_rd = "99999999-9999-4999-8999-999999999999"
            with open(os.path.join(sess_rd, f"rollout-2026-12-31T14-00-00-{sid_rd}.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": iso_us(now_ep - 200), "type": "session_meta", "payload": {"id": sid_rd, "model_provider": "openai"}}) + "\n")
                f.write(json.dumps({"timestamp": iso_us(now_ep - 180), "type": "event_msg", "payload": {"type": "token_count", "info": None, "rate_limits": {"limit_id": "codex", "plan_type": "pro", "primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": reset_ep}}}}) + "\n")

            col_rd1 = CodexCollector(codex_dir=cdx_rd, cache_path=cache_rd, enable_rpc_quota=True)
            with mock.patch(
                "agy_dashboard.external_collectors.read_codex_rate_limits_rpc",
                side_effect=[
                    {"rateLimits": {"primary": {"usedPercent": 10.0}}},
                    {"rateLimits": {"primary": {"usedPercent": "NaN"}}},
                ],
            ):
                q_rd_cold = col_rd1.collect(window="5h", now_epoch=now_ep, refresh_quota=True)["quota"]
                q_rd_hot = col_rd1.collect(window="5h", now_epoch=now_ep + 5, refresh_quota=True)["quota"]

            # Fresh collector reloading from disk while RPC returns malformed NaN must still display 10% (not older 20% or Unavailable)
            col_rd2 = CodexCollector(codex_dir=cdx_rd, cache_path=cache_rd, enable_rpc_quota=True)
            with mock.patch(
                "agy_dashboard.external_collectors.read_codex_rate_limits_rpc",
                return_value={"rateLimits": {"primary": {"usedPercent": "NaN"}}},
            ):
                q_rd_disk = col_rd2.collect(window="5h", now_epoch=now_ep + 10, refresh_quota=True)["quota"]

            for q_rd in (q_rd_cold, q_rd_hot, q_rd_disk):
                self.assertTrue(q_rd["available"])
                self.assertEqual(q_rd["source"], "app_server_rpc")
                self.assertEqual(q_rd["buckets"][0]["used_percent"], 10.0)

            # Corrupt persisted `rpc_quota` `line_seq` ("bad" and [1]) must never raise or drop valid rollout stats on first collection
            with open(os.path.join(sess_rd, f"rollout-2026-12-31T14-00-00-{sid_rd}.jsonl"), "a", encoding="utf-8") as f:
                for i in (1, 2, 3):
                    f.write(
                        json.dumps(
                            {
                                "timestamp": iso_us(now_ep - 170 + i),
                                "type": "event_msg",
                                "payload": {
                                    "type": "token_count",
                                    "info": {
                                        "total_token_usage": {"input_tokens": 100 * i, "cached_input_tokens": 0, "output_tokens": 0},
                                        "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 0},
                                    },
                                },
                            }
                        )
                        + "\n"
                    )
            _ = CodexCollector(codex_dir=cdx_rd, cache_path=cache_rd, enable_rpc_quota=False).collect(window="5h", now_epoch=now_ep)
            for bad_lseq in ("bad", [1], False, -3, None, 1.5, 1_000_000_001, {}):
                with open(cache_rd, "r", encoding="utf-8") as f:
                    raw_disk = json.load(f)
                raw_disk["rpc_quota"] = {
                    "observed_at": now_ep,
                    "records": {
                        "codex": {
                            "limit_id": "codex",
                            "line_seq": bad_lseq,
                            "observed_at": now_ep,
                            "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": reset_ep},
                        }
                    },
                }
                with open(cache_rd, "w", encoding="utf-8") as f:
                    json.dump(raw_disk, f)
                col_bad_seq = CodexCollector(codex_dir=cdx_rd, cache_path=cache_rd, enable_rpc_quota=False)
                out_bad_seq = col_bad_seq.collect(window="5h", now_epoch=now_ep)
                self.assertTrue(out_bad_seq["available"])
                self.assertEqual(out_bad_seq["summary"]["calls"], 3)
                self.assertEqual(out_bad_seq["quota"]["buckets"][0]["used_percent"], 20.0)

            # Explicit null `line_seq` on cached rollout `rate_limits` record is also strictly rejected without dropping rollout stats
            with open(cache_rd, "r", encoding="utf-8") as f:
                raw_disk_rl = json.load(f)
            raw_disk_rl["rpc_quota"] = {"observed_at": 0, "records": {}}
            for f_rec in raw_disk_rl["files"].values():
                f_rec["rate_limits"] = {
                    "codex": {
                        "limit_id": "codex",
                        "line_seq": None,
                        "observed_at": now_ep,
                        "primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": reset_ep},
                    }
                }
            with open(cache_rd, "w", encoding="utf-8") as f:
                json.dump(raw_disk_rl, f)
            out_null_rl = CodexCollector(codex_dir=cdx_rd, cache_path=cache_rd, enable_rpc_quota=False).collect(window="5h", now_epoch=now_ep)
            self.assertTrue(out_null_rl["available"])
            self.assertEqual(out_null_rl["summary"]["calls"], 3)
            self.assertFalse(out_null_rl["quota"]["available"])


if __name__ == "__main__":
    unittest.main()
