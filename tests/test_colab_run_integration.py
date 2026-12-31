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

    def test_round4_overflow_manifest_attribution_symlinks_cache_warm_and_mobile(self) -> None:
        from unittest import mock
        from agy_dashboard import colab_monitor as cm
        from agy_dashboard.collector import AgyTokenCollector
        from agy_dashboard.external_collectors import _colab_launches
        from agy_dashboard.mobile_gateway import MobileGateway

        # 1. MEDIUM-03: `_colab_launches` excludes `--alongside-run` before `--` (including across shell redirections)
        self.assertEqual(
            _colab_launches("exec_command", {"cmd": "colab-run run -s lab-gpu --alongside-run own1 -- python3 run.py"}),
            [],
        )
        self.assertEqual(
            _colab_launches("exec_command", {"cmd": "colab-run run --alongside-run=own1 -s lab-gpu -- python3 run.py"}),
            [],
        )
        self.assertEqual(
            _colab_launches("exec_command", {"cmd": "colab-run run -s lab-gpu > child.log --alongside-run own1 -- python3 run.py"}),
            [],
        )
        self.assertEqual(
            _colab_launches("exec_command", {"cmd": "colab-run run -s lab-gpu 2>/dev/null --alongside-run=own1 -- python3 run.py"}),
            [],
        )
        self.assertEqual(
            _colab_launches("exec_command", {"cmd": "colab-run run -s lab-gpu 2>&1 --alongside-run own1 -- python3 run.py"}),
            [],
        )
        self.assertEqual(
            _colab_launches("exec_command", {"cmd": "colab-run run -s lab-gpu 2>&1 --task-name 'ablation (B)' --alongside-run own1 -- python3 run.py"}),
            [],
        )
        self.assertEqual(
            _colab_launches("exec_command", {"cmd": "colab-run run -s lab-gpu --task-name=\"a;b|c(d)\" --alongside-run=own1 -- python3 run.py"}),
            [],
        )
        self.assertEqual(
            _colab_launches("exec_command", {"cmd": "colab-run run -s lab-gpu -- python3 run.py --alongside-run own1"}),
            ["lab-gpu"],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            now = int(time.time())
            session = "r4-gpu"

            # AGY native task-*.log with Parallel run banner must not emit ownership signal
            par_task_log = root / "task-par.log"
            par_task_log.write_text(
                f"[15:00:00] [colab-run:{session}] Parallel run: /tmp/out -> gdrive:proj/out\n"
                f"[15:00:02] [colab-run:{session}] Parallel VM pid: 4242 log: /content/parallel_x.log\n",
                encoding="utf-8",
            )
            mon = ColabMonitor(
                cli_dir=str(root / "cli"),
                colab_dir=tmpdir,
                cache_path=str(root / "cache.json"),
                ledger_path=str(root / "ledger.jsonl"),
                enable_cloud_probe=False,
                colab_run_state_dir=str(root / "state"),
            )
            st_par = par_task_log.stat()
            parsed_par_log = mon._parse_single_task_log(str(par_task_log), st_par.st_size, int(st_par.st_mtime))
            self.assertIsNotNone(parsed_par_log)
            self.assertFalse(parsed_par_log["is_ownership_signal"])

            # Setup live T4 VM and owner state
            (root / "sessions.json").write_text(
                json.dumps({session: dict(name=session, endpoint="gpu-r4", accelerator="T4", variant="GPU")})
            )
            state = root / "state"
            index = state / "parallel" / session
            index.mkdir(parents=True)

            # MEDIUM-04: Intermediate directory symlink for owner AND child must be rejected; FIFO must not block
            real_secret_dir = root / "real_secret"
            real_secret_dir.mkdir()
            mid_link = root / "mid_link"
            os.symlink(real_secret_dir, mid_link)
            owner_via_link = mid_link / "owner_out"
            owner_via_link.mkdir()
            (owner_via_link / "progress.json").write_text(json.dumps({"step": 777, "tag": "leaked"}))
            self.assertEqual(cm._owner_local_progress(str(owner_via_link)), {})

            fifo_dir = root / "fifo_holder"
            fifo_dir.mkdir()
            fifo_p = fifo_dir / "progress.json"
            os.mkfifo(str(fifo_p))
            self.assertEqual(cm._read_task_json(fifo_p), (None, 0))

            owner_out = root / "owner_clean"
            owner_out.mkdir()
            (owner_out / "progress.json").write_text(json.dumps({"step": 50, "tag": "owner-ok"}))
            (state / f"{session}.json").write_text(
                json.dumps(
                    dict(
                        session=session,
                        run_id="own-r4",
                        endpoint="gpu-r4",
                        phase="RUNNING",
                        pid=os.getpid(),
                        local_out=str(owner_out),
                        allocated_gpu="T4",
                        started_utc=datetime.fromtimestamp(now - 60, tz=timezone.utc).isoformat(),
                        updated_utc=datetime.fromtimestamp(now - 5, tz=timezone.utc).isoformat(),
                    )
                )
            )

            # HIGH-02: `interval: 1e308` & `started_epoch: 1e308` must never raise OverflowError
            c_huge = "01_huge_interval"
            c_huge_out = root / "exp_huge" / c_huge
            c_huge_out.mkdir(parents=True)
            ident_huge = dict(session=session, owner="own-r4", run_id=c_huge)
            (c_huge_out / "parallel_run.json").write_text(json.dumps(ident_huge))
            (c_huge_out / "progress.json").write_text(json.dumps({"step": 9}))
            (index / f"{c_huge}.json").write_text(
                json.dumps(dict(ident_huge, local_out=str(c_huge_out), interval=1e308, started_epoch=1e308, sync="drive"))
            )

            # MEDIUM-04: Child whose intermediate parent directory is a symlink must be rejected
            c_mid = "02_mid_symlink"
            c_mid_real = real_secret_dir / c_mid
            c_mid_real.mkdir()
            ident_mid = dict(session=session, owner="own-r4", run_id=c_mid)
            (c_mid_real / "parallel_run.json").write_text(json.dumps(ident_mid))
            (c_mid_real / "progress.json").write_text(json.dumps({"step": 88}))
            (index / f"{c_mid}.json").write_text(
                json.dumps(dict(ident_mid, local_out=str(mid_link / c_mid), started_epoch=now - 40))
            )

            # HIGH-03: Incomplete completion manifests (`exit_code: 0` without `session` / `missing_expected_files: false`)
            c_inc1 = "03_inc_no_sess"
            c_inc1_out = root / "exp_inc1" / c_inc1
            c_inc1_out.mkdir(parents=True)
            id_inc1 = dict(session=session, owner="own-r4", run_id=c_inc1)
            (c_inc1_out / "parallel_run.json").write_text(json.dumps(id_inc1))
            (c_inc1_out / f"_colab_run_manifest_{session}.json").write_text(json.dumps({"run_id": c_inc1, "exit_code": 0}))
            (index / f"{c_inc1}.json").write_text(
                json.dumps(dict(id_inc1, local_out=str(c_inc1_out), started_epoch=now - 35, sync="drive"))
            )

            c_inc2 = "04_inc_bool_mef"
            c_inc2_out = root / "exp_inc2" / c_inc2
            c_inc2_out.mkdir(parents=True)
            id_inc2 = dict(session=session, owner="own-r4", run_id=c_inc2)
            (c_inc2_out / "parallel_run.json").write_text(json.dumps(id_inc2))
            (c_inc2_out / f"_colab_run_manifest_{session}.json").write_text(
                json.dumps({"session": session, "run_id": c_inc2, "exit_code": 0, "missing_expected_files": False})
            )
            (index / f"{c_inc2}.json").write_text(
                json.dumps(dict(id_inc2, local_out=str(c_inc2_out), started_epoch=now - 30, sync="drive"))
            )

            c_ok = "05_valid_done"
            c_ok_out = root / "exp_ok" / c_ok
            c_ok_out.mkdir(parents=True)
            id_ok = dict(session=session, owner="own-r4", run_id=c_ok)
            (c_ok_out / "parallel_run.json").write_text(json.dumps(id_ok))
            (c_ok_out / f"_colab_run_manifest_{session}.json").write_text(
                json.dumps({"session": session, "run_id": c_ok, "exit_code": 0, "missing_expected_files": []})
            )
            (index / f"{c_ok}.json").write_text(
                json.dumps(dict(id_ok, local_out=str(c_ok_out), started_epoch=now - 20, sync="drive"))
            )

            # MEDIUM-03 attribution: owner thread launched owner run; child thread had empty launches after filtering
            ext_threads = {
                "codex": [
                    {"id": "cdx-owner", "title": "Owner Thread", "colab_launches": [(session, now - 60)], "workspace_path": ""},
                    {"id": "cdx-child", "title": "Child Thread", "colab_launches": [], "workspace_path": ""},
                ]
            }
            res1 = mon.collect(
                threads=[],
                find_root_fn=None,
                window_seconds=3600,
                now_sec=now,
                ps_override="",
                external_threads=ext_threads,
            )
            vm0 = res1["active_vms"][0]
            self.assertEqual(vm0["thread_id"], "cdx-owner")
            self.assertAlmostEqual(res1["ccu"]["by_provider"]["codex"]["burn_rate_hourly"], 1.32, places=2)
            t_map = {t["run_id"]: t["phase"] for t in vm0["tasks"]}
            self.assertNotIn(c_mid, t_map)
            self.assertEqual(t_map[c_huge], "running")
            self.assertEqual(t_map[c_inc1], "stale")
            self.assertEqual(t_map[c_inc2], "stale")
            self.assertEqual(t_map[c_ok], "done")

            # HIGH-02 through AgyTokenCollector.collect()
            (root / "cli").mkdir(exist_ok=True)
            full_col = AgyTokenCollector(
                cli_dir=str(root / "cli"),
                include_desktop=False,
                quota_cache_path=str(root / "qcache.json"),
                auth_spans_cache_path=str(root / "aspans.json"),
                colab_dir=tmpdir,
                colab_cache_path=str(root / "cache.json"),
                colab_ledger_path=str(root / "ledger.jsonl"),
                enable_colab_cloud=False,
                colab_run_state_dir=str(state),
                codex_dir=str(root / "empty_codex"),
                dsh_dir=str(root / "empty_dsh"),
                review_db_path=str(root / "rev.sqlite"),
                review_config_path=str(root / "rev.json"),
                review_hooks_json_path=str(root / "hooks.json"),
                enable_remote_control=False,
                enable_feishu_bridge=False,
                enable_away_mode=False,
                enable_quota_probe=False,
            )
            agg_payload = full_col.collect(window="5h")
            self.assertEqual(agg_payload["colab"]["fleet"]["slots_used"], 1)

            # MEDIUM-05: 509 valid indexes for one (session, owner) in dedicated session `cap509-gpu`
            # Cold enumerates <=256 entries, Hot enumerates 0 entries & 0 JSON reads, 1 changed re-reads 1 JSON
            cap_sess = "cap509-gpu"
            cap_state = root / "state_cap509"
            cap_idx_dir = cap_state / "parallel" / cap_sess
            cap_idx_dir.mkdir(parents=True)
            for idx_509 in range(509):
                cid_509 = f"w_{idx_509:04d}"
                cout_509 = root / "cap_outs" / cid_509
                cout_509.mkdir(parents=True)
                id_509 = {"session": cap_sess, "owner": "cap-own", "run_id": cid_509}
                (cout_509 / "parallel_run.json").write_text(json.dumps(id_509))
                (cout_509 / "progress.json").write_text(json.dumps({"step": idx_509}))
                (cap_idx_dir / f"{cid_509}.json").write_text(
                    json.dumps(dict(id_509, local_out=str(cout_509), started_epoch=now - 600 + idx_509, sync="drive"))
                )
            idx_cache_509: cm.OrderedDict = cm.OrderedDict()
            dir_cache_509: cm.OrderedDict = cm.OrderedDict()
            orig_scandir = os.scandir
            orig_read = cm._read_task_json
            enum_count = 0
            read_paths: list[str] = []

            class _CountingScanDir:
                def __init__(self, inner):
                    self._inner = inner

                def __enter__(self):
                    self._it = self._inner.__enter__()
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

                def __iter__(self):
                    return self

                def __next__(self):
                    nonlocal enum_count
                    val = next(self._it)
                    enum_count += 1
                    return val

            def _counting_scandir(p):
                return _CountingScanDir(orig_scandir(p))

            def _counting_read(p: Path):
                read_paths.append(str(p))
                return orig_read(p)

            with mock.patch("os.scandir", side_effect=_counting_scandir), mock.patch.object(
                cm, "_read_task_json", side_effect=_counting_read
            ):
                cold_509 = cm._parallel_tasks(
                    str(cap_state),
                    now,
                    known_owners={(cap_sess, "cap-own")},
                    index_cache=idx_cache_509,
                    dir_cache=dir_cache_509,
                )
                cold_enum = enum_count
                cold_idx_reads = sum(1 for p in read_paths if "/parallel/cap509-gpu/" in p)
                self.assertEqual(cold_enum, 509)
                self.assertEqual(cold_idx_reads, 256)
                self.assertEqual(len(cold_509[(cap_sess, "cap-own")]), 64)

                enum_count = 0
                read_paths.clear()
                hot_509 = cm._parallel_tasks(
                    str(cap_state),
                    now,
                    known_owners={(cap_sess, "cap-own")},
                    index_cache=idx_cache_509,
                    dir_cache=dir_cache_509,
                )
                self.assertEqual(enum_count, 0)
                # ZERO JSON reads across BOTH index files AND child-output files (`parallel_run.json` / `progress.json` / manifest)!
                self.assertEqual(len(read_paths), 0)
                self.assertEqual(len(hot_509[(cap_sess, "cap-own")]), 64)

                # Mutate one cached index file in place without changing directory entry set
                first_cached_idx = next(Path(k) for k in idx_cache_509.keys() if "/parallel/cap509-gpu/" in k)
                cur_obj = json.loads(first_cached_idx.read_text())
                cur_obj["sync"] = "local"
                first_cached_idx.write_text(json.dumps(cur_obj))
                os.utime(first_cached_idx, (now + 5, now + 5))
                enum_count = 0
                read_paths.clear()
                upd_509 = cm._parallel_tasks(
                    str(cap_state),
                    now,
                    known_owners={(cap_sess, "cap-own")},
                    index_cache=idx_cache_509,
                    dir_cache=dir_cache_509,
                )
                self.assertEqual(enum_count, 0)
                self.assertEqual(len(read_paths), 1)
                self.assertEqual(len(upd_509[(cap_sess, "cap-own")]), 64)

                # Sub-case A: Create an empty `future.json`, collect once, then atomically replace it with a valid running child!
                future_id = "future"
                (cap_idx_dir / f"{future_id}.json").write_text("")
                _ = cm._parallel_tasks(
                    str(cap_state),
                    now + 10,
                    known_owners={(cap_sess, "cap-own")},
                    index_cache=idx_cache_509,
                    dir_cache=dir_cache_509,
                )
                future_out = root / "cap_outs" / future_id
                future_out.mkdir(parents=True)
                future_ident = {"session": cap_sess, "owner": "cap-own", "run_id": future_id}
                (future_out / "parallel_run.json").write_text(json.dumps(future_ident))
                (future_out / "progress.json").write_text(json.dumps({"step": 7}))
                os.utime(future_out / "progress.json", (now + 15, now + 15))
                tmp_fut = cap_idx_dir / f"{future_id}.tmp"
                tmp_fut.write_text(
                    json.dumps(dict(future_ident, local_out=str(future_out), started_epoch=now + 15, sync="drive"))
                )
                os.utime(tmp_fut, (now + 15, now + 15))
                tmp_fut.replace(cap_idx_dir / f"{future_id}.json")
                after_fut = cm._parallel_tasks(
                    str(cap_state),
                    now + 16,
                    known_owners={(cap_sess, "cap-own")},
                    index_cache=idx_cache_509,
                    dir_cache=dir_cache_509,
                )
                fut_map = {t["run_id"]: (t["phase"], t["step"]) for t in after_fut[(cap_sess, "cap-own")]}
                self.assertEqual(fut_map.get(future_id), ("running", 7))
                read_paths.clear()
                after_fut_hot = cm._parallel_tasks(
                    str(cap_state),
                    now + 16,
                    known_owners={(cap_sess, "cap-own")},
                    index_cache=idx_cache_509,
                    dir_cache=dir_cache_509,
                )
                self.assertEqual(len(read_paths), 0)
                self.assertIn(future_id, [t["run_id"] for t in after_fut_hot[(cap_sess, "cap-own")]])

                # Sub-case B: 4,500 historical indexes + 1 newly published running child beyond entry 4,096
                for extra_i in range(509, 4500):
                    eid = f"w_{extra_i:04d}"
                    (cap_idx_dir / f"{eid}.json").write_text(
                        json.dumps({"session": cap_sess, "owner": "old-own", "run_id": eid})
                    )
                _ = cm._parallel_tasks(
                    str(cap_state),
                    now + 18,
                    known_owners={(cap_sess, "cap-own")},
                    index_cache=idx_cache_509,
                    dir_cache=dir_cache_509,
                )
                fresh_id = "zz_fresh_child"
                fresh_out = root / "cap_outs" / fresh_id
                fresh_out.mkdir(parents=True)
                fresh_ident = {"session": cap_sess, "owner": "cap-own", "run_id": fresh_id}
                (fresh_out / "parallel_run.json").write_text(json.dumps(fresh_ident))
                (fresh_out / "progress.json").write_text(json.dumps({"step": 7}))
                os.utime(fresh_out / "progress.json", (now + 20, now + 20))
                tmp_fresh = cap_idx_dir / f"{fresh_id}.tmp"
                tmp_fresh.write_text(
                    json.dumps(dict(fresh_ident, local_out=str(fresh_out), started_epoch=now + 20, sync="drive"))
                )
                os.utime(tmp_fresh, (now + 20, now + 20))
                tmp_fresh.replace(cap_idx_dir / f"{fresh_id}.json")

                read_paths.clear()
                inc_4501 = cm._parallel_tasks(
                    str(cap_state),
                    now + 25,
                    known_owners={(cap_sess, "cap-own")},
                    index_cache=idx_cache_509,
                    dir_cache=dir_cache_509,
                )
                self.assertIn(fresh_id, [t["run_id"] for t in inc_4501[(cap_sess, "cap-own")]])
                read_paths.clear()
                hot_4501 = cm._parallel_tasks(
                    str(cap_state),
                    now + 25,
                    known_owners={(cap_sess, "cap-own")},
                    index_cache=idx_cache_509,
                    dir_cache=dir_cache_509,
                )
                self.assertEqual(len(read_paths), 0)
                self.assertIn(fresh_id, [t["run_id"] for t in hot_4501[(cap_sess, "cap-own")]])
                fresh_cold_4501 = cm._parallel_tasks(str(cap_state), now + 25, known_owners={(cap_sess, "cap-own")})
                self.assertIn(fresh_id, [t["run_id"] for t in fresh_cold_4501[(cap_sess, "cap-own")]])

                # Also verify `_MAX_PARALLEL_DIR_SCAN` ceiling strictly bounds total `os.scandir` entries on empty flood
                empty_state = root / "state_empty_flood"
                empty_dir = empty_state / "parallel" / "flood-gpu"
                empty_dir.mkdir(parents=True)
                for emp_i in range(200):
                    (empty_dir / f"emp_{emp_i:04d}.json").write_text("")
                enum_count = 0
                with mock.patch.object(cm, "_MAX_PARALLEL_DIR_SCAN", 128):
                    _ = cm._parallel_tasks(str(empty_state), now, known_owners={("flood-gpu", "own")})
                self.assertEqual(enum_count, 128)

                # Sub-case A2 (>64 / 257 empty placeholders populated IN-PLACE without changing parent dir timestamps):
                inplace_state = root / "state_inplace_257"
                inplace_sess = "inplace-gpu"
                inplace_idx_dir = inplace_state / "parallel" / inplace_sess
                inplace_idx_dir.mkdir(parents=True)
                for emp_j in range(256):
                    (inplace_idx_dir / f"emp_{emp_j:04d}.json").write_text("")
                fut257_id = "zz_future_257"
                fut257_idx = inplace_idx_dir / f"{fut257_id}.json"
                fut257_idx.write_text("")
                fut257_out = root / "inplace_outs" / fut257_id
                fut257_out.mkdir(parents=True)
                fut257_ident = {"session": inplace_sess, "owner": "inp-own", "run_id": fut257_id}
                (fut257_out / "parallel_run.json").write_text(json.dumps(fut257_ident))
                (fut257_out / "progress.json").write_text(json.dumps({"step": 7}))
                os.utime(fut257_out / "progress.json", (now + 10, now + 10))
                (inplace_state / f"{inplace_sess}.json").write_text(
                    json.dumps(
                        {
                            "session": inplace_sess,
                            "run_id": "inp-own",
                            "endpoint": "ep-inp",
                            "phase": "RUNNING",
                            "vm_released": False,
                            "allocated_gpu": "T4",
                            "started_epoch": now - 30,
                            "updated_epoch": now,
                            "updated_utc": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                )
                (root / "inplace_sessions.json").write_text(
                    json.dumps({inplace_sess: {"name": inplace_sess, "endpoint": "ep-inp", "accelerator": "T4", "variant": "GPU"}})
                )
                inp_mon = ColabMonitor(
                    cli_dir=str(root / "inp_cli"),
                    colab_dir=str(root / "inp_colab"),
                    cache_path=str(root / "inp_cache.json"),
                    ledger_path=str(root / "inp_ledger.jsonl"),
                    enable_cloud_probe=False,
                    colab_run_state_dir=str(inplace_state),
                )
                (root / "inp_colab").mkdir(parents=True, exist_ok=True)
                (root / "inp_colab" / "sessions.json").write_text(
                    json.dumps({inplace_sess: {"name": inplace_sess, "endpoint": "ep-inp", "accelerator": "T4", "variant": "GPU"}})
                )
                snap_emp_init = inp_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 10, ps_override="")
                self.assertEqual(snap_emp_init["active_vms"][0].get("tasks", []), [])
                self.assertEqual(snap_emp_init["agent_jobs_all"][0].get("tasks", []), [])

                dir_st_before = os.lstat(inplace_idx_dir)
                with open(fut257_idx, "w", encoding="utf-8") as f_ip:
                    f_ip.write(json.dumps(dict(fut257_ident, local_out=str(fut257_out), started_epoch=now + 10, sync="drive")))
                os.utime(inplace_idx_dir, ns=(dir_st_before.st_atime_ns, dir_st_before.st_mtime_ns))

                snap_emp_pop = inp_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 12, ps_override="")
                for holder_tasks in (snap_emp_pop["agent_jobs_all"][0]["tasks"], snap_emp_pop["active_vms"][0]["tasks"]):
                    t_map = {t["run_id"]: (t["phase"], t["step"]) for t in holder_tasks}
                    self.assertEqual(t_map.get(fut257_id), ("running", 7))

                enum_count = 0
                read_paths.clear()
                snap_emp_hot1 = inp_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 12, ps_override="")
                snap_emp_hot2 = inp_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 12, ps_override="")
                self.assertEqual(enum_count, 0)
                self.assertEqual(len(read_paths), 0)
                for snap_h in (snap_emp_hot1, snap_emp_hot2):
                    for holder_tasks in (snap_h["agent_jobs_all"][0]["tasks"], snap_h["active_vms"][0]["tasks"]):
                        t_map = {t["run_id"]: (t["phase"], t["step"]) for t in holder_tasks}
                        self.assertEqual(t_map.get(fut257_id), ("running", 7))

                # Sub-case C2 (Multi-session + multi-owner: 10 sessions x 3 owners/session = 30 owners w/ owner progress.json
                # + 2,560 complete children = 10,270 JSON files; verify 0 unfiltered directory enumerations and 0 JSON reads
                # across both Hot passes even when `_MAX_PARALLEL_JSON_CACHE` is tightened to exact child working set `10,240`,
                # plus automatic session discovery `known_owners=None` achieving 0 unfiltered Hot directory enumerations):
                ms_state = root / "state_multisess_10"
                ms_state.mkdir(parents=True)
                ms_hist_lines: list[str] = []
                for s_idx in range(10):
                    s_nm = f"ms-gpu-{s_idx:02d}"
                    owners_for_sess = [f"ms-own-{s_idx:02d}-{o_k}" for o_k in range(3)]
                    for o_k, o_id in enumerate(owners_for_sess):
                        o_out = root / "ms_owner_outs" / s_nm / o_id
                        o_out.mkdir(parents=True)
                        (o_out / "progress.json").write_text(json.dumps({"step": 100 + o_k, "tag": f"owner-{o_k}"}))
                        os.utime(o_out / "progress.json", (now - 350, now - 350))
                        ms_hist_lines.append(
                            json.dumps(
                                {
                                    "session": s_nm,
                                    "run_id": o_id,
                                    "local_out": str(o_out),
                                    "phase": "COMPLETED",
                                    "exit_code": 0,
                                    "vm_released": True,
                                    "allocated_gpu": "T4",
                                    "started_epoch": now - 600 + o_k * 10,
                                    "updated_epoch": now - 300 + o_k * 10,
                                    "finished_epoch": now - 300 + o_k * 10,
                                }
                            )
                        )
                    s_pdir = ms_state / "parallel" / s_nm
                    s_pdir.mkdir(parents=True)
                    for c_i in range(256):
                        cid = f"c_{c_i:03d}"
                        o_id = owners_for_sess[c_i % 3]
                        cout = root / "ms_outs" / s_nm / cid
                        cout.mkdir(parents=True)
                        cident = {"session": s_nm, "owner": o_id, "run_id": cid}
                        (cout / "parallel_run.json").write_text(json.dumps(cident))
                        (cout / "progress.json").write_text(json.dumps({"step": c_i}))
                        (cout / f"_colab_run_manifest_{s_nm}.json").write_text(
                            json.dumps({"session": s_nm, "run_id": cid, "exit_code": 0, "missing_expected_files": []})
                        )
                        (s_pdir / f"{cid}.json").write_text(
                            json.dumps(dict(cident, local_out=str(cout), started_epoch=now - 500 + c_i, sync="drive"))
                        )
                (ms_state / "runs_history.jsonl").write_text("\n".join(ms_hist_lines) + "\n")
                ms_mon = ColabMonitor(
                    cli_dir=str(root / "ms_cli"),
                    colab_dir=str(root / "ms_colab"),
                    cache_path=str(root / "ms_cache.json"),
                    ledger_path=str(root / "ms_ledger.jsonl"),
                    enable_cloud_probe=False,
                    colab_run_state_dir=str(ms_state),
                )
                with mock.patch.object(cm, "_MAX_PARALLEL_JSON_CACHE", 10 * 256 * 4):
                    read_paths.clear()
                    enum_count = 0
                    ms_cold = ms_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
                    self.assertEqual(len(ms_cold["agent_jobs_all"]), 30)
                    self.assertEqual(len(read_paths), 10 * 256 * 4 + 30)
                    read_paths.clear()
                    enum_count = 0
                    ms_hot1 = ms_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
                    ms_hot2 = ms_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
                    self.assertEqual(enum_count, 0)
                    self.assertEqual(len(read_paths), 0)
                    self.assertEqual(len(ms_hot1["agent_jobs_all"]), 30)
                    self.assertEqual(len(ms_hot2["agent_jobs_all"]), 30)

                # Automatic session discovery (`known_owners=None`) also yields 0 unfiltered directory scans & 0 reads on Hot passes
                auto_ic: cm.OrderedDict = cm.OrderedDict()
                auto_dc: cm.OrderedDict = cm.OrderedDict()
                _ = cm._parallel_tasks(str(ms_state), now, known_owners=None, index_cache=auto_ic, dir_cache=auto_dc)
                read_paths.clear()
                enum_count = 0
                auto_h1 = cm._parallel_tasks(str(ms_state), now, known_owners=None, index_cache=auto_ic, dir_cache=auto_dc)
                auto_h2 = cm._parallel_tasks(str(ms_state), now, known_owners=None, index_cache=auto_ic, dir_cache=auto_dc)
                self.assertEqual(enum_count, 0)
                self.assertEqual(len(read_paths), 0)
                self.assertEqual(len(auto_h1), 30)
                self.assertEqual(len(auto_h2), 30)

            # Sub-case C3 (Whole-collector Hot zero-scandir & zero-JSON-decoder guarantee across 130 session stores,
            # active recent task logs, runner-log JSON hints, and live dynamic updates):
            wc_root = root / "whole_collector"
            wc_cli = wc_root / "cli"
            wc_colab = wc_root / "colab"
            wc_state = wc_root / "state"
            wc_colab.mkdir(parents=True)
            (wc_colab / "history").mkdir(parents=True)
            (wc_cli / "presence").mkdir(parents=True)
            wc_state.mkdir(parents=True)
            wc_sess = "wc-gpu-00"
            wc_owner = "wc-own-00"
            (wc_colab / "sessions.json").write_text(
                json.dumps({wc_sess: {"name": wc_sess, "endpoint": "ep-wc-00", "accelerator": "T4", "variant": "GPU"}})
            )
            # 129 additional scratch session-store files -> 130 total stores (crossing the 128/129 LRU boundary)
            for st_i in range(129):
                cid_i = f"10000000-0000-4000-8000-{st_i:012d}"
                scr_d = wc_cli / "brain" / cid_i / "scratch"
                scr_d.mkdir(parents=True)
                (scr_d / "colab_sessions.json").write_text(
                    json.dumps(
                        {
                            f"aux-{st_i}": {
                                "name": f"aux-{st_i}",
                                "endpoint": f"ep-aux-{st_i}",
                                "accelerator": "T4",
                                "variant": "GPU",
                            }
                        }
                    )
                )
            # Active conversation with a recent (<12h) task log
            act_cid = "20000000-0000-4000-8000-000000000001"
            act_tdir = wc_cli / "brain" / act_cid / ".system_generated" / "tasks"
            act_tdir.mkdir(parents=True)
            act_tlog = act_tdir / "task_live.log"
            act_tlog.write_text(f"[colab-run:{wc_sess}] [COLAB-RUN-HB] {{\"stage\": \"running\"}}\n")
            os.utime(act_tlog, (now - 5, now - 5))

            # Owner runner log containing JSON stage & step hints
            wc_rlog = wc_root / "colab_run_wc.log"
            wc_rlog.write_text('[COLAB-RUN-STAGE] {"stage":"training"}\n{"step":88}\n')
            os.utime(wc_rlog, (now - 2, now - 2))
            wc_owner_out = wc_root / "owner_out"
            wc_owner_out.mkdir(parents=True)
            (wc_state / f"{wc_sess}.json").write_text(
                json.dumps(
                    {
                        "session": wc_sess,
                        "run_id": wc_owner,
                        "endpoint": "ep-wc-00",
                        "phase": "RUNNING",
                        "vm_released": False,
                        "allocated_gpu": "T4",
                        "local_out": str(wc_owner_out),
                        "log_file": str(wc_rlog),
                        "started_epoch": now - 60,
                        "updated_epoch": now - 2,
                        "updated_utc": datetime.now(timezone.utc).isoformat(),
                    }
                )
            )
            wc_pdir = wc_state / "parallel" / wc_sess
            wc_pdir.mkdir(parents=True)
            wc_c1_out = wc_root / "children" / "c_01"
            wc_c1_out.mkdir(parents=True)
            wc_c1_id = {"session": wc_sess, "owner": wc_owner, "run_id": "c_01"}
            (wc_c1_out / "parallel_run.json").write_text(json.dumps(wc_c1_id))
            (wc_c1_out / "progress.json").write_text(json.dumps({"step": 7}))
            os.utime(wc_c1_out / "progress.json", (now - 2, now - 2))
            (wc_pdir / "c_01.json").write_text(
                json.dumps(dict(wc_c1_id, local_out=str(wc_c1_out), started_epoch=now - 20, sync="drive"))
            )

            wc_mon = ColabMonitor(
                cli_dir=str(wc_cli),
                colab_dir=str(wc_colab),
                cache_path=str(wc_root / "wc_cache.json"),
                ledger_path=str(wc_root / "wc_ledger.jsonl"),
                enable_cloud_probe=False,
                colab_run_state_dir=str(wc_state),
            )
            scandir_invocations = 0
            decode_invocations = 0
            real_scandir = os.scandir
            real_decode = json._default_decoder.decode

            def _track_scandir_calls(*a, **kw):
                nonlocal scandir_invocations
                scandir_invocations += 1
                return real_scandir(*a, **kw)

            def _track_decode_calls(s, *a, **kw):
                nonlocal decode_invocations
                decode_invocations += 1
                return real_decode(s, *a, **kw)

            with mock.patch("os.scandir", side_effect=_track_scandir_calls), mock.patch.object(
                json._default_decoder, "decode", side_effect=_track_decode_calls
            ):
                wc_cold = wc_mon.collect(
                    threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="", active_cids={act_cid}
                )
                wc_job_cold = next(j for j in wc_cold["agent_jobs_all"] if j["session"] == wc_sess)
                self.assertEqual(
                    [(t["run_id"], t["step"]) for t in wc_job_cold["tasks"]],
                    [(wc_owner, 88), ("c_01", 7)],
                )
                self.assertGreater(scandir_invocations, 0)
                self.assertGreater(decode_invocations, 0)

                # Unchanged Hot & Repeated Hot passes: literal 0 os.scandir calls and 0 JSON decoder calls
                scandir_invocations = 0
                decode_invocations = 0
                wc_hot1 = wc_mon.collect(
                    threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 1, ps_override="", active_cids={act_cid}
                )
                wc_hot2 = wc_mon.collect(
                    threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 2, ps_override="", active_cids={act_cid}
                )
                self.assertEqual(scandir_invocations, 0)
                self.assertEqual(decode_invocations, 0)
                for wc_h in (wc_hot1, wc_hot2):
                    wc_j = next(j for j in wc_h["agent_jobs_all"] if j["session"] == wc_sess)
                    self.assertEqual([(t["run_id"], t["step"]) for t in wc_j["tasks"]], [(wc_owner, 88), ("c_01", 7)])

                # Appended runner log, changed child progress, and newly created task become visible immediately
                with open(wc_rlog, "a", encoding="utf-8") as f_rl:
                    f_rl.write('{"step":99}\n')
                os.utime(wc_rlog, (now + 3, now + 3))
                (wc_c1_out / "progress.json").write_text(json.dumps({"step": 12}))
                os.utime(wc_c1_out / "progress.json", (now + 3, now + 3))
                wc_c2_out = wc_root / "children" / "c_02"
                wc_c2_out.mkdir(parents=True)
                wc_c2_id = {"session": wc_sess, "owner": wc_owner, "run_id": "c_02"}
                (wc_c2_out / "parallel_run.json").write_text(json.dumps(wc_c2_id))
                (wc_c2_out / "progress.json").write_text(json.dumps({"step": 4}))
                os.utime(wc_c2_out / "progress.json", (now + 3, now + 3))
                (wc_pdir / "c_02.json").write_text(
                    json.dumps(dict(wc_c2_id, local_out=str(wc_c2_out), started_epoch=now + 3, sync="drive"))
                )
                wc_upd = wc_mon.collect(
                    threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 4, ps_override="", active_cids={act_cid}
                )
                wc_job_upd = next(j for j in wc_upd["agent_jobs_all"] if j["session"] == wc_sess)
                self.assertEqual(
                    [(t["run_id"], t["step"]) for t in wc_job_upd["tasks"]],
                    [(wc_owner, 99), ("c_01", 12), ("c_02", 4)],
                )
                # Subsequent unchanged Hot pass returns to 0 scans and 0 JSON decodes
                scandir_invocations = 0
                decode_invocations = 0
                _ = wc_mon.collect(
                    threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 5, ps_override="", active_cids={act_cid}
                )
                self.assertEqual(scandir_invocations, 0)
                self.assertEqual(decode_invocations, 0)

                # Sub-case C4:
                # (1) 1,025 shared-log run IDs (with & without explicit run_id headers) -> 0 Hot decodes & 0 evictions
                for with_hdr in (True, False):
                    rl_sub = wc_root / f"shared_rlog_{'hdr' if with_hdr else 'nohdr'}"
                    rl_sub.mkdir(parents=True)
                    rl_state = rl_sub / "state"
                    rl_state.mkdir(parents=True)
                    shared_log = rl_sub / "colab_run_shared.log"
                    if with_hdr:
                        shared_log.write_text(
                            "=== colab-run session=sh-gpu run_id=rid-1024 ===\n"
                            '[COLAB-RUN-STAGE] {"stage":"training"}\n{"step":77}\n'
                        )
                    else:
                        shared_log.write_text('[COLAB-RUN-STAGE] {"stage":"training"}\n{"step":77}\n')
                    os.utime(shared_log, (now, now))
                    rl_hist_rows = [
                        json.dumps(
                            {
                                "session": "sh-gpu",
                                "run_id": f"rid-{r_i:04d}",
                                "log_file": str(shared_log),
                                "phase": "COMPLETED",
                                "exit_code": 0,
                                "vm_released": True,
                                "allocated_gpu": "T4",
                                "started_epoch": now - 4000 + r_i,
                                "updated_epoch": now - 2000 + r_i,
                                "finished_epoch": now - 2000 + r_i,
                            }
                        )
                        for r_i in range(1025)
                    ]
                    (rl_state / "runs_history.jsonl").write_text("\n".join(rl_hist_rows) + "\n")
                    rl_mon = ColabMonitor(
                        cli_dir=str(rl_sub / "cli"),
                        colab_dir=str(rl_sub / "colab"),
                        cache_path=str(rl_sub / "cache.json"),
                        ledger_path=str(rl_sub / "ledger.jsonl"),
                        enable_cloud_probe=False,
                        colab_run_state_dir=str(rl_state),
                    )
                    _ = rl_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
                    scandir_invocations = 0
                    decode_invocations = 0
                    _ = rl_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 1, ps_override="")
                    _ = rl_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 2, ps_override="")
                    self.assertEqual(scandir_invocations, 0)
                    self.assertEqual(decode_invocations, 0)

                # (2) Session-store capacity without default `sessions.json`: missing default store & empty brain dirs
                #     do not consume valid store slots; all N valid scratch stores are returned with 0 Hot decodes
                st_sub = wc_root / "stores_no_default"
                st_cli = st_sub / "cli"
                st_colab = st_sub / "colab"
                st_colab.mkdir(parents=True)  # NO default sessions.json!
                (st_cli / "brain" / "00000000-0000-4000-8000-000000000000" / "notes").mkdir(parents=True)
                for s_k in range(64):
                    sc_dir = st_cli / "brain" / f"30000000-0000-4000-8000-{s_k:012d}" / "scratch"
                    sc_dir.mkdir(parents=True)
                    (sc_dir / "colab_sessions.json").write_text(
                        json.dumps({f"nd-{s_k}": {"name": f"nd-{s_k}", "endpoint": f"ep-nd-{s_k}", "accelerator": "T4", "variant": "GPU"}})
                    )
                st_mon = ColabMonitor(
                    cli_dir=str(st_cli),
                    colab_dir=str(st_colab),
                    cache_path=str(st_sub / "cache.json"),
                    ledger_path=str(st_sub / "ledger.jsonl"),
                    enable_cloud_probe=False,
                    colab_run_state_dir=str(st_sub / "state"),
                )
                with mock.patch.object(cm, "_MAX_SESSION_STORES", 64):
                    by_ep_nd, _ = st_mon._load_local_session_stores([])
                    self.assertEqual(len(by_ep_nd), 64)
                    self.assertIn("ep-nd-63", by_ep_nd)
                    scandir_invocations = 0
                    decode_invocations = 0
                    by_ep_nd_h1, _ = st_mon._load_local_session_stores([])
                    by_ep_nd_h2, _ = st_mon._load_local_session_stores([])
                    self.assertEqual(len(by_ep_nd_h1), 64)
                    self.assertEqual(len(by_ep_nd_h2), 64)
                    self.assertEqual(scandir_invocations, 0)
                    self.assertEqual(decode_invocations, 0)

                # Physical file-alias deduplication by `(st_dev, st_ino)` across hard links, symbolic links,
                # macOS `/var` <-> `/private/var` `--config` aliases (with production `ps` header), direct
                # `OrderedDict.popitem` instrumentation, exact endpoint-set equality, and late-alias `brain_cid`
                # ownership backfill across exact capacity, overflow, AND >65,536 unrelated directory entries:
                store0_path = st_cli / "brain" / f"30000000-0000-4000-8000-{0:012d}" / "scratch" / "colab_sessions.json"
                hl_dir = st_cli / "brain" / "11111111-0000-4000-8000-000000000001" / "scratch"
                sl_dir = st_cli / "brain" / "11111111-0000-4000-8000-000000000002" / "scratch"
                hl_dir.mkdir(parents=True)
                sl_dir.mkdir(parents=True)
                os.link(store0_path, hl_dir / "colab_hardlink.json")
                os.symlink(store0_path, sl_dir / "colab_symlink.json")
                store0_real = os.path.realpath(str(store0_path))
                if store0_real.startswith("/private/var/"):
                    var_alias = "/var/" + store0_real[len("/private/var/") :]
                else:
                    var_alias = str(store0_path)
                ps_alias_line = f"  PID  PPID     ELAPSED COMMAND\n99991     1       01:23 colab --config {var_alias} sessions\n"

                evict_invocations = 0
                base_od = cm.OrderedDict

                class _TrackedOrderedDict(base_od):
                    def popitem(self, last=True):
                        nonlocal evict_invocations
                        evict_invocations += 1
                        return super().popitem(last=last)

                # Sanity-verify direct `OrderedDict.popitem` interception catches popitem + reinsert
                _probe_od = _TrackedOrderedDict([("a", 1)])
                _ = _probe_od.popitem(last=False)
                self.assertEqual(evict_invocations, 1)
                evict_invocations = 0

                expected_nd_eps = {f"ep-nd-{s_k}" for s_k in range(64)}
                with mock.patch.object(cm, "OrderedDict", _TrackedOrderedDict), mock.patch.object(
                    cm, "_MAX_SESSION_STORES", 64
                ):
                    alias_mon = ColabMonitor(
                        cli_dir=str(st_cli),
                        colab_dir=str(st_colab),
                        cache_path=str(st_sub / "alias_cache.json"),
                        ledger_path=str(st_sub / "alias_ledger.jsonl"),
                        enable_cloud_probe=False,
                        colab_run_state_dir=str(st_sub / "state"),
                    )
                    parsed_ps = alias_mon._scan_host_processes(ps_override=ps_alias_line)
                    self.assertIn(var_alias, parsed_ps["config_paths"])

                    alias_cold = alias_mon.collect(
                        threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override=ps_alias_line
                    )
                    self.assertEqual({v["endpoint"] for v in alias_cold["active_vms"]}, expected_nd_eps)
                    scandir_invocations = 0
                    decode_invocations = 0
                    evict_invocations = 0
                    alias_h1 = alias_mon.collect(
                        threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 1, ps_override=ps_alias_line
                    )
                    alias_h2 = alias_mon.collect(
                        threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 2, ps_override=ps_alias_line
                    )
                    self.assertEqual({v["endpoint"] for v in alias_h1["active_vms"]}, expected_nd_eps)
                    self.assertEqual({v["endpoint"] for v in alias_h2["active_vms"]}, expected_nd_eps)
                    self.assertEqual(scandir_invocations, 0)
                    self.assertEqual(decode_invocations, 0)
                    self.assertEqual(evict_invocations, 0)

                    # Late-alias `brain_cid` backfill at exact capacity (64) AND overflow (66 > 64), across BOTH
                    # external `--config` symlink AND default `sessions.json` hard link, even when >65,536 unrelated
                    # `.txt` entries precede the ownership-bearing alias at raw enumeration position >= 65,537:
                    bf_sub = wc_root / "late_backfill"
                    bf_cli = bf_sub / "cli"
                    true_cid = "99999999-0000-4000-8000-000000000999"
                    decoy_cid = "11111111-0000-4000-8000-000000000111"
                    for bf_k in range(65):
                        bf_d = bf_cli / "brain" / f"40000000-0000-4000-8000-{bf_k:012d}" / "scratch"
                        bf_d.mkdir(parents=True)
                        (bf_d / "colab_sessions.json").write_text(
                            json.dumps({f"fill-{bf_k}": {"name": f"fill-{bf_k}", "endpoint": f"ep-fill-{bf_k}", "accelerator": "T4", "variant": "GPU"}})
                        )
                    late_scr = bf_cli / "brain" / true_cid / "scratch"
                    late_scr.mkdir(parents=True)
                    # Create 75,000 unrelated `.txt` entries and select a `colab_late_alias_<k>.json` name whose
                    # physical filesystem hash/enumeration order sits at raw `os.scandir` position >= 65,537
                    late_scr_str = str(late_scr)
                    creat_flags = os.O_CREAT | os.O_WRONLY
                    for noise_i in range(75000):
                        os.close(os.open(os.path.join(late_scr_str, f"noise_{noise_i:05d}.txt"), creat_flags, 0o600))
                    chosen_alias_name = ""
                    for probe_k in range(256):
                        cand_nm = f"colab_late_alias_{probe_k:03d}.json"
                        cand_p = os.path.join(late_scr_str, cand_nm)
                        os.close(os.open(cand_p, creat_flags, 0o600))
                        with real_scandir(late_scr_str) as probe_it:
                            pos_k = next(
                                idx_e for idx_e, d_e in enumerate(probe_it, start=1) if d_e.name == cand_nm
                            )
                        os.unlink(cand_p)
                        if pos_k >= 65537:
                            chosen_alias_name = cand_nm
                            break
                    self.assertTrue(chosen_alias_name, "Failed to locate physical directory slot >= 65,537")

                    bf_threads = [
                        {
                            "id": true_cid,
                            "title": "unrelated-research-chat",
                            "provider": "vertex",
                            "first_active_epoch": now - 600,
                            "last_active_epoch": now,
                        },
                        {
                            "id": decoy_cid,
                            "title": "target-gpu",
                            "provider": "aistudio",
                            "first_active_epoch": now - 600,
                            "last_active_epoch": now,
                        },
                    ]
                    for alias_kind in ("config_symlink", "default_hardlink"):
                        ak_colab = bf_sub / f"colab_{alias_kind}"
                        ak_colab.mkdir(parents=True, exist_ok=True)
                        alias_leaf = late_scr / chosen_alias_name
                        if alias_leaf.exists() or alias_leaf.is_symlink():
                            alias_leaf.unlink()
                        if alias_kind == "config_symlink":
                            ext_cfg = bf_sub / "ext_colab_cfg.json"
                            ext_cfg.write_text(
                                json.dumps({"target-gpu": {"name": "target-gpu", "endpoint": "ep-target", "accelerator": "T4", "variant": "GPU"}})
                            )
                            os.symlink(ext_cfg, alias_leaf)
                            ps_bf = f"  PID  PPID     ELAPSED COMMAND\n99992     1       02:10 colab --config {ext_cfg} sessions\n"
                        else:
                            def_store = ak_colab / "sessions.json"
                            def_store.write_text(
                                json.dumps({"target-gpu": {"name": "target-gpu", "endpoint": "ep-target", "accelerator": "T4", "variant": "GPU"}})
                            )
                            os.link(def_store, alias_leaf)
                            ps_bf = "  PID  PPID     ELAPSED COMMAND\n"

                        with real_scandir(late_scr_str) as chk_it:
                            raw_pos = next(
                                idx_e
                                for idx_e, d_e in enumerate(chk_it, start=1)
                                if d_e.name == chosen_alias_name
                            )
                        self.assertGreaterEqual(raw_pos, 65537)

                        for cap_test in (64, 66):
                            with mock.patch.object(cm, "_MAX_SESSION_STORES", cap_test):
                                bf_mon = ColabMonitor(
                                    cli_dir=str(bf_cli),
                                    colab_dir=str(ak_colab),
                                    cache_path=str(bf_sub / f"c_{alias_kind}_{cap_test}.json"),
                                    ledger_path=str(bf_sub / f"l_{alias_kind}_{cap_test}.jsonl"),
                                    enable_cloud_probe=False,
                                    colab_run_state_dir=str(bf_sub / "state"),
                                )
                                if alias_kind == "config_symlink":
                                    self.assertIn(str(ext_cfg), bf_mon._scan_host_processes(ps_override=ps_bf)["config_paths"])
                                expected_bf_eps = {"ep-target"} | {f"ep-fill-{k}" for k in range(cap_test - 1)}
                                bf_cold = bf_mon.collect(
                                    threads=bf_threads, find_root_fn=None, window_seconds=0, now_sec=now, ps_override=ps_bf
                                )
                                self.assertEqual({v["endpoint"] for v in bf_cold["active_vms"]}, expected_bf_eps)
                                target_vm = next(v for v in bf_cold["active_vms"] if v["endpoint"] == "ep-target")
                                self.assertEqual(target_vm["thread_id"], true_cid)
                                self.assertEqual(target_vm["thread_provider"], "vertex")
                                self.assertEqual(bf_cold["ccu"]["by_provider"]["vertex"]["burn_rate_hourly"], 1.32)
                                self.assertEqual(bf_cold["ccu"]["by_provider"]["aistudio"]["burn_rate_hourly"], 0.0)
                                scandir_invocations = 0
                                decode_invocations = 0
                                evict_invocations = 0
                                bf_h1 = bf_mon.collect(
                                    threads=bf_threads, find_root_fn=None, window_seconds=0, now_sec=now + 1, ps_override=ps_bf
                                )
                                bf_h2 = bf_mon.collect(
                                    threads=bf_threads, find_root_fn=None, window_seconds=0, now_sec=now + 2, ps_override=ps_bf
                                )
                                self.assertEqual(scandir_invocations, 0)
                                self.assertEqual(decode_invocations, 0)
                                self.assertEqual(evict_invocations, 0)
                                for bf_h in (bf_h1, bf_h2):
                                    self.assertEqual({v["endpoint"] for v in bf_h["active_vms"]}, expected_bf_eps)
                                    t_vm = next(v for v in bf_h["active_vms"] if v["endpoint"] == "ep-target")
                                    self.assertEqual(t_vm["thread_id"], true_cid)
                                    self.assertEqual(t_vm["thread_provider"], "vertex")
                                    self.assertEqual(bf_h["ccu"]["by_provider"]["vertex"]["burn_rate_hourly"], 1.32)
                                    self.assertEqual(bf_h["ccu"]["by_provider"]["aistudio"]["burn_rate_hourly"], 0.0)

                # (3) Same-size, same-mtime atomic inode replacement of both history/*.jsonl and runs_history.jsonl
                hi_sub = wc_root / "hist_inode"
                hi_colab = hi_sub / "colab"
                hi_hist_dir = hi_colab / "history"
                hi_state = hi_sub / "state"
                hi_hist_dir.mkdir(parents=True)
                hi_state.mkdir(parents=True)
                hi_hfile = hi_hist_dir / "h-gpu.jsonl"
                hi_rfile = hi_state / "runs_history.jsonl"
                hi_ts_1 = datetime.fromtimestamp(now - 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                hi_ts_2 = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                h_line_1 = json.dumps({"timestamp": hi_ts_1, "event_type": "session_created", "endpoint": "gpu-1", "accelerator": "T4", "variant": "GPU"}) + "\n"
                h_line_2 = json.dumps({"timestamp": hi_ts_2, "event_type": "session_created", "endpoint": "gpu-2", "accelerator": "T4", "variant": "GPU"}) + "\n"
                self.assertEqual(len(h_line_1), len(h_line_2))
                r_line_1 = json.dumps({"session": "h-gpu", "run_id": "past-1", "phase": "COMPLETED", "exit_code": 0, "vm_released": True, "allocated_gpu": "T4", "started_epoch": now - 3600, "updated_epoch": now - 1800, "finished_epoch": now - 1800}) + "\n"
                r_line_2 = json.dumps({"session": "h-gpu", "run_id": "past-2", "phase": "COMPLETED", "exit_code": 0, "vm_released": True, "allocated_gpu": "T4", "started_epoch": now - 3600, "updated_epoch": now - 1800, "finished_epoch": now - 1800}) + "\n"
                self.assertEqual(len(r_line_1), len(r_line_2))
                hi_hfile.write_text(h_line_1)
                hi_rfile.write_text(r_line_1)
                (hi_colab / "sessions.json").write_text(
                    json.dumps({"h-gpu": {"name": "h-gpu", "endpoint": "gpu-1", "accelerator": "T4", "variant": "GPU"}})
                )
                hi_mon = ColabMonitor(
                    cli_dir=str(hi_sub / "cli"),
                    colab_dir=str(hi_colab),
                    cache_path=str(hi_sub / "cache.json"),
                    ledger_path=str(hi_sub / "ledger.jsonl"),
                    enable_cloud_probe=False,
                    colab_run_state_dir=str(hi_state),
                )
                hi_before = hi_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
                self.assertEqual(hi_before["active_vms"][0]["uptime_sec"], 3600)
                self.assertEqual([j["run_id"] for j in hi_before["agent_jobs_all"]], ["", "past-1"])

                hst_orig = os.lstat(hi_hfile)
                rst_orig = os.lstat(hi_rfile)
                hi_htmp = hi_hist_dir / "h-gpu.tmp"
                hi_htmp.write_text(h_line_2)
                os.utime(hi_htmp, ns=(hst_orig.st_atime_ns, hst_orig.st_mtime_ns))
                hi_htmp.replace(hi_hfile)
                hi_rtmp = hi_state / "runs_history.tmp"
                hi_rtmp.write_text(r_line_2)
                os.utime(hi_rtmp, ns=(rst_orig.st_atime_ns, rst_orig.st_mtime_ns))
                hi_rtmp.replace(hi_rfile)
                (hi_colab / "sessions.json").write_text(
                    json.dumps({"h-gpu": {"name": "h-gpu", "endpoint": "gpu-2", "accelerator": "T4", "variant": "GPU"}})
                )

                hi_after = hi_mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
                hi_fresh = ColabMonitor(
                    cli_dir=str(hi_sub / "cli"),
                    colab_dir=str(hi_colab),
                    cache_path=str(hi_sub / "cache2.json"),
                    ledger_path=str(hi_sub / "ledger2.jsonl"),
                    enable_cloud_probe=False,
                    colab_run_state_dir=str(hi_state),
                ).collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
                self.assertEqual(hi_after["active_vms"][0]["endpoint"], "gpu-2")
                self.assertEqual(hi_after["active_vms"][0]["uptime_sec"], hi_fresh["active_vms"][0]["uptime_sec"])
                self.assertEqual(hi_after["active_vms"][0]["est_ccu_burned"], hi_fresh["active_vms"][0]["est_ccu_burned"])
                self.assertEqual([j["run_id"] for j in hi_after["agent_jobs_all"]], ["", "past-2"])
                self.assertEqual([j["run_id"] for j in hi_after["agent_jobs_all"]], [j["run_id"] for j in hi_fresh["agent_jobs_all"]])

            # MEDIUM-06: `SUCCEEDED_HELD_WARM` without `endpoint` matches `vm_by_name` (1 lifecycle row + VM tasks preserved)
            (state / f"{session}.json").write_text(
                json.dumps(
                    dict(
                        session=session,
                        run_id="own-r4",
                        endpoint="",
                        phase="SUCCEEDED_HELD_WARM",
                        vm_released=False,
                        local_out=str(owner_out),
                        allocated_gpu="T4",
                        started_epoch=now - 60,
                        updated_epoch=now - 2,
                        updated_utc=datetime.now(timezone.utc).isoformat(),
                    )
                )
            )
            warm_snap = mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
            self.assertEqual(len(warm_snap["agent_jobs_all"]), 1)
            warm_tasks_by_id = {t["run_id"]: t["phase"] for t in warm_snap["active_vms"][0]["tasks"]}
            self.assertEqual(warm_tasks_by_id[c_huge], "running")

            # HIGH-03 after owner release: incomplete manifests become `lost` (never `done`), valid manifest stays `done`
            (root / "sessions.json").write_text("{}")
            (state / f"{session}.json").write_text(
                json.dumps(
                    dict(
                        session=session,
                        run_id="own-r4",
                        phase="COMPLETED",
                        exit_code=0,
                        vm_released=True,
                        local_out=str(owner_out),
                        allocated_gpu="T4",
                        started_epoch=now - 60,
                        updated_epoch=now,
                        finished_epoch=now,
                        updated_utc=datetime.now(timezone.utc).isoformat(),
                    )
                )
            )
            rel_snap = mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now + 2, ps_override="")
            rel_map = {t["run_id"]: t["phase"] for t in rel_snap["agent_jobs_all"][0]["tasks"]}
            self.assertEqual(rel_map[c_inc1], "lost")
            self.assertEqual(rel_map[c_inc2], "lost")
            self.assertEqual(rel_map[c_ok], "done")

            # LOW-03: Alternate `source_dir` state root attaches parallel children from that alternate directory
            alt_state = root / "alt_state"
            (alt_state / "parallel" / "alt-gpu").mkdir(parents=True)
            alt_child = "alt_c1"
            alt_out = root / "alt_exp" / alt_child
            alt_out.mkdir(parents=True)
            alt_id = dict(session="alt-gpu", owner="alt-own", run_id=alt_child)
            (alt_out / "parallel_run.json").write_text(json.dumps(alt_id))
            (alt_out / "progress.json").write_text(json.dumps({"step": 11}))
            (alt_state / "parallel" / "alt-gpu" / f"{alt_child}.json").write_text(
                json.dumps(dict(alt_id, local_out=str(alt_out), started_epoch=now - 15, sync="drive"))
            )
            (alt_state / "runs_history.jsonl").write_text(
                json.dumps(
                    dict(
                        session="alt-gpu",
                        run_id="alt-own",
                        phase="RUNNING",
                        allocated_gpu="T4",
                        started_epoch=now - 30,
                        updated_epoch=now - 3,
                    )
                )
                + "\n"
            )
            with mock.patch.object(
                mon,
                "_scan_colab_run_states",
                return_value={
                    "alt-gpu": mon._normalize_colab_run_record(
                        {"session": "alt-gpu", "run_id": "alt-own", "phase": "RUNNING", "allocated_gpu": "T4", "started_epoch": now - 30, "updated_epoch": now - 3},
                        default_session="alt-gpu",
                        source_dir=str(alt_state),
                        fallback_mtime=now - 3,
                        is_latest_for_session=True,
                    )
                },
            ):
                (root / "sessions.json").write_text(
                    json.dumps({"alt-gpu": dict(name="alt-gpu", endpoint="ep-alt", accelerator="T4", variant="GPU")})
                )
                alt_snap = mon.collect(threads=[], find_root_fn=None, window_seconds=0, now_sec=now, ps_override="")
                self.assertEqual([t["run_id"] for t in alt_snap["active_vms"][0]["tasks"]], ["alt-own", alt_child])

            # LOW-02: Mobile truncation preserves trailing warning tasks and emits truncation metadata
            many_tasks = [{"role": "owner", "run_id": "own", "name": "owner", "phase": "running", "step": 1, "sync": "drive", "updated_epoch": now}]
            for i in range(1, 35):
                many_tasks.append({"role": "parallel", "run_id": f"p{i}", "name": f"p{i}", "phase": "running", "step": i, "sync": "drive", "updated_epoch": now})
            many_tasks.append({"role": "parallel", "run_id": "p35_fail", "name": "tail-fail", "phase": "failed", "step": 35, "sync": "error", "updated_epoch": now})
            compacted = MobileGateway._compact_colab_payload(
                {"active_vms": [{"name": "g1", "tasks": many_tasks}], "agent_jobs": [{"session": "g1", "tasks": many_tasks}]},
                jobs_limit=10,
            )
            for holder in (compacted["active_vms"][0], compacted["agent_jobs"][0]):
                self.assertEqual(len(holder["tasks"]), 32)
                self.assertEqual(holder["tasks_total_count"], 36)
                self.assertTrue(holder["tasks_truncated"])
                self.assertEqual(holder["tasks_warn_count"], 1)
                self.assertIn("p35_fail", [t["run_id"] for t in holder["tasks"]])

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
