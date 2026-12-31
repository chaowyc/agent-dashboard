"""Unit & integration tests for Wave 1-3 reliability, concurrency & latency optimizations."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import gzip
from http.server import ThreadingHTTPServer
import io
import json
import os
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

from agy_dashboard.colab_monitor import ColabCloudFetcher, ColabMonitor
from agy_dashboard.collector import AgyTokenCollector
from agy_dashboard.conversation_review import ConversationReviewStore
from agy_dashboard.external_collectors import CodexCollector, DeepSeekCollector, _colab_launches
from agy_dashboard.mobile_auth import MobileAuthManager
from agy_dashboard.mobile_gateway import MobileGateway
from agy_dashboard.server import _EventBus, create_handler
from agy_dashboard.terminal_bridge import TerminalBridge
from agy_dashboard.utils.cacheutil import MISSING, lru_get, lru_set
from agy_dashboard.utils.procutil import run_cmd_pg
from agy_dashboard.ws_server import MobileWebSocketClient, MobileWebSocketHub, OP_BINARY, OP_TEXT, read_ws_frame


def _encode_client_ws_frame(opcode: int, payload: bytes, mask: bytes | None = None) -> bytes:
    mask_key = mask if (mask is not None and len(mask) == 4) else b"\x12\x34\x56\x78"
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
    hdr.extend(mask_key)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return bytes(hdr) + masked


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
        colab_dir=os.path.join(tmpdir, "colab_empty"),
        colab_cache_path=os.path.join(tmpdir, "colab_cache.json"),
        colab_ledger_path=os.path.join(tmpdir, "colab_ledger.json"),
        enable_colab_cloud=False,
        colab_run_state_dir=os.path.join(tmpdir, "colab_run_empty"),
        codex_dir=os.path.join(tmpdir, "codex_empty"),
        dsh_dir=os.path.join(tmpdir, "dsh_empty"),
        review_hooks_json_path=empty_hooks,
    )


def _write_jsonl(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


class OptimizationsTestCase(unittest.TestCase):
    def test_only_direct_colab_launch_commands_are_owner_evidence(self) -> None:
        command = "set -euo pipefail\ncd '/work/my repo' && nohup ~/.local/bin/colab-run run --session=lab-gpu -- train"
        self.assertEqual(_colab_launches("bash", json.dumps({"command": command})), ["lab-gpu"])
        self.assertEqual(_colab_launches("multi_tool_use.parallel", {"tool_uses": [
            {"recipient_name": "functions.exec_command", "parameters": {"cmd": command}}
        ]}), ["lab-gpu"])
        for ignored in ("colab-run status -s lab-gpu", "echo 'colab-run run -s lab-gpu'", "colab-run run -- train -s lab-gpu",
                        "cat <<EOF\ncolab-run run -s lab-gpu\nEOF", "colab-run run -s $SESSION"):
            with self.subTest(command=ignored):
                self.assertEqual(_colab_launches("exec_command", {"cmd": ignored}), [])

    def test_ws_block_unmask_sizes_and_client_abort_timeout(self) -> None:
        # Test lengths 0, 1, 3, 7, 126, 4096 + leading zero bytes after unmask
        mask = b"\x00\xab\xcd\xef"
        for sz in (0, 1, 3, 7, 126, 4096):
            raw = b"\x00\x00" + os.urandom(sz) if sz >= 2 else (b"\x00" * sz)
            frame = _encode_client_ws_frame(OP_TEXT if sz < 100 else OP_BINARY, raw, mask=mask)
            s_srv, s_cli = socket.socketpair()
            try:
                def sender() -> None:
                    s_cli.sendall(frame)

                th = threading.Thread(target=sender, daemon=True)
                th.start()
                fin, op, out = read_ws_frame(s_srv)
                th.join(timeout=2.0)
                self.assertTrue(fin)
                self.assertEqual(op, OP_TEXT if sz < 100 else OP_BINARY)
                self.assertEqual(out, raw)
            finally:
                s_srv.close()
                s_cli.close()

        # MobileWebSocketClient sets 15s timeout on blocking sockets & abort() unblocks safely
        s_a, s_b = socket.socketpair()
        try:
            self.assertIsNone(s_a.gettimeout())
            cli = MobileWebSocketClient(1, s_a, "127.0.0.1", max_queue_size=8)
            self.assertTrue(cli.send_json({"type": "hello"}))
            self.assertEqual(s_a.gettimeout(), 15.0)
            cli.abort()
            self.assertTrue(cli.closed)
        finally:
            try:
                s_a.close()
            except OSError:
                pass
            try:
                s_b.close()
            except OSError:
                pass

    def test_run_cmd_pg_kills_child_process_group_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pid_file = os.path.join(td, "child.pid")
            parent_code = (
                "import subprocess, sys; "
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                "open(sys.argv[1], 'w').write(str(p.pid)); "
                "p.wait()"
            )
            t0 = time.monotonic()
            rc, out, err = run_cmd_pg(
                [sys.executable, "-c", parent_code, pid_file],
                timeout=0.45,
                timeout_label="bg test",
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 124)
            self.assertEqual(out, "")
            self.assertIn("bg test", err)
            self.assertLess(elapsed, 3.0)
            self.assertTrue(os.path.isfile(pid_file), "parent did not spawn child in time")
            with open(pid_file, "r", encoding="utf-8") as f:
                cpid = int((f.read() or "0").strip() or 0)
            self.assertGreater(cpid, 0)

            def _is_alive_non_zombie(pid: int) -> bool:
                try:
                    os.kill(pid, 0)
                except OSError:
                    return False
                # In Linux containers without --init, killed orphans become State Z (zombie) until PID 1 reaps
                proc_status = f"/proc/{pid}/status"
                if os.path.isfile(proc_status):
                    try:
                        with open(proc_status, "r", encoding="utf-8", errors="replace") as sf:
                            for line in sf:
                                if line.startswith("State:") and "\tZ" in line or " Z " in line:
                                    return False
                    except OSError:
                        return False
                return True

            alive = True
            for _ in range(25):
                if not _is_alive_non_zombie(cpid):
                    alive = False
                    break
                time.sleep(0.02)
            self.assertFalse(alive, f"child pid {cpid} survived run_cmd_pg timeout")

    def test_lru_cache_eviction_and_mru_promotion(self) -> None:
        cache: OrderedDict[str, int] = OrderedDict()
        self.assertIs(lru_get(cache, "missing"), MISSING)
        lru_set(cache, "a", 1, 2)
        lru_set(cache, "b", 2, 2)
        self.assertEqual(lru_get(cache, "a"), 1)  # promotes "a" to MRU
        lru_set(cache, "c", 3, 2)  # evicts "b"
        self.assertIs(lru_get(cache, "b"), MISSING)
        self.assertEqual(lru_get(cache, "a"), 1)
        self.assertEqual(lru_get(cache, "c"), 3)

    def test_isolated_collector_uses_review_data_quota_cache_and_bounded_lru(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            c = _make_isolated_collector(td)
            try:
                self.assertEqual(
                    os.path.abspath(str(c.quota_fetcher.cache_file or "")),
                    os.path.abspath(os.path.join(c.cli_dir, ".review_data", "quota_cache.json")),
                )
                self.assertIsInstance(c._transcript_cache, OrderedDict)
                c._transcript_cache.clear()
            finally:
                c.review_store.close()

    def test_review_store_reuses_connection_across_request_threads(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = ConversationReviewStore(db_path=os.path.join(tmpdir, "review.db"))
            try:
                with mock.patch.object(store, "_connect", wraps=store._connect) as connect:
                    for _ in range(12):
                        with ThreadPoolExecutor(max_workers=1) as executor:
                            counts = executor.submit(store.get_quick_counts).result()
                            self.assertEqual(counts["total_sessions"], 0)
                    self.assertEqual(connect.call_count, 0)
                    store.close()
                    self.assertEqual(store.get_quick_counts()["total_sessions"], 0)
                    self.assertEqual(connect.call_count, 1)
            finally:
                store.close()

    def test_review_store_fts5_trigram_fallback_migration_and_diff_upsert(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "reviews.db")
            # Seed a legacy DB WITHOUT review_sessions_fts to verify init backfill
            legacy = sqlite3.connect(db_path)
            legacy.executescript(
                """
                CREATE TABLE review_sessions (
                    session_id TEXT PRIMARY KEY,
                    root_session_id TEXT NOT NULL DEFAULT '',
                    is_subagent INTEGER NOT NULL DEFAULT 0,
                    agent_name TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    cwd TEXT NOT NULL DEFAULT '',
                    cwd_short TEXT NOT NULL DEFAULT '',
                    surface TEXT NOT NULL DEFAULT 'cli',
                    provider TEXT NOT NULL DEFAULT 'subscription',
                    models_json TEXT NOT NULL DEFAULT '[]',
                    primary_model TEXT NOT NULL DEFAULT '',
                    started_at INTEGER NOT NULL DEFAULT 0,
                    last_active_at INTEGER NOT NULL DEFAULT 0,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    in_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_tokens INTEGER NOT NULL DEFAULT 0,
                    out_tokens INTEGER NOT NULL DEFAULT 0,
                    gross_tokens INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'Completed',
                    termination_reason TEXT NOT NULL DEFAULT '',
                    is_terminal_open INTEGER NOT NULL DEFAULT 0,
                    subagent_count INTEGER NOT NULL DEFAULT 0,
                    hook_synced INTEGER NOT NULL DEFAULT 0,
                    last_hook_at INTEGER NOT NULL DEFAULT 0,
                    session_summary_json TEXT NOT NULL DEFAULT '{}',
                    search_text TEXT NOT NULL DEFAULT '',
                    transcript_path TEXT NOT NULL DEFAULT '',
                    transcript_mtime_ns INTEGER NOT NULL DEFAULT 0,
                    transcript_size INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE review_turns (
                    session_id TEXT NOT NULL,
                    turn_index INTEGER NOT NULL,
                    start_step_index INTEGER NOT NULL DEFAULT 0,
                    end_step_index INTEGER NOT NULL DEFAULT 0,
                    started_at INTEGER NOT NULL DEFAULT 0,
                    ended_at INTEGER NOT NULL DEFAULT 0,
                    model TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'Completed',
                    termination_reason TEXT NOT NULL DEFAULT '',
                    in_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_tokens INTEGER NOT NULL DEFAULT 0,
                    out_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    intent TEXT NOT NULL DEFAULT '',
                    actions_json TEXT NOT NULL DEFAULT '{}',
                    outcome TEXT NOT NULL DEFAULT '',
                    conclusion TEXT NOT NULL DEFAULT '',
                    mode_b_summary TEXT NOT NULL DEFAULT '',
                    mode_b_tags_json TEXT NOT NULL DEFAULT '[]',
                    mode_b_model TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'transcript',
                    PRIMARY KEY (session_id, turn_index)
                );
                """
            )
            legacy.execute(
                """
                INSERT INTO review_sessions (session_id, root_session_id, title, search_text, transcript_path, last_active_at)
                VALUES ('legacy-1', 'legacy-1', 'Legacy Session', 'legacy session collector.py 分页 优化分析', '/tmp/legacy.jsonl', 1000)
                """
            )
            legacy.commit()
            legacy.close()

            store = ConversationReviewStore(
                db_path=db_path,
                config_path=os.path.join(td, "review_cfg.json"),
                hooks_json_path=os.path.join(td, "hooks.json"),
            )
            try:
                store.set_hook_endpoint("0.0.0.0", 8799)
                self.assertEqual(store._hook_status(0)["endpoint"], "http://127.0.0.1:8799/api/review/hook")
                self.assertEqual(store.get_transcript_path("legacy-1"), "/tmp/legacy.jsonl")
                self.assertEqual(store.get_transcript_paths(["legacy-1", "missing"]), {"legacy-1": "/tmp/legacy.jsonl"})

                # Verify FTS5 trigram queries (ASCII >=3 chars, CJK >=3 chars) + <3 char LIKE fallback
                res_ascii = store.query_sessions(query="collector.py", now_epoch=2000)
                self.assertEqual([s["session_id"] for s in res_ascii["sessions"]], ["legacy-1"])
                res_cjk4 = store.query_sessions(query="优化分析", now_epoch=2000)
                self.assertEqual([s["session_id"] for s in res_cjk4["sessions"]], ["legacy-1"])
                res_cjk2 = store.query_sessions(query="分页", now_epoch=2000)
                self.assertEqual([s["session_id"] for s in res_cjk2["sessions"]], ["legacy-1"])
                res_mix = store.query_sessions(query="collector.py 分页", now_epoch=2000)
                self.assertEqual([s["session_id"] for s in res_mix["sessions"]], ["legacy-1"])

                # Ingest via hook + Mode B + row-level diff upsert preserving mode_b & deleting stale turns
                tp = os.path.join(td, "sess1.jsonl")
                _write_jsonl(
                    tp,
                    [
                        {"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-05T10:00:00Z", "content": "重构 server.py"},
                        {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-12-05T10:00:05Z", "model": "gemini-3-pro", "content": "完成第一轮"},
                        {"type": "USER_INPUT", "step_index": 2, "created_at": "2026-12-05T10:01:00Z", "content": "继续完善分页逻辑"},
                        {"type": "PLANNER_RESPONSE", "step_index": 3, "created_at": "2026-12-05T10:01:10Z", "model": "gemini-3-pro", "content": "完成第二轮"},
                    ],
                )
                hook_res = store.ingest_hook(
                    {"conversationId": "sess-1", "transcriptPath": tp, "cwd": td, "terminationReason": "NO_TOOL_CALL"},
                    now_epoch=2100,
                )
                self.assertTrue(hook_res["ok"])
                self.assertEqual(hook_res["turn_count"], 2)

                b_res = store.run_mode_b_for_session(
                    "sess-1",
                    llm_call_fn=lambda inp, cfg: {"summary": "新增异步事件总线优化", "tags": ["SSE", "Perf"], "model": "test-llm"},
                )
                self.assertTrue(b_res["ok"])
                # FTS5 updated by run_mode_b_for_session
                res_b = store.query_sessions(query="异步事件总线", now_epoch=2200)
                self.assertEqual([s["session_id"] for s in res_b["sessions"]], ["sess-1"])

                # Sync turns=[turn 1] -> turn 2 mode_b preserved on turn 2? Turn 2 deleted; wait: test preserving turn 2 if kept while turn 3 stale is removed
                # Put mode_b_summary on turn 1 via direct update or run again, wait run_mode_b writes last turn (turn 2).
                # Re-sync with 3 turns first, mark turn 2's mode_b, then shrink to 2 turns so turn 3 is deleted and turn 2 keeps mode_b.
                with store._db_lock:
                    conn = store._conn()
                    conn.execute(
                        "UPDATE review_turns SET mode_b_summary = 'keep-turn1', mode_b_model = 'm1' WHERE session_id = ? AND turn_index = 1",
                        ("sess-1",),
                    )
                    conn.commit()
                # Rewrite transcript with only 1 turn so turn 2 becomes stale & is deleted while turn 1 keeps mode_b_summary
                _write_jsonl(
                    tp,
                    [
                        {"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-05T10:00:00Z", "content": "重构 server.py"},
                        {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-12-05T10:00:05Z", "model": "gemini-3-pro", "content": "完成第一轮更新"},
                    ],
                )
                store.sync_from_snapshot(
                    sessions_meta=[{"session_id": "sess-1", "root_session_id": "sess-1", "transcript_path": tp, "cwd": td, "last_active_at": 2300}],
                    now_sec=2300,
                )
                detail = store.get_session_detail("sess-1")
                self.assertIsNotNone(detail)
                assert detail is not None
                self.assertEqual(len(detail["turns"]), 1)
                self.assertEqual(detail["turns"][0]["mode_b_summary"], "keep-turn1")
                self.assertEqual(detail["turns"][0]["mode_b_model"], "m1")
            finally:
                store.close()

    def test_sse_events_gzip_etag_and_event_bus_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            static_dir = os.path.join(td, "static")
            os.makedirs(static_dir, exist_ok=True)
            big_js = os.path.join(static_dir, "big.js")
            with open(big_js, "w", encoding="utf-8") as f:
                f.write("console.log('agy');\n" * 120)

            collector = _make_isolated_collector(td)
            auth_mgr = MobileAuthManager(config_path=os.path.join(td, "mg.json"))
            bus = _EventBus()
            stop_ev = threading.Event()
            meta = {"bind_host": "127.0.0.1", "port": 0, "event_bus": bus, "stop_event": stop_ev}
            try:
                with mock.patch("agy_dashboard.server.STATIC_DIR", static_dir):
                    handler_cls = create_handler(
                        collector,
                        auth_manager=auth_mgr,
                        server_meta=meta,
                        event_bus=bus,
                    )
                    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
                    port = srv.server_address[1]
                    meta["port"] = port
                    t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
                    t_srv.start()
                    try:
                        # 1. Static gzip + ETag + 304
                        req1 = urllib.request.Request(
                            f"http://127.0.0.1:{port}/big.js",
                            headers={"Accept-Encoding": "gzip"},
                        )
                        with urllib.request.urlopen(req1, timeout=5) as r1:
                            self.assertEqual(r1.status, 200)
                            self.assertEqual(r1.headers.get("Content-Encoding"), "gzip")
                            etag = r1.headers.get("ETag")
                            self.assertTrue(etag)
                            plain = gzip.decompress(r1.read()).decode("utf-8")
                            self.assertIn("console.log('agy')", plain)

                        req2 = urllib.request.Request(
                            f"http://127.0.0.1:{port}/big.js",
                            headers={"If-None-Match": str(etag)},
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx304:
                            urllib.request.urlopen(req2, timeout=5)
                        self.assertEqual(ctx304.exception.code, 304)

                        # 2. SSE ?once=1 handshake
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/events?once=1", timeout=5) as r_sse:
                            self.assertEqual(r_sse.status, 200)
                            self.assertIn("text/event-stream", str(r_sse.headers.get("Content-Type")))
                            body_once = r_sse.read().decode("utf-8")
                            self.assertIn("event: connected", body_once)

                        # 3. Live SSE stream receives review.hook event published via POST /api/review/hook
                        received: list[str] = []
                        conn_ready = threading.Event()

                        def read_sse() -> None:
                            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/events", timeout=5) as stream:
                                conn_ready.set()
                                while len("".join(received)) < 400:
                                    line = stream.readline().decode("utf-8", errors="replace")
                                    if not line:
                                        break
                                    received.append(line)
                                    if "review.hook" in "".join(received) and "sess-sse-1" in "".join(received):
                                        break

                        t_cli = threading.Thread(target=read_sse, daemon=True)
                        t_cli.start()
                        self.assertTrue(conn_ready.wait(timeout=3.0))
                        # Ensure subscription is registered before POST
                        time.sleep(0.05)

                        hook_req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/review/hook",
                            data=json.dumps({"conversationId": "sess-sse-1", "cwd": td}).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urllib.request.urlopen(hook_req, timeout=5) as r_hook:
                            self.assertEqual(r_hook.status, 200)

                        t_cli.join(timeout=3.0)
                        joined = "".join(received)
                        self.assertIn("event: connected", joined)
                        self.assertIn("event: review.hook", joined)
                        self.assertIn("sess-sse-1", joined)
                    finally:
                        stop_ev.set()
                        bus.close_all()
                        srv.shutdown()
                        srv.server_close()
            finally:
                collector.review_store.close()

    def test_mobile_gateway_handle_cache_fast_resolve_and_sync_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            collector = _make_isolated_collector(td)
            try:
                cid1 = "aaaaaaaa-1111-2222-3333-444444444444"
                cid2 = "bbbbbbbb-1111-2222-3333-555555555555"
                tp1 = os.path.join(td, "custom_db_tp.jsonl")
                _write_jsonl(tp1, [{"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-05T10:00:00Z", "content": "hello"}])
                collector.review_store.ingest_hook(
                    {"conversationId": cid1, "transcriptPath": tp1, "cwd": td},
                    now_epoch=3000,
                )
                collector._review_last_sync_at = time.time()

                # collect_reviews min_sync_age_sec skips _sync_agy_for_review when fresh
                with mock.patch.object(collector, "_sync_agy_for_review") as m_sync, \
                     mock.patch.object(collector, "poll_pending_approvals", return_value=[]):
                    collector.collect_reviews(force_sync=True, min_sync_age_sec=10.0)
                    m_sync.assert_not_called()
                    collector._review_last_sync_at = time.time() - 20.0
                    collector.collect_reviews(force_sync=True, min_sync_age_sec=5.0)
                    m_sync.assert_called_once()

                tail_calls = {"count": 0}
                fail_first = {"flag": False}

                def fake_tail(uid: str, ml: int) -> tuple[bool, str]:
                    tail_calls["count"] += 1
                    if fail_first["flag"] and tail_calls["count"] == 2:
                        return False, "stale uid"
                    return True, "Ready\n> "

                reg_p = os.path.join(td, "reg.json")
                with open(reg_p, "w", encoding="utf-8") as f:
                    json.dump({"key_to_id": {"iterm:U-1": 1}, "cid_to_key": {cid1: "iterm:U-1"}}, f)

                bridge = TerminalBridge(
                    enable_probe=True,
                    registry_path=reg_p,
                    run_cmd_fn=lambda argv, to: (0, "", ""),
                    procs_fn=lambda: [
                        {"pid": 101, "ppid": 1, "tty": "/dev/ttys001", "etime": "01:00", "stat": "S+", "command": "agy", "cwd": td, "conversation_id": cid1},
                    ],
                    tmux_panes_fn=lambda: [],
                    iterm_sessions_fn=lambda: ([{"unique_id": "U-1", "tty": "/dev/ttys001", "name": "s1"}], "U-1"),
                    iterm_tails_fn=lambda uids, ml: {u: "> " for u in uids},
                    iterm_tail_fn=fake_tail,
                )
                gw = MobileGateway(collector=collector, ws_hub=MobileWebSocketHub(), terminal_bridge=bridge, enable_probe=True)

                # _resolve_transcript_paths_batch falls back to review_store.get_transcript_paths
                batch_paths = gw._resolve_transcript_paths_batch([cid1, cid2])
                self.assertIn(cid1, batch_paths)
                self.assertEqual(batch_paths[cid1][0], tp1)
                self.assertNotIn(cid2, batch_paths)

                # Fast resolve avoids _build_session_views on exact UUID
                with mock.patch.object(gw, "_build_session_views", side_effect=AssertionError("should use fast path")):
                    snap1 = gw.get_terminal_snapshot(cid1)
                    self.assertTrue(snap1["ok"])
                    # Second call hits _handle_cache without calling _resolve_target
                    with mock.patch.object(gw, "_resolve_target", side_effect=AssertionError("should hit handle cache")):
                        snap2 = gw.get_terminal_snapshot(cid1)
                        self.assertTrue(snap2["ok"])

                # Stale handle cached -> fetch_tail fails -> invalidates & retries _resolve_target -> succeeds
                stale_item = dict(gw._resolve_target(cid1, fetch_tails=False, include_git=False) or {})
                stale_item["terminal"] = dict(stale_item.get("terminal") or {})
                stale_item["terminal"]["iterm_session_id"] = "U-STALE"
                gw._put_cached_target([cid1], stale_item)

                seen_uids: list[str] = []

                def retry_tail(uid: str, ml: int) -> tuple[bool, str]:
                    seen_uids.append(uid)
                    if uid == "U-STALE":
                        return False, "stale uid"
                    return True, "Recovered\n> "

                gw.terminal_bridge._iterm_tail_fn = retry_tail
                snap3 = gw.get_terminal_snapshot(cid1)
                self.assertTrue(snap3["ok"])
                self.assertEqual(seen_uids, ["U-STALE", "U-1"])
                self.assertIsNone(gw._get_cached_target("U-STALE"))

                gw._invalidate_handle_cache(cid1)
                self.assertIsNone(gw._get_cached_target(cid1))
            finally:
                collector.review_store.close()

    def test_terminal_bridge_live_structures_ttl_and_singleflight(self) -> None:
        calls = {"ps": 0, "tmux": 0, "iterm": 0}

        def slow_ps(*, run_cmd_fn=None) -> list[dict]:
            calls["ps"] += 1
            time.sleep(0.05)
            return [{"pid": 1, "ppid": 1, "tty": "/dev/ttys001", "etime": "00:10", "stat": "S", "command": "agy", "cwd": "/tmp", "conversation_id": ""}]

        def slow_tmux(*, run_cmd_fn=None) -> list[dict]:
            calls["tmux"] += 1
            return []

        def slow_iterm(*, run_cmd_fn=None):
            calls["iterm"] += 1
            return [], ""

        bridge = TerminalBridge(enable_probe=True, registry_path="")
        with mock.patch("agy_dashboard.terminal_bridge.discover_agy_processes", side_effect=slow_ps), \
             mock.patch("agy_dashboard.terminal_bridge.list_tmux_panes", side_effect=slow_tmux), \
             mock.patch("agy_dashboard.terminal_bridge.list_iterm_sessions", side_effect=slow_iterm):
            results: list[int] = []
            threads = [
                threading.Thread(target=lambda: results.append(len(bridge._get_live_structures()[0])))
                for _ in range(4)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=3.0)
            self.assertEqual(results, [1, 1, 1, 1])
            self.assertEqual(calls["ps"], 1)
            # Immediate subsequent call hits 0.8s TTL cache
            p2, _, _, _ = bridge._get_live_structures()
            self.assertEqual(len(p2), 1)
            self.assertEqual(calls["ps"], 1)

    def test_colab_ledger_compaction_and_probe_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger_p = os.path.join(td, "ledger.jsonl")
            fetcher = ColabCloudFetcher(colab_dir=td, ledger_file=ledger_p)
            self.assertEqual(
                os.path.abspath(fetcher.probe_dir),
                os.path.abspath(os.path.join(td, ".colab_probe")),
            )
            fetcher.LEDGER_COMPACT_MAX_BYTES = 128
            fetcher.LEDGER_RETENTION_SEC = 100
            fetcher.LEDGER_MAX_POINTS = 3

            now = 10_000
            with open(ledger_p, "w", encoding="utf-8") as f:
                # Old points that should be expired by retention
                f.write(json.dumps({"ts": 1000, "balance": 50.0, "rate": 1.0, "vms": 1}) + "\n")
                f.write(json.dumps({"ts": 2000, "balance": 49.0, "rate": 1.0, "vms": 1}) + "\n")
                # Recent points exceeding LEDGER_MAX_POINTS=3 once another is appended
                f.write(json.dumps({"ts": 9950, "balance": 45.0, "rate": 2.0, "vms": 1}) + "\n")
                f.write(json.dumps({"ts": 9970, "balance": 44.0, "rate": 2.0, "vms": 1}) + "\n")
                f.write(json.dumps({"ts": 9990, "balance": 43.0, "rate": 2.0, "vms": 1}) + "\n")

            fetcher.record_ledger_point(now, 42.0, 2.5, 2)
            pts = fetcher.read_ledger()
            self.assertEqual(len(pts), 3)
            self.assertEqual([p["ts"] for p in pts], [9970, 9990, 10000])
            self.assertEqual(pts[-1]["balance"], 42.0)

    def test_codex_and_deepseek_disk_caches_persist_redact_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. CodexCollector persistent disk cache + secret redaction + unchanged skip + prune
            codex_dir = os.path.join(td, "codex")
            codex_cache = os.path.join(td, "cache", "codex_cache.json")
            sid1 = "11111111-2222-3333-4444-555555555555"
            sid2 = "22222222-2222-3333-4444-666666666666"
            r1 = os.path.join(codex_dir, "sessions", "2026", "12", "05", f"rollout-2026-12-05T10-00-00-{sid1}.jsonl")
            r2 = os.path.join(codex_dir, "sessions", "2026", "12", "05", f"rollout-2026-12-05T10-05-00-{sid2}.jsonl")
            _write_jsonl(
                r1,
                [
                    {"timestamp": "2026-12-05T10:00:00Z", "type": "session_meta", "payload": {"id": sid1, "cwd": "/tmp/ws1", "model_provider": "openai"}},
                    {"timestamp": "2026-12-05T10:00:01Z", "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
                    {"timestamp": "2026-12-05T10:00:01Z", "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": "colab-run run -s cache-gpu -- never-store-this-command"})}},
                    {"timestamp": "2026-12-05T10:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Use key sk-SyntheticCodexKey99887766554433"}},
                    {
                        "timestamp": "2026-12-05T10:00:05Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 15000, "cached_input_tokens": 10000, "output_tokens": 1200, "reasoning_output_tokens": 300},
                                "last_token_usage": {"input_tokens": 15000, "cached_input_tokens": 10000, "output_tokens": 1200, "reasoning_output_tokens": 300},
                            },
                        },
                    },
                ],
            )
            _write_jsonl(
                r2,
                [
                    {"timestamp": "2026-12-05T10:05:00Z", "type": "session_meta", "payload": {"id": sid2, "cwd": "/tmp/ws2"}},
                    {
                        "timestamp": "2026-12-05T10:05:05Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 3000, "cached_input_tokens": 0, "output_tokens": 200, "reasoning_output_tokens": 0},
                                "last_token_usage": {"input_tokens": 3000, "cached_input_tokens": 0, "output_tokens": 200, "reasoning_output_tokens": 0},
                            },
                        },
                    },
                ],
            )
            now_ep = 1764929200  # 2026-12-05 ~10:06:40Z
            c1 = CodexCollector(codex_dir=codex_dir, cache_path=codex_cache)
            out1 = c1.collect(window="all", now_epoch=now_ep)
            self.assertTrue(out1["available"])
            self.assertEqual(out1["summary"]["calls"], 2)
            self.assertTrue(os.path.isfile(codex_cache))
            self.assertEqual(stat.S_IMODE(os.stat(codex_cache).st_mode), 0o600)
            with open(codex_cache, "r", encoding="utf-8") as cf:
                raw_cdx_cache = cf.read()
            self.assertNotIn("sk-SyntheticCodexKey99887766554433", raw_cdx_cache)
            self.assertNotIn("never-store-this-command", raw_cdx_cache)
            self.assertIn(r1, json.loads(raw_cdx_cache)["files"])
            self.assertIn(r2, json.loads(raw_cdx_cache)["files"])

            # Fresh CodexCollector loads from disk cache & never re-opens unchanged rollouts
            c2 = CodexCollector(codex_dir=codex_dir, cache_path=codex_cache)
            orig_open = open
            opened_paths: list[str] = []

            def tracking_open(file, *args, **kwargs):  # type: ignore[no-untyped-def]
                opened_paths.append(os.path.abspath(str(file)))
                return orig_open(file, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=tracking_open):
                out2 = c2.collect(window="all", now_epoch=now_ep)
            self.assertEqual(out2["summary"]["calls"], 2)
            self.assertEqual(out2["summary"]["weighted_tokens"], out1["summary"]["weighted_tokens"])
            self.assertNotIn(os.path.abspath(r1), opened_paths)
            self.assertNotIn(os.path.abspath(r2), opened_paths)
            self.assertEqual(next(row for row in out2["threads"] if row["id"] == sid1)["colab_launches"][0][0], "cache-gpu")

            # Removing r2 prunes stale entry from persisted cache
            os.unlink(r2)
            out3 = c2.collect(window="all", now_epoch=now_ep)
            self.assertEqual(out3["summary"]["calls"], 1)
            with open(codex_cache, "r", encoding="utf-8") as cf:
                pruned_cdx = json.load(cf)["files"]
            self.assertIn(r1, pruned_cdx)
            self.assertNotIn(r2, pruned_cdx)

            # 2. DeepSeekCollector persistent disk cache (raw + zstd + projcache + redaction + prune)
            dsh_dir = os.path.join(td, "dsh")
            dsh_cache = os.path.join(td, "cache", "dsh_cache.json")
            ds_raw_p = os.path.join(dsh_dir, "sessions", "proj1", "session-ds1", "session.v4.jsonl")
            ds_zstd_p = os.path.join(dsh_dir, "sessions", "proj1", "session-dsz", "session.v4.jsonl.zstd")
            pc_dir = os.path.join(dsh_dir, "storages", "session_projcache", "sessions")
            os.makedirs(pc_dir, exist_ok=True)
            with open(os.path.join(pc_dir, "session-ds1.json"), "w", encoding="utf-8") as pf:
                json.dump(
                    {
                        "record": {
                            "identity": {"cwd": "/tmp/ds-ws"},
                            "rows": {
                                "title": {"val": "Bearer dsh-projsecret-1122334455 title"},
                                "modelSelection": {"val": {"lastUsed": {"model": "deepseek-pro", "provider": "deepseek-account"}}},
                            },
                        }
                    },
                    pf,
                )
            _write_jsonl(
                ds_raw_p,
                [
                    {"type": "session", "id": "session-ds1", "cwd": "/tmp/ds-ws", "createdAt": 1764928800000},
                    {"type": "tool/ptc-dispatch-start", "time": 1764928800000, "data": {"name": "bash", "arguments": {"command": "colab-run run -s dsh-gpu -- never-store-this-command"}}},
                    {"type": "session/title", "data": {"title": "Secret sk-dshsecret99887766554433"}},
                    {"type": "request/context", "data": {"model": "deepseek-pro", "provider": "deepseek-account"}},
                    {"type": "assistant/message", "time": 1764928860000, "data": {"model": "deepseek-pro", "usage": {"inputTokens": 2000, "cacheReadTokens": 8000, "cacheWriteTokens": 500, "outputTokens": 400}}},
                ],
            )
            os.makedirs(os.path.dirname(ds_zstd_p), exist_ok=True)
            with open(ds_zstd_p, "wb") as zf:
                zf.write(b"fake-zstd-frame")

            zstd_rows = "\n".join(
                [
                    json.dumps({"type": "session", "id": "session-dsz", "cwd": "/tmp/ds-ws", "createdAt": 1764928900000}),
                    json.dumps({"type": "assistant/message", "time": 1764928960000, "data": {"model": "deepseek-flash", "usage": {"inputTokens": 1000, "cacheReadTokens": 2000, "cacheWriteTokens": 0, "outputTokens": 200}}}),
                ]
            )
            d1 = DeepSeekCollector(dsh_dir=dsh_dir, zstd_bin="/fake/zstd", cache_path=dsh_cache)
            with mock.patch("agy_dashboard.external_collectors.run_cmd_pg", return_value=(0, zstd_rows, "")) as m_zstd:
                dout1 = d1.collect(window="all", now_epoch=now_ep)
                self.assertEqual(m_zstd.call_count, 1)
            self.assertTrue(dout1["available"])
            self.assertEqual(dout1["summary"]["calls"], 2)
            self.assertEqual(stat.S_IMODE(os.stat(dsh_cache).st_mode), 0o600)
            with open(dsh_cache, "r", encoding="utf-8") as df:
                raw_dsh_cache = df.read()
            self.assertNotIn("sk-dshsecret99887766554433", raw_dsh_cache)
            self.assertNotIn("dsh-projsecret-1122334455", raw_dsh_cache)
            self.assertNotIn("never-store-this-command", raw_dsh_cache)

            # Fresh DeepSeekCollector hits disk cache without spawning zstd or reopening unchanged jsonl
            d2 = DeepSeekCollector(dsh_dir=dsh_dir, zstd_bin="/fake/zstd", cache_path=dsh_cache)
            opened_dsh: list[str] = []

            def tracking_open_dsh(file, *args, **kwargs):  # type: ignore[no-untyped-def]
                opened_dsh.append(os.path.abspath(str(file)))
                return orig_open(file, *args, **kwargs)

            with mock.patch("agy_dashboard.external_collectors.run_cmd_pg", side_effect=AssertionError("zstd should hit disk cache")), \
                 mock.patch("builtins.open", side_effect=tracking_open_dsh):
                dout2 = d2.collect(window="all", now_epoch=now_ep)
            self.assertEqual(dout2["summary"]["calls"], 2)
            self.assertEqual(dout2["summary"]["weighted_tokens"], dout1["summary"]["weighted_tokens"])
            self.assertNotIn(os.path.abspath(ds_raw_p), opened_dsh)
            self.assertEqual(next(row for row in dout2["threads"] if row["id"] == "ds1")["colab_launches"], [("dsh-gpu", 1764928800)])

            # Removing ds_zstd_p prunes stale entry on disk
            os.unlink(ds_zstd_p)
            dout3 = d2.collect(window="all", now_epoch=now_ep)
            self.assertEqual(dout3["summary"]["calls"], 1)
            with open(dsh_cache, "r", encoding="utf-8") as df:
                pruned_dsh = json.load(df)["sessions"]
            self.assertIn(ds_raw_p, pruned_dsh)
            self.assertNotIn(ds_zstd_p, pruned_dsh)

    def test_colab_monitor_scan_task_logs_dir_cache_and_active_cids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now_sec = 1764950000
            old_ts = now_sec - 50000  # >12h untouched
            cid_old = "11111111-aaaa-bbbb-cccc-000000000001"
            cid_act = "22222222-aaaa-bbbb-cccc-000000000002"
            old_tasks = os.path.join(td, "brain", cid_old, ".system_generated", "tasks")
            act_tasks = os.path.join(td, "brain", cid_act, ".system_generated", "tasks")
            os.makedirs(old_tasks, exist_ok=True)
            os.makedirs(act_tasks, exist_ok=True)

            log_old = os.path.join(old_tasks, "task_old.log")
            log_act = os.path.join(act_tasks, "task_act.log")
            with open(log_old, "w", encoding="utf-8") as f:
                f.write("colab-run -s sess-old -- command\n")
            with open(log_act, "w", encoding="utf-8") as f:
                f.write("colab-run -s sess-act -- command\n")
            for p in (log_old, old_tasks, log_act, act_tasks):
                os.utime(p, (old_ts, old_ts))

            mon = ColabMonitor(
                cli_dir=td,
                colab_dir=os.path.join(td, "colab"),
                cache_path=os.path.join(td, "ccache.json"),
                ledger_path=os.path.join(td, "ledger.jsonl"),
                enable_cloud_probe=False,
                colab_run_state_dir=os.path.join(td, "cr"),
            )
            _, ev1 = mon._scan_task_logs(now_sec, active_cids={cid_act})
            self.assertIn("sess-old", ev1)
            self.assertIn("sess-act", ev1)

            orig_scandir = os.scandir
            orig_lstat = os.lstat
            scandir_targets: list[str] = []
            lstat_targets: list[str] = []

            def tracking_scandir(path="."):  # type: ignore[no-untyped-def]
                scandir_targets.append(os.path.abspath(str(path)))
                return orig_scandir(path)

            def tracking_lstat(path, *args, **kwargs):  # type: ignore[no-untyped-def]
                lstat_targets.append(os.path.abspath(str(path)))
                return orig_lstat(path, *args, **kwargs)

            with mock.patch("agy_dashboard.colab_monitor.os.scandir", side_effect=tracking_scandir), mock.patch(
                "agy_dashboard.colab_monitor.os.lstat", side_effect=tracking_lstat
            ):
                _, ev2 = mon._scan_task_logs(now_sec, active_cids={cid_act})

            self.assertIn("sess-old", ev2)
            self.assertIn("sess-act", ev2)
            # Both unchanged directories avoid `os.scandir`; inactive >12h skips per-file `lstat` while active keeps live per-file check
            self.assertEqual(scandir_targets, [])
            self.assertNotIn(os.path.abspath(log_old), lstat_targets)
            self.assertIn(os.path.abspath(log_act), lstat_targets)

            # In-place append to active log (without changing directory mtime) is visible immediately on next scan
            act_dir_st = orig_lstat(act_tasks)
            with open(log_act, "a", encoding="utf-8") as f:
                f.write("colab-run -s sess-act-2 -- command\n")
            os.utime(act_tasks, ns=(act_dir_st.st_atime_ns, act_dir_st.st_mtime_ns))
            _, ev3 = mon._scan_task_logs(now_sec + 1, active_cids={cid_act})
            self.assertIn("sess-act", ev3)
            with open(os.path.join(act_tasks, "task_act_new.log"), "w", encoding="utf-8") as f:
                f.write("colab-run -s sess-act-new -- command\n")
            _, ev4 = mon._scan_task_logs(now_sec + 2, active_cids={cid_act})
            self.assertIn("sess-act-new", ev4)

    def test_terminal_bridge_single_git_status_v2_and_ttl_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            calls: list[list[str]] = []

            def fake_run(argv: list[str], timeout: float) -> tuple[int, str, str]:
                calls.append(argv)
                return (
                    0,
                    "# branch.oid abcdef\n# branch.head feat/p0\n1 M. N... 100644 100644 100644 h1 h2 a.py\n1 .M N... 100644 100644 100644 h1 h2 b.py\n1 MM N... 100644 100644 100644 h1 h2 c.py\n? untracked.txt\n",
                    "",
                )

            bridge = TerminalBridge(enable_probe=True, registry_path="", run_cmd_fn=fake_run)
            g1 = bridge.get_git_summary(td)
            self.assertTrue(g1["is_git"])
            self.assertEqual(g1["branch"], "feat/p0")
            self.assertEqual(g1["staged_files"], 2)
            self.assertEqual(g1["dirty_files"], 2)
            self.assertEqual(g1["untracked_files"], 1)
            self.assertEqual(g1["total_changes"], 5)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0], ["git", "-C", os.path.abspath(td), "status", "--porcelain=v2", "--branch"])

            # Immediate repeat within 8.0s hits cache without another subprocess call
            g2 = bridge.get_git_summary(td)
            self.assertEqual(g2, g1)
            self.assertEqual(len(calls), 1)

            # Detached HEAD in a real git repo
            repo_dir = os.path.join(td, "real_repo")
            os.makedirs(repo_dir, exist_ok=True)
            subprocess.run(["git", "-C", repo_dir, "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.name", "Tester"], check=True, capture_output=True)
            f1 = os.path.join(repo_dir, "f1.py")
            f2 = os.path.join(repo_dir, "f2.py")
            with open(f1, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            subprocess.run(["git", "-C", repo_dir, "add", "f1.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "checkout", "--detach", "HEAD"], check=True, capture_output=True)
            with open(f1, "w", encoding="utf-8") as f:
                f.write("x = 2\n")
            with open(f2, "w", encoding="utf-8") as f:
                f.write("y = 1\n")
            subprocess.run(["git", "-C", repo_dir, "add", "f2.py"], check=True, capture_output=True)
            with open(os.path.join(repo_dir, "u.txt"), "w", encoding="utf-8") as f:
                f.write("untracked\n")

            real_bridge = TerminalBridge(enable_probe=True, registry_path="")
            real_g = real_bridge.get_git_summary(repo_dir)
            self.assertTrue(real_g["is_git"])
            self.assertEqual(real_g["branch"], "HEAD")
            self.assertEqual(real_g["staged_files"], 1)
            self.assertEqual(real_g["dirty_files"], 1)
            self.assertEqual(real_g["untracked_files"], 1)
            self.assertEqual(real_g["total_changes"], 3)

    def test_stats_ttl_cache_hit_gzip_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            collector = _make_isolated_collector(td)
            bus = _EventBus()
            auth_mgr = MobileAuthManager(config_path=os.path.join(td, "mg.json"))
            handler_cls = create_handler(
                collector,
                auth_manager=auth_mgr,
                event_bus=bus,
                stats_cache_ttl_sec=10.0,
            )

            def call_http(method: str, path: str, *, headers: dict[str, str] | None = None, body_obj: dict | None = None) -> tuple[int, bytes, str]:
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

                handler_cls(DummySock(), ("127.0.0.1", 50000), None)  # type: ignore[arg-type]
                head_b, resp_body = out_buf.getvalue().split(b"\r\n\r\n", 1)
                head_s = head_b.decode("ascii", errors="replace")
                code = int(head_s.splitlines()[0].split()[1])
                return code, resp_body, head_s

            try:
                orig_collect = collector.collect
                calls = {"count": 0}

                def counted_collect(*args, **kwargs):  # type: ignore[no-untyped-def]
                    calls["count"] += 1
                    return orig_collect(*args, **kwargs)

                with mock.patch.object(collector, "collect", side_effect=counted_collect):
                    c1, b1, _ = call_http("GET", "/api/stats?window=5h")
                    self.assertEqual(c1, 200)
                    self.assertEqual(calls["count"], 1)
                    d1 = json.loads(b1.decode("utf-8"))

                    # Second request (with gzip) hits cache cleanly
                    c2, b2, h2 = call_http("GET", "/api/stats?window=5h", headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(c2, 200)
                    self.assertEqual(calls["count"], 1)
                    self.assertIn("Content-Encoding: gzip", h2)
                    self.assertEqual(json.loads(gzip.decompress(b2).decode("utf-8"))["window"], d1["window"])

                    # Different window misses cache -> collect becomes 2
                    c3, _, _ = call_http("GET", "/api/stats?window=1h")
                    self.assertEqual(c3, 200)
                    self.assertEqual(calls["count"], 2)

                    # Event bus publish invalidates 5h cache
                    bus.publish("control.changed", {"target": "test"})
                    c4, _, _ = call_http("GET", "/api/stats?window=5h")
                    self.assertEqual(c4, 200)
                    self.assertEqual(calls["count"], 3)

                    # GET /api/away-mode?refresh=1 invalidates cache
                    ca, _, _ = call_http("GET", "/api/away-mode?refresh=1")
                    self.assertEqual(ca, 200)
                    c5, _, _ = call_http("GET", "/api/stats?window=5h")
                    self.assertEqual(c5, 200)
                    self.assertEqual(calls["count"], 4)

                    # ?refresh=1 & ?refresh_quota=1 bypass cache
                    c6, _, _ = call_http("GET", "/api/stats?window=5h&refresh=1")
                    self.assertEqual(c6, 200)
                    self.assertEqual(calls["count"], 5)

                    c7, _, _ = call_http("GET", "/api/stats?window=5h&refresh_quota=1")
                    self.assertEqual(c7, 200)
                    self.assertEqual(calls["count"], 6)
            finally:
                bus.close_all()
                collector.review_store.close()


if __name__ == "__main__":
    unittest.main()
