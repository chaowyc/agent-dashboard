"""Isolated integration & schema-alignment tests for `colab-run` and `ColabMonitor`."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path

from agy_dashboard.colab_monitor import ColabMonitor


COLAB_RUN_BIN = os.path.expanduser("~/.local/bin/colab-run")
COLAB_RUN_PY = os.path.expanduser("~/.local/share/uv/tools/google-colab-cli/bin/python")


class ColabRunIntegrationTestCase(unittest.TestCase):
    def test_parallel_worker_is_scoped_to_one_owner_and_one_vm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            now = int(time.time())
            session = "test-gpu"
            (root / "sessions.json").write_text(json.dumps({
                session: dict(name=session, endpoint="gpu-1", accelerator="T4", variant="GPU"),
            }))
            state = root / "state"
            index = state / "parallel" / session
            index.mkdir(parents=True)
            log = root / "owner.log"
            log.write_text('{"step": 37, "tag": "baseline"}\n')
            (state / f"{session}.json").write_text(json.dumps(dict(
                session=session, run_id="owner", phase="RUNNING", pid=os.getpid(),
                log_file=str(log), allocated_gpu="T4", updated_utc=datetime.now(timezone.utc).isoformat(),
            )))
            mon = ColabMonitor(cli_dir=tmpdir, colab_dir=tmpdir, cache_path=str(root / "cache.json"),
                               ledger_path=str(root / "ledger.jsonl"), enable_cloud_probe=False,
                               colab_run_state_dir=str(state))

            def collect():
                return mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")

            baseline = collect()
            for key, owner in [("old", "previous"), ("trial", "owner"), ("invalid", "owner")]:
                out = root / key
                out.mkdir()
                info = dict(session=session, owner=owner, run_id=key)
                (index / f"{key}.json").write_text(json.dumps(dict(info, local_out=str(out), name=key, sync="drive")))
                if key == "invalid":
                    info["owner"] = "other"
                (out / "parallel_run.json").write_text(json.dumps(info))
                (out / "progress.json").write_text('{"step": 7}')
            result = collect()
            self.assertEqual(result["fleet"]["slots_used"], 1)
            self.assertEqual(len(result["agent_jobs_all"]), 1)
            vm = result["active_vms"][0]
            self.assertEqual(vm["est_ccu_per_hr"], baseline["active_vms"][0]["est_ccu_per_hr"])
            self.assertEqual([(t["run_id"], t["step"]) for t in vm["tasks"]], [("owner", 37), ("trial", 7)])
            self.assertEqual(vm["tasks"], result["agent_jobs_all"][0]["tasks"])
            (root / "trial" / f"_colab_run_manifest_{session}.json").write_text('{"run_id":"trial","exit_code":1}')
            self.assertEqual(collect()["active_vms"][0]["tasks"][1]["phase"], "failed")

    def test_parallel_tasks_edge_cases_ordering_symlinks_and_dead_vm_reconciliation(self) -> None:
        from agy_dashboard.cli import render_cli_report

        # 1. `--` boundary: remote command arguments after `--` must never demote owner runner to `parallel`
        self.assertEqual(
            ColabMonitor._classify_colab_cmd(
                "/Users/test/.local/bin/colab-run run -s gpu1 --alongside-run=own1 -- python3 train.py"
            ),
            ("parallel", "run"),
        )
        self.assertEqual(
            ColabMonitor._classify_colab_cmd(
                "/Users/test/.local/bin/colab-run run -s gpu1 -- python3 train.py --alongside-run own1"
            ),
            ("runner", "run"),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            now = int(time.time())
            session = "multi-gpu"
            (root / "sessions.json").write_text(
                json.dumps({session: dict(name=session, endpoint="gpu-m1", accelerator="A100", variant="GPU")})
            )
            state = root / "state"
            index = state / "parallel" / session
            index.mkdir(parents=True)

            # Owner stdout rolled past JSON lines; fallback `<local_out>/progress.json` + trailing slash on local_out
            owner_out = root / "owner_exp"
            owner_out.mkdir()
            (owner_out / "progress.json").write_text(json.dumps({"step": 128, "tag": "main-train"}))
            owner_log = root / "owner.log"
            owner_log.write_text("plain training output line without json step\n")
            (state / f"{session}.json").write_text(
                json.dumps(
                    dict(
                        session=session,
                        run_id="owner1",
                        phase="RUNNING",
                        pid=os.getpid(),
                        log_file=str(owner_log),
                        local_out=str(owner_out) + "/",
                        allocated_gpu="A100",
                        started_epoch=now - 120,
                        updated_epoch=now - 5,
                        host_pulled_seq=2,
                        gdrive_synced_seq=2,
                        updated_utc=datetime.now(timezone.utc).isoformat(),
                    )
                )
            )

            # First launched child has hex prefix `ff...`, second has `00...` + null interval/started_epoch
            t1_id = "ff99_trial_one"
            t1_out = root / t1_id
            t1_out.mkdir()
            t1_id_payload = dict(session=session, owner="owner1", run_id=t1_id)
            (t1_out / "parallel_run.json").write_text(json.dumps(t1_id_payload))
            (t1_out / "progress.json").write_text(json.dumps({"step": 42}))
            (index / f"{t1_id}.json").write_text(
                json.dumps(
                    dict(
                        t1_id_payload,
                        local_out=str(t1_out),
                        name="ablation-a",
                        started_epoch=now - 90,
                        interval=60.0,
                        sync="drive",
                    )
                )
            )

            t2_id = "0011_trial_two"
            t2_out = root / t2_id
            t2_out.mkdir()
            t2_id_payload = dict(session=session, owner="owner1", run_id=t2_id)
            (t2_out / "parallel_run.json").write_text(json.dumps(t2_id_payload))
            (t2_out / "progress.json").write_text(json.dumps({"step": 15}))
            (index / f"{t2_id}.json").write_text(
                json.dumps(
                    dict(
                        t2_id_payload,
                        local_out=str(t2_out),
                        name="ablation-b",
                        started_epoch=None,
                        updated_epoch=now - 30,
                        interval=None,
                        sync="local",
                    )
                )
            )

            # Corrupt empty `{}` parallel_run.json must be rejected rather than treated as unmirrored
            bad_empty_id = "bad_empty_identity"
            bad_empty_out = root / bad_empty_id
            bad_empty_out.mkdir()
            (bad_empty_out / "parallel_run.json").write_text("{}")
            (bad_empty_out / "progress.json").write_text(json.dumps({"step": 999}))
            (index / f"{bad_empty_id}.json").write_text(
                json.dumps(
                    dict(
                        session=session,
                        owner="owner1",
                        run_id=bad_empty_id,
                        local_out=str(bad_empty_out),
                        started_epoch=now - 50,
                    )
                )
            )

            # Leaf symlink `local_out` must be rejected
            real_target = root / "outside_dir"
            real_target.mkdir()
            sym_id = "symlink_escape"
            sym_path = root / sym_id
            os.symlink(real_target, sym_path)
            (real_target / "parallel_run.json").write_text(
                json.dumps(dict(session=session, owner="owner1", run_id=sym_id))
            )
            (index / f"{sym_id}.json").write_text(
                json.dumps(
                    dict(
                        session=session,
                        owner="owner1",
                        run_id=sym_id,
                        local_out=str(sym_path),
                        started_epoch=now - 40,
                    )
                )
            )

            # Boolean `exit_code: false` must NOT be treated as `exit_code == 0`, and missing `name` falls back to `out.parent.name`
            bool_id = "zz_bool_exit"
            bool_out = root / "bool_exp" / bool_id
            bool_out.mkdir(parents=True)
            bool_ident = dict(session=session, owner="owner1", run_id=bool_id)
            (bool_out / "parallel_run.json").write_text(json.dumps(bool_ident))
            (bool_out / f"_colab_run_manifest_{session}.json").write_text(
                json.dumps({"run_id": bool_id, "exit_code": False})
            )
            (index / f"{bool_id}.json").write_text(
                json.dumps(dict(bool_ident, local_out=str(bool_out), started_epoch=now - 10, sync="drive"))
            )

            mon = ColabMonitor(
                cli_dir=tmpdir,
                colab_dir=tmpdir,
                cache_path=str(root / "cache.json"),
                ledger_path=str(root / "ledger.jsonl"),
                enable_cloud_probe=False,
                colab_run_state_dir=str(state),
            )
            snap = mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
            vm_tasks = snap["active_vms"][0]["tasks"]
            self.assertEqual(
                [(t["run_id"], t["name"], t["step"], t["phase"]) for t in vm_tasks],
                [
                    ("owner1", "main-train", 128, "running"),
                    (t1_id, "ablation-a", 42, "running"),
                    (t2_id, "ablation-b", 15, "running"),
                    (bool_id, "bool_exp", None, "failed"),
                ],
            )

            # CLI view renders multi-task summary cleanly
            cli_out = render_cli_report(
                {
                    "generated_at": now,
                    "elapsed_ms": 2,
                    "window": "5h",
                    "summary": {},
                    "colab": snap,
                    "threads": [],
                    "models": [],
                    "projects": [],
                }
            )
            self.assertIn("tasks:3/4", cli_out)
            self.assertIn("main-train", cli_out)
            self.assertIn("ablation-a", cli_out)

            # Mark t1 completed (`exit_code: 0`), then release owner VM while t2 has no completion manifest
            (t1_out / f"_colab_run_manifest_{session}.json").write_text(
                json.dumps({"run_id": t1_id, "session": session, "exit_code": 0, "missing_expected_files": []})
            )
            (root / "sessions.json").write_text("{}")
            (state / f"{session}.json").write_text(
                json.dumps(
                    dict(
                        session=session,
                        run_id="owner1",
                        phase="COMPLETED",
                        exit_code=0,
                        vm_released=True,
                        local_out=str(owner_out),
                        allocated_gpu="A100",
                        started_epoch=now - 120,
                        updated_epoch=now,
                        finished_epoch=now,
                        updated_utc=datetime.now(timezone.utc).isoformat(),
                    )
                )
            )
            ended_snap = mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 5, ps_override="")
            ended_tasks = {t["run_id"]: t["phase"] for t in ended_snap["agent_jobs_all"][0]["tasks"]}
            self.assertEqual(ended_tasks["owner1"], "ended")
            self.assertEqual(ended_tasks[t1_id], "done")
            self.assertEqual(ended_tasks[t2_id], "lost")
            self.assertEqual(ended_tasks[bool_id], "failed")

    def test_checkpoint_sync_is_not_experiment_completion(self) -> None:
        def job(lines, hb=None, **fields):
            record = dict(session="training", run_id="this-run", phase="RUNNING", substep="executing",
                          vm_sync_seq=5, host_pulled_seq=1, gdrive_synced_seq=1)
            record.update(fields)
            hints = ColabMonitor._extract_colab_run_log_hints(lines, "this-run")
            return ColabMonitor._build_colab_run_job(
                record, {"accelerator": "A100"}, [], [], [], [], set(), False, hb, hints,
                True, 1000, ("", "", ""), 0.0, 0.0)

        notes = ["Snapshot pull note: colab download timed out after 180.0 seconds",
                 "Syncing results to Google Drive via Mac rclone", "EMG_PACK_OK"]
        for note in notes:
            with self.subTest(note=note):
                running = job([note, "[SafeCT-GRPO Step 130/160] reward=1.2699"])
                self.assertEqual(running["effective_phase"], "RUNNING")
                self.assertEqual([stage["status"] for stage in running["stages"]][2:],
                                 ["active", "pending", "pending", "pending"])
                self.assertIn("VM #5", running["stages"][2]["summary"])

        stale = '[COLAB-RUN-DONE] {"run_id":"previous-run","exit_code":0}'
        old_hb = {"lifecycle_hints": ColabMonitor._extract_colab_run_log_hints([stale, notes[1]])}
        self.assertEqual(job([stale, notes[1]], hb=old_hb)["effective_phase"], "RUNNING")
        done = '[COLAB-RUN-DONE] {"run_id":"this-run","exit_code":0}'
        for final in [job([done, notes[1]]), job(notes, substep="final_pulling_out"),
                      job(notes, stage_timestamps={"vm_done": 990, "final_syncing": 991})]:
            self.assertEqual(final["effective_phase"], "FINAL_SYNCING")
            self.assertEqual(final["stages"][3]["status"], "done")
            self.assertEqual(final["stages"][4]["status"], "active")
        self.assertEqual(job([done], substep="releasing_vm")["effective_phase"], "RELEASING_GPU")

    @unittest.skipUnless(os.path.isfile(COLAB_RUN_BIN) and os.access(COLAB_RUN_BIN, os.X_OK), "colab-run binary not installed")
    def test_dry_run_status_history_and_monitor_alignment(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = os.path.join(tmpdir, "state")
            out_dir = os.path.join(tmpdir, "out")
            ws_dir = os.path.join(tmpdir, "repo")
            os.makedirs(os.path.join(ws_dir, "src"), exist_ok=True)
            with open(os.path.join(ws_dir, "src", "train.py"), "w", encoding="utf-8") as f:
                f.write("print('ok')\n")

            sess_name = f"agytest-{os.getpid()}-{uuid.uuid4().hex[:6]}"
            tmp_mirror = f"/tmp/colab-run-{sess_name}.json"
            env = dict(os.environ)
            env["COLAB_RUN_STATE_DIR"] = state_dir

            try:
                # 1. Real `colab-run run --dry-run` with secret env vars (must strip env_vars!)
                cmd = [
                    COLAB_RUN_BIN,
                    "run",
                    "-s",
                    sess_name,
                    "-p",
                    "testproj",
                    "--tier",
                    "40g",
                    "--local-out",
                    out_dir,
                    "--repo-root",
                    ws_dir,
                    "--include",
                    "src",
                    "--env",
                    "HF_TOKEN=hf_SecretTokenForTest1234567890",
                    "--env",
                    "API_KEY=sk-1234567890abcdefghijklmnop",
                    "--dry-run",
                    "--",
                    "python3 -m src.train",
                ]
                proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr + "\n" + proc.stdout)
                dry_rec = json.loads(proc.stdout)
                self.assertEqual(dry_rec["session"], sess_name)
                self.assertEqual(dry_rec["phase"], "DRY_RUN_OK")
                self.assertEqual(dry_rec["substep"], "finished")
                self.assertEqual(dry_rec["attempt"], 1)
                self.assertTrue(dry_rec.get("run_id"))
                self.assertTrue(dry_rec.get("vm_released"))
                self.assertGreater(dry_rec.get("upload_total_bytes", 0), 0)
                self.assertEqual(dry_rec["gpu_ladder"], ["G4", "A100", "A100-hm"])
                self.assertNotIn("env_vars", dry_rec)
                self.assertNotIn("hf_SecretTokenForTest", proc.stdout)
                self.assertNotIn("sk-1234567890", proc.stdout)
                self.assertIn("finished", dry_rec.get("stage_timestamps") or {})
                self.assertIsInstance(dry_rec.get("stage_durations_sec"), dict)
                # Dry-run should not pollute runs_history.jsonl
                self.assertFalse(os.path.exists(os.path.join(state_dir, "runs_history.jsonl")))

                # Feed dry-run output directly into ColabMonitor
                mon = ColabMonitor(
                    cli_dir=os.path.join(tmpdir, "cli"),
                    colab_dir=os.path.join(tmpdir, "colab"),
                    cache_path=os.path.join(tmpdir, "ccache.json"),
                    ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                    enable_cloud_probe=False,
                    colab_run_state_dir=state_dir,
                )
                now_sec = mon.cloud_fetcher and int(__import__("time").time())
                col = mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now_sec, ps_override="")
                self.assertEqual(len(col["agent_jobs_all"]), 1)
                job = col["agent_jobs_all"][0]
                self.assertEqual(job["session"], sess_name)
                self.assertEqual(job["run_id"], dry_rec["run_id"])
                self.assertEqual(job["overall_state"], "succeeded")
                self.assertEqual(job["est_ccu_burned"], 0.0)
                self.assertEqual(job["gpu_ladder"], ["G4", "A100", "A100-hm"])

                # 2. Test `colab-run status --json --history 5` with multi-attempt history + dedup
                hist_path = os.path.join(state_dir, "runs_history.jsonl")
                with open(hist_path, "w", encoding="utf-8") as hf:
                    hf.write(json.dumps({"session": sess_name, "run_id": "run-a1", "attempt": 1, "phase": "RUNNING", "updated_utc": "2026-12-05T00:00:10Z"}) + "\n")
                    hf.write(json.dumps({"session": sess_name, "run_id": "run-a1", "attempt": 1, "phase": "FAILED_HELD_WARM", "updated_utc": "2026-12-05T00:01:00Z", "stage_durations_sec": {"request_gpu": 12.0, "allocate_start": 18.5, "exp_finish": 40.0}}) + "\n")
                    hf.write(json.dumps({"session": sess_name, "run_id": "run-a2", "attempt": 2, "reused_from_run_id": "run-a1", "phase": "SUCCEEDED", "updated_utc": "2026-12-05T00:05:00Z"}) + "\n")

                st_proc = subprocess.run(
                    [COLAB_RUN_BIN, "status", "--json", "--history", "5"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(st_proc.returncode, 0, st_proc.stderr)
                st_data = json.loads(st_proc.stdout)
                self.assertEqual(len(st_data["tracked_runs"]), 1)
                hist_runs = st_data["history_runs"]
                self.assertEqual(len(hist_runs), 2)
                self.assertEqual(hist_runs[0]["run_id"], "run-a2")
                self.assertEqual(hist_runs[1]["run_id"], "run-a1")
                self.assertEqual(hist_runs[1]["phase"], "FAILED_HELD_WARM")
            finally:
                if os.path.exists(tmp_mirror):
                    os.unlink(tmp_mirror)

    @unittest.skipUnless(os.path.isfile(COLAB_RUN_BIN) and os.path.isfile(COLAB_RUN_PY), "colab-run or uv python missing")
    def test_colab_run_lifecycle_helpers_process_lost_redaction_and_warm_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = os.path.join(tmpdir, "state")
            os.makedirs(state_dir, exist_ok=True)
            sess = f"agyproc-{os.getpid()}-{uuid.uuid4().hex[:6]}"
            tmp_mirror = f"/tmp/colab-run-{sess}.json"
            driver = r'''
import importlib.machinery, importlib.util, json, os, sys, time
from pathlib import Path
from unittest import mock

colab_run_path, state_dir_str, sess = sys.argv[1:4]
loader = importlib.machinery.SourceFileLoader("colab_run_mod", colab_run_path)
spec = importlib.util.spec_from_loader("colab_run_mod", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)

sdir = Path(state_dir_str)
mod.STATE_DIR = sdir

# A. _sanitize_state_dict redaction + env_vars stripping
san = mod._sanitize_state_dict({
    "session": sess,
    "env_vars": {"SECRET": "topsecret"},
    "last_error": "Bearer super_secret_token_12345 and sk-abcdefghijklmnop1234 and HF_TOKEN=hf_abcdef1234567890",
    "rclone_push_error": "https://x.colab.dev/?colab-runtime-proxy-token=tok_secret_abc999",
    "session_line": "AQ.Abcdefghijklmnop1234567890",
})
assert "env_vars" not in san
assert "super_secret_token_12345" not in san["last_error"]
assert "sk-abcdefghijklmnop1234" not in san["last_error"]
assert "hf_abcdef1234567890" not in san["last_error"]
assert "tok_secret_abc999" not in san["rclone_push_error"]
assert "AQ.Abcdefghijklmnop1234567890" not in san["session_line"]

# B. StateTracker full lifecycle + finalize + archive_to_history
tr = mod.StateTracker(sess, {
    "session": sess,
    "run_id": "rid-run1",
    "attempt": 1,
    "phase": "INITIALIZING",
    "substep": "initializing",
    "pid": 999999,  # intentionally dead PID
    "started_utc": "2026-12-05T00:00:00Z",
    "allocated_gpu": "A100",
})
tr.mark_stage("initializing", 1000)
tr.mark_stage("grabbing_gpu", 1002)
tr.mark_stage("allocated", 1010)
tr.mark_stage("bootstrapping", 1010)
tr.mark_stage("running", 1025)
tr.update(phase="RUNNING", substep="executing", vm_sync_seq=2, synced_files=5)

# Verify dead orphaned state triggers PROCESS_LOST archival without raising!
prev = mod.check_no_active_session_runner(sess)
assert prev is not None and prev["phase"] == "PROCESS_LOST"
assert prev["substep"] == "process_lost"
assert prev["vm_released"] is True
assert "finished" in prev["stage_timestamps"]
assert prev["stage_durations_sec"]["request_gpu"] == 8.0
assert prev["stage_durations_sec"]["allocate_start"] == 15.0

# C. Warm reuse increments attempt & links reused_from_run_id
import inspect
tr2 = mod.StateTracker(sess, {
    "session": sess,
    "run_id": "rid-run2",
    "attempt": 1,
    "phase": "INITIALIZING",
    "substep": "initializing",
    "pid": os.getpid(),
})
live_line = f"[{sess}] ep-1 | Hardware: A100 | Shape: High-RAM | Variant: GPU"
alloc_sig = inspect.signature(mod.allocate_gpu_session).parameters
alloc_kwargs = dict(
    session=sess,
    ladder=[("A100", True)],
    poll_interval=30.0,
    max_wait_min=5.0,
    reuse_session=True,
    tracker=tr2,
    abort_check=lambda: False,
    prev_state=prev,
)
if "tunnel" in alloc_sig:
    alloc_kwargs["tunnel"] = None
    alloc_kwargs["max_active"] = None
else:
    alloc_kwargs["proxy_url"] = None

status_patch = (
    mock.patch.object(mod, "check_session_live_status", return_value=(True, live_line, ""))
    if hasattr(mod, "check_session_live_status")
    else mock.patch.object(mod, "session_exists_live", return_value=(True, live_line))
)
with status_patch:
    gpu, hm, line, reused = mod.allocate_gpu_session(**alloc_kwargs)
assert reused is True and gpu == "A100" and hm is True
assert tr2.data["attempt"] == 2
assert tr2.data["reused_from_run_id"] == "rid-run1"
tr2.mark_stage("bootstrapping", 2000)
tr2.mark_stage("running", 2012)
tr2.mark_stage("vm_done", 2100)
tr2.mark_stage("final_syncing", 2101)
tr2.mark_stage("releasing", 2106)
tr2.finalize(phase="SUCCEEDED", substep="finished", exit_code=0, vm_released=True)
tr2.archive_to_history()
print(json.dumps({"ok": True, "durs1": prev["stage_durations_sec"], "durs2": tr2.data["stage_durations_sec"]}))
'''
            env = dict(os.environ)
            env["COLAB_RUN_STATE_DIR"] = state_dir
            try:
                res = subprocess.run(
                    [COLAB_RUN_PY, "-c", driver, COLAB_RUN_BIN, state_dir, sess],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(res.returncode, 0, res.stderr + "\n" + res.stdout)
                parsed = json.loads(res.stdout)
                self.assertTrue(parsed["ok"])

                # Now verify ColabMonitor renders BOTH the archived PROCESS_LOST attempt AND the SUCCEEDED attempt accurately!
                mon = ColabMonitor(
                    cli_dir=os.path.join(tmpdir, "cli"),
                    colab_dir=os.path.join(tmpdir, "colab"),
                    cache_path=os.path.join(tmpdir, "ccache.json"),
                    ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                    enable_cloud_probe=False,
                    colab_run_state_dir=state_dir,
                )
                col = mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=int(__import__("time").time()) + 60, ps_override="")
                by_rid = {j["run_id"]: j for j in col["agent_jobs_all"]}
                self.assertIn("rid-run1", by_rid)
                self.assertIn("rid-run2", by_rid)

                j1 = by_rid["rid-run1"]
                self.assertTrue(j1["process_lost"])
                self.assertEqual(j1["overall_state"], "lost")
                self.assertEqual(j1["phase"], "PROCESS_LOST")
                self.assertEqual(j1["substep"], "process_lost")
                self.assertEqual(j1["current_step"], 4)
                st1 = {s["key"]: s for s in j1["stages"]}
                self.assertEqual(st1["request_gpu"]["status"], "done")
                self.assertEqual(st1["request_gpu"]["duration_sec"], 8)
                self.assertEqual(st1["request_gpu"]["started_epoch"], 1002)
                self.assertEqual(st1["request_gpu"]["ended_epoch"], 1010)
                self.assertEqual(st1["allocate_start"]["status"], "done")
                self.assertEqual(st1["allocate_start"]["duration_sec"], 15)
                self.assertEqual(st1["allocate_start"]["started_epoch"], 1010)
                self.assertEqual(st1["allocate_start"]["ended_epoch"], 1025)
                self.assertEqual(st1["exp_finish"]["status"], "failed")
                self.assertEqual(st1["exp_finish"]["started_epoch"], 1025)
                self.assertGreater(st1["exp_finish"]["ended_epoch"], 1025)

                j2 = by_rid["rid-run2"]
                self.assertEqual(j2["overall_state"], "succeeded")
                self.assertEqual(j2["attempt"], 2)
                self.assertEqual(j2["reused_from_run_id"], "rid-run1")
                self.assertEqual(j2["stage_durations_sec"]["request_gpu"], 0)
                st2 = {s["key"]: s for s in j2["stages"]}
                self.assertEqual(st2["exp_finish"]["started_epoch"], 2012)
                self.assertEqual(st2["exp_finish"]["ended_epoch"], 2100)
                self.assertEqual(st2["final_sync"]["status"], "skipped")
                self.assertIsNone(st2["final_sync"]["started_epoch"])
                self.assertIsNone(st2["final_sync"]["ended_epoch"])
                self.assertEqual(st2["release_gpu"]["started_epoch"], 2106)
                self.assertGreaterEqual(st2["release_gpu"]["ended_epoch"], 2106)
            finally:
                if os.path.exists(tmp_mirror):
                    os.unlink(tmp_mirror)

    def test_explicit_process_lost_stage_detection_and_log_run_id_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            now_ep = int(time.time())
            def iso_utc(ep: int) -> str:
                return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            state_dir = os.path.join(tmpdir, "state")
            os.makedirs(state_dir, exist_ok=True)
            log_path = os.path.join(tmpdir, "colab_run_sess-lost.log")
            with open(log_path, "w", encoding="utf-8") as lf:
                lf.write(
                    "=== colab-run session=sess-lost run_id=rid-grab-1 attempt=1 started 2026-12-05 01:00:00 ===\n"
                    "[01:00:01] [colab-run:sess-lost] [Round 1] Requesting G4 via US SOCKS5...\n"
                    "  -> G4 unavailable (HTTP_503_TRANSIENT, 12.1s)\n"
                    "=== colab-run session=sess-lost run_id=rid-boot-2 attempt=2 started 2026-12-05 01:05:00 ===\n"
                    "[01:05:02] [colab-run:sess-lost] Uploading (1/1) ws.tar.gz (10.0 KiB) -> /content/ws.tar.gz...\n"
                )
            with open(os.path.join(state_dir, "runs_history.jsonl"), "w", encoding="utf-8") as hf:
                # Lost in request stage
                hf.write(json.dumps({
                    "session": "sess-lost",
                    "run_id": "rid-grab-1",
                    "attempt": 1,
                    "phase": "PROCESS_LOST",
                    "substep": "process_lost",
                    "log_file": log_path,
                    "stage_timestamps": {"initializing": now_ep - 600, "grabbing_gpu": now_ep - 599, "finished": now_ep - 580},
                    "stage_durations_sec": {"request_gpu": 19.0},
                    "started_utc": iso_utc(now_ep - 600),
                    "updated_utc": iso_utc(now_ep - 580),
                }) + "\n")
                # Lost in bootstrap stage
                hf.write(json.dumps({
                    "session": "sess-lost",
                    "run_id": "rid-boot-2",
                    "attempt": 2,
                    "phase": "PROCESS_LOST",
                    "substep": "process_lost",
                    "allocated_gpu": "L4",
                    "log_file": log_path,
                    "stage_timestamps": {"grabbing_gpu": now_ep - 300, "allocated": now_ep - 292, "bootstrapping": now_ep - 292, "finished": now_ep - 280},
                    "stage_durations_sec": {"request_gpu": 8.0, "allocate_start": 12.0},
                    "started_utc": iso_utc(now_ep - 300),
                    "updated_utc": iso_utc(now_ep - 280),
                }) + "\n")
            # Current live-ish PROCESS_LOST in <session>.json
            with open(os.path.join(state_dir, "sess-lost.json"), "w", encoding="utf-8") as sf:
                json.dump({
                    "session": "sess-lost",
                    "run_id": "rid-boot-3",
                    "attempt": 3,
                    "phase": "PROCESS_LOST",
                    "substep": "process_lost",
                    "allocated_gpu": "T4",
                    "stage_timestamps": {"grabbing_gpu": now_ep - 100, "allocated": now_ep - 95, "bootstrapping": now_ep - 95, "finished": now_ep - 85},
                    "stage_durations_sec": {"request_gpu": 5.0, "allocate_start": 10.0},
                    "started_utc": iso_utc(now_ep - 100),
                    "updated_utc": iso_utc(now_ep - 85),
                }, sf)

            mon = ColabMonitor(
                cli_dir=os.path.join(tmpdir, "cli"),
                colab_dir=os.path.join(tmpdir, "colab"),
                cache_path=os.path.join(tmpdir, "ccache.json"),
                ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_cloud_probe=False,
                colab_run_state_dir=state_dir,
            )
            col = mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now_ep + 10, ps_override="")
            by_rid = {j["run_id"]: j for j in col["agent_jobs_all"]}
            self.assertEqual(by_rid["rid-grab-1"]["overall_state"], "lost")
            self.assertEqual(by_rid["rid-grab-1"]["current_step"], 1)
            self.assertEqual(by_rid["rid-grab-1"]["stages"][0]["started_epoch"], now_ep - 599)
            self.assertEqual(by_rid["rid-grab-1"]["stages"][0]["ended_epoch"], now_ep - 580)
            self.assertIsNone(by_rid["rid-grab-1"]["stages"][1]["started_epoch"])
            self.assertEqual(by_rid["rid-grab-1"]["last_grab_results"][0]["code"], "HTTP_503_TRANSIENT")
            self.assertEqual(by_rid["rid-boot-2"]["overall_state"], "lost")
            self.assertEqual(by_rid["rid-boot-2"]["current_step"], 2)
            self.assertEqual(by_rid["rid-boot-2"]["stages"][0]["started_epoch"], now_ep - 300)
            self.assertEqual(by_rid["rid-boot-2"]["stages"][0]["ended_epoch"], now_ep - 292)
            self.assertEqual(by_rid["rid-boot-2"]["stages"][1]["started_epoch"], now_ep - 292)
            self.assertEqual(by_rid["rid-boot-2"]["stages"][1]["ended_epoch"], now_ep - 280)
            self.assertIsNone(by_rid["rid-boot-2"]["stages"][3]["started_epoch"])
            self.assertEqual(by_rid["rid-boot-2"]["last_grab_results"], [])
            self.assertEqual(by_rid["rid-boot-3"]["overall_state"], "lost")
            self.assertEqual(by_rid["rid-boot-3"]["overall_label"], "进程丢失 (Runner 已退出)")
            self.assertEqual(by_rid["rid-boot-3"]["current_step"], 2)

    @unittest.skipUnless(os.path.isfile(COLAB_RUN_BIN) and os.path.isfile(COLAB_RUN_PY), "colab-run or uv python missing")
    def test_stop_race_protection_guaranteed_stop_verification_and_sandbox_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = os.path.join(tmpdir, "state")
            os.makedirs(state_dir, exist_ok=True)
            sess_race = f"agyrace-{uuid.uuid4().hex[:8]}"
            sess_exec = f"agyexec-{uuid.uuid4().hex[:8]}"
            tmp_mirrors = [
                f"/tmp/colab-run-{sess_race}.json",
                f"/tmp/colab-run-{sess_exec}.json",
            ]
            driver = r'''
import argparse, importlib.machinery, importlib.util, io, json, os, signal, subprocess, sys, tarfile, tempfile, time
from pathlib import Path
from unittest import mock

colab_run_path, tmpdir_str, state_dir_str, sess_race, sess_exec = sys.argv[1:6]
loader = importlib.machinery.SourceFileLoader("colab_run_mod", colab_run_path)
spec = importlib.util.spec_from_loader("colab_run_mod", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)

sdir = Path(state_dir_str)
mod.STATE_DIR = sdir

# A. Late StateTracker.update() / mark_stage() / finalize() must NEVER revert external STOPPED_MANUALLY
tr = mod.StateTracker(sess_race, {
    "session": sess_race,
    "run_id": "rid-race-1",
    "attempt": 1,
    "phase": "RUNNING",
    "substep": "executing",
    "pid": os.getpid(),  # same PID -> pid_is_alive() is False so cmd_stop skips self-kill
    "host_pulled_seq": 10,
    "gdrive_synced_seq": 9,
    "started_utc": "2026-12-05T00:00:00Z",
    "stage_timestamps": {"initializing": 1000, "grabbing_gpu": 1001, "allocated": 1005, "bootstrapping": 1005, "running": 1015},
})
with mock.patch.object(mod, "guaranteed_stop_session", return_value=True):
    rc_stop = mod.cmd_stop(argparse.Namespace(session=sess_race))
assert rc_stop == 0

disk_after_stop = json.loads((sdir / f"{sess_race}.json").read_text(encoding="utf-8"))
assert disk_after_stop["phase"] == "STOPPED_MANUALLY"
assert disk_after_stop["vm_released"] is True

# Simulate late _host_sync_loop & _on_signal/finally tries after cmd_stop
tr.update(phase="RUNNING", substep="executing", host_pulled_seq=11, gdrive_synced_seq=11, gdrive_synced=True, last_gdrive_sync_local="2026-12-05 00:05:00", rclone_push_error="")
tr.mark_stage("releasing", 9999, force=True)
fin = tr.finalize(phase="ABORTED", substep="finished", vm_released=False, exit_code=143)
assert fin["phase"] == "STOPPED_MANUALLY", fin
assert fin["substep"] == "stopped_manually", fin
assert fin["vm_released"] is True, fin
assert fin["host_pulled_seq"] == 11
assert fin["gdrive_synced_seq"] == 11

disk_final = json.loads((sdir / f"{sess_race}.json").read_text(encoding="utf-8"))
assert disk_final["phase"] == "STOPPED_MANUALLY"
assert disk_final["vm_released"] is True
assert mod.check_no_active_session_runner(sess_race)["phase"] == "STOPPED_MANUALLY"

# B. Real subprocess runner + concurrent `cmd_stop` signals active PID via SIGTERM with ZERO double-stop
tmpdir = Path(tmpdir_str)
calls_log = tmpdir / "fake_colab_calls.log"
alive_flag = tmpdir / "vm_alive.flag"
fake_colab = tmpdir / "fake_colab.py"
fake_colab.write_text(f"""#!{sys.executable}
import signal, sys, time
from pathlib import Path
calls_log = Path({str(calls_log)!r})
alive_flag = Path({str(alive_flag)!r})
args = sys.argv[1:]
with calls_log.open("a", encoding="utf-8") as f:
    f.write(" ".join(args) + "\\n")
sub = args[0] if args else ""
if sub == "new":
    alive_flag.write_text("1", encoding="utf-8")
    print("Session READY")
    sys.exit(0)
if sub == "sessions":
    if alive_flag.is_file():
        print("[{sess_exec}] ep-mock | Hardware: A100 | Shape: Standard | Variant: GPU")
    sys.exit(0)
if sub == "stop":
    alive_flag.unlink(missing_ok=True)
    print("Stopped")
    sys.exit(0)
if sub == "upload":
    sys.exit(0)
if sub == "download":
    sys.exit(1)
if sub == "exec":
    stopped = False
    def _h(_s, _f):
        global stopped
        stopped = True
    signal.signal(signal.SIGTERM, _h)
    print('[COLAB-RUN-STAGE] {{"stage": "running"}}', flush=True)
    for _ in range(80):
        if stopped:
            sys.exit(143)
        time.sleep(0.1)
    sys.exit(0)
sys.exit(0)
""", encoding="utf-8")
os.chmod(fake_colab, 0o755)

fake_rclone = tmpdir / "fake_rclone.py"
fake_rclone.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n", encoding="utf-8")
os.chmod(fake_rclone, 0o755)

runner_wrapper = tmpdir / "colab-run-mock-runner.py"
runner_wrapper.write_text(f"""import importlib.machinery, importlib.util, sys
from pathlib import Path
loader = importlib.machinery.SourceFileLoader("cr_child", {colab_run_path!r})
spec = importlib.util.spec_from_loader("cr_child", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
m.COLAB_BIN = Path({str(fake_colab)!r})
m.RCLONE_BIN = Path({str(fake_rclone)!r})
m.STATE_DIR = Path({state_dir_str!r})
sys.argv = [{colab_run_path!r}] + sys.argv[1:]
sys.exit(m.main())
""", encoding="utf-8")

child_out = tmpdir / "child_out"
child_proc = subprocess.Popen(
    [
        sys.executable,
        str(runner_wrapper),
        "run",
        "-s",
        sess_exec,
        "-p",
        "testproj",
        "--tier",
        "40g",
        "--local-out",
        str(child_out),
        "--no-us-proxy",
        "--max-wait-min",
        "0.2",
        "--poll-interval",
        "1",
        "--early-fail-hold-min",
        "0",
        "--",
        "python3 -c 'print(1)'",
    ],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
)
try:
    st_exec_path = sdir / f"{sess_exec}.json"
    deadline = time.time() + 10.0
    reached_running = False
    last_cur = None
    while time.time() < deadline:
        if st_exec_path.is_file():
            try:
                cur = json.loads(st_exec_path.read_text(encoding="utf-8"))
                last_cur = cur
                if cur.get("phase") == "RUNNING" and cur.get("substep") in ("starting_exec", "executing"):
                    reached_running = True
                    break
            except Exception:
                pass
        assert child_proc.poll() is None, f"Child exited prematurely rc={child_proc.returncode}: {child_proc.stdout.read() if child_proc.stdout else ''}"
        time.sleep(0.05)
    assert reached_running, f"Child runner did not reach RUNNING in time; last_cur={last_cur}; calls={calls_log.read_text(encoding='utf-8') if calls_log.is_file() else ''}"

    with mock.patch.object(mod, "COLAB_BIN", fake_colab):
        rc_exec_stop = mod.cmd_stop(argparse.Namespace(session=sess_exec))
    assert rc_exec_stop == 0

    child_rc = child_proc.wait(timeout=8.0)
    assert child_proc.poll() is not None
finally:
    if child_proc.poll() is None:
        child_proc.kill()
        child_proc.wait(timeout=3.0)

call_lines = calls_log.read_text(encoding="utf-8").splitlines()
stop_calls = [ln for ln in call_lines if ln.startswith("stop ")]
assert len(stop_calls) == 1, f"Expected exactly 1 colab stop call, got {stop_calls}"

final_exec_st = json.loads((sdir / f"{sess_exec}.json").read_text(encoding="utf-8"))
assert final_exec_st["phase"] == "STOPPED_MANUALLY", final_exec_st
assert final_exec_st["vm_released"] is True
hist_exec = [r for r in mod.load_deduped_run_history(20) if r.get("session") == sess_exec]
assert len(hist_exec) == 1 and hist_exec[0]["phase"] == "STOPPED_MANUALLY", hist_exec

# C. guaranteed_stop_session must NOT report Verified/True when `colab sessions` fails (sandbox/offline)
with mock.patch.object(mod.time, "sleep"):
    with mock.patch.object(
        mod,
        "run_colab_cmd",
        return_value=subprocess.CompletedProcess(["colab"], 1, stdout="", stderr="Operation not permitted"),
    ):
        err_buf = io.StringIO()
        with mock.patch.object(sys, "stderr", err_buf):
            assert mod.guaranteed_stop_session(sess_race) is False
        assert "Verified [" not in err_buf.getvalue()

    # Yet if VM disappeared cleanly (`colab sessions` exits 0 without listing session), returns True even if `stop` returned rc=1
    def _gone_side_effect(cmd_args, **kw):
        if cmd_args[0] == "stop":
            return subprocess.CompletedProcess(["colab"], 1, stdout="", stderr="not found")
        return subprocess.CompletedProcess(["colab"], 0, stdout="", stderr="")
    with mock.patch.object(mod, "run_colab_cmd", side_effect=_gone_side_effect):
        assert mod.guaranteed_stop_session(sess_race) is True

# Also when stop fails (`ok=False`) on an active runner PID, cmd_stop leaves runner alive & returns 1
live_dummy = subprocess.Popen([sys.executable, str(runner_wrapper), "status"])
live_pid_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)", "colab-run", "-s", sess_race])
live_dummy.wait(timeout=5.0)
try:
    mod.atomic_write_session_state(sess_race, {
        "session": sess_race,
        "run_id": "rid-live-keep",
        "phase": "RUNNING",
        "pid": live_pid_proc.pid,
        "vm_released": False,
    }, state_dir=sdir)
    with mock.patch.object(mod, "guaranteed_stop_session", return_value=False):
        assert mod.cmd_stop(argparse.Namespace(session=sess_race)) == 1
    assert live_pid_proc.poll() is None, "cmd_stop killed active runner despite unverified stop!"
    kept = json.loads((sdir / f"{sess_race}.json").read_text(encoding="utf-8"))
    assert kept["phase"] == "RUNNING"
finally:
    live_pid_proc.kill()
    live_pid_proc.wait(timeout=3.0)

# D. ensure_pysocks_and_us_tunnel never enables silent direct fallback when ssh_key.is_file() hits PermissionError
with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod, "tcp_port_open", return_value=False):
    with mock.patch.object(
        mod.subprocess,
        "run",
        return_value=subprocess.CompletedProcess(["python"], 0, stdout="", stderr=""),
    ):
        with mock.patch.object(Path, "is_file", side_effect=PermissionError("sandbox blocked")):
            try:
                res_tun = mod.ensure_pysocks_and_us_tunnel(sess_race, "u@h", Path("/root/.ssh/id_rsa"), 10808)
                assert res_tun is None
            except RuntimeError as exc_tun:
                assert "PermissionError" in str(exc_tun) or "US tunnel" in str(exc_tun)

# E. pull_vm_snapshot_to_local never leaks `._pull_*.tar.gz` into vm_stage_dir or local_out
local_out = tmpdir / "pull_out"
stage_dir = tmpdir / "vm_stage"
def _fake_download(cmd_args, **kw):
    dst = Path(cmd_args[4])
    payload = tmpdir / "sample_metric.json"
    payload.write_text('{"ok": true}\n', encoding="utf-8")
    with tarfile.open(dst, "w:gz") as tf:
        tf.add(str(payload), arcname="metrics.json")
    return subprocess.CompletedProcess(["colab"], 0, stdout="ok", stderr="")

with mock.patch.object(mod, "run_colab_cmd", side_effect=_fake_download):
    assert mod.pull_vm_snapshot_to_local(sess_race, "/content/_sync.tar.gz", local_out, vm_stage_dir=stage_dir) is True
assert (local_out / "metrics.json").is_file()
assert not any(p.name.startswith("._pull_") or p.name.endswith(".tar.gz") for p in local_out.rglob("*"))
assert not any(p.name.startswith("._pull_") or p.name.endswith(".tar.gz") for p in stage_dir.rglob("*"))

print(json.dumps({"ok": True}))
'''
            env = dict(os.environ)
            env["COLAB_RUN_STATE_DIR"] = state_dir
            try:
                res = subprocess.run(
                    [COLAB_RUN_PY, "-c", driver, COLAB_RUN_BIN, tmpdir, state_dir, sess_race, sess_exec],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(res.returncode, 0, res.stderr + "\n" + res.stdout)
                parsed = json.loads(res.stdout.strip().splitlines()[-1])
                self.assertTrue(parsed["ok"])
            finally:
                for tp in tmp_mirrors:
                    if os.path.exists(tp):
                        os.unlink(tp)

    def test_monitor_orders_current_and_archived_process_lost_by_recency(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            now_ep = int(time.time())
            def iso_utc(ep: int) -> str:
                return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            state_dir = os.path.join(tmpdir, "state")
            os.makedirs(state_dir, exist_ok=True)

            # Historical archived PROCESS_LOST for sess-a
            with open(os.path.join(state_dir, "runs_history.jsonl"), "w", encoding="utf-8") as hf:
                hf.write(json.dumps({
                    "session": "sess-a",
                    "run_id": "rid-a-old-lost",
                    "attempt": 1,
                    "phase": "PROCESS_LOST",
                    "substep": "process_lost",
                    "allocated_gpu": "A100",
                    "started_utc": iso_utc(now_ep - 400),
                    "updated_utc": iso_utc(now_ep - 300),
                    "finished_utc": iso_utc(now_ep - 300),
                }) + "\n")

            # Current latest run for sess-a SUCCEEDED cleanly (newer than archived lost)
            with open(os.path.join(state_dir, "sess-a.json"), "w", encoding="utf-8") as sf:
                json.dump({
                    "session": "sess-a",
                    "run_id": "rid-a-new-ok",
                    "attempt": 2,
                    "phase": "SUCCEEDED",
                    "substep": "finished",
                    "allocated_gpu": "A100",
                    "vm_released": True,
                    "started_utc": iso_utc(now_ep - 120),
                    "updated_utc": iso_utc(now_ep - 30),
                    "finished_utc": iso_utc(now_ep - 30),
                }, sf)

            # Current unarchived PROCESS_LOST for sess-b is the oldest event.
            with open(os.path.join(state_dir, "sess-b.json"), "w", encoding="utf-8") as sf:
                json.dump({
                    "session": "sess-b",
                    "run_id": "rid-b-cur-lost",
                    "attempt": 1,
                    "phase": "PROCESS_LOST",
                    "substep": "process_lost",
                    "allocated_gpu": "T4",
                    "started_utc": iso_utc(now_ep - 500),
                    "updated_utc": iso_utc(now_ep - 450),
                    "finished_utc": iso_utc(now_ep - 450),
                }, sf)

            mon = ColabMonitor(
                cli_dir=os.path.join(tmpdir, "cli"),
                colab_dir=os.path.join(tmpdir, "colab"),
                cache_path=os.path.join(tmpdir, "ccache.json"),
                ledger_path=os.path.join(tmpdir, "ledger.jsonl"),
                enable_cloud_probe=False,
                colab_run_state_dir=state_dir,
            )
            col = mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now_ep + 5, ps_override="")
            rids = [j["run_id"] for j in col["agent_jobs_all"]]
            self.assertEqual(rids, ["rid-a-new-ok", "rid-a-old-lost", "rid-b-cur-lost"])


if __name__ == "__main__":
    unittest.main()
