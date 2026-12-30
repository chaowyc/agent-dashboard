"""Unit and integration tests for Conversation History Archive & Summary Review."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from agy_dashboard.collector import AgyTokenCollector
from agy_dashboard.conversation_review import (
    ConversationReviewStore,
    build_handoff_markdown,
    extract_core_conclusion,
    extract_user_intent,
    format_outcome_line,
    parse_transcript_turns,
    summarize_turn_actions,
)
from agy_dashboard.server import create_handler


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK_SCRIPT = os.path.join(REPO_ROOT, "scripts", "agy_stop_review_hook.py")
INSTALL_SCRIPT = os.path.join(REPO_ROOT, "scripts", "install_stop_hook.py")


def _write_jsonl(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


class ConversationReviewTestCase(unittest.TestCase):
    def test_mode_a_extractors_redaction_and_double_encoded_tools(self) -> None:
        raw_user = (
            "<CONTEXT_SUMMARY>old context</CONTEXT_SUMMARY>\n"
            "<USER_REQUEST>\n"
            "请检查 key=sk-1234567890abcdefghijklmnop 泄露风险，"
            "并重构 backend parser 以及完善 Frontend UI 模块列表和自动筛选逻辑"
            "（附加长说明：" + ("测试上下文" * 35) + "）\n"
            "</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>"
        )
        intent_150, intent_full = extract_user_intent(raw_user, limit=150)
        self.assertLessEqual(len(intent_150), 150)
        self.assertTrue(intent_150.endswith("…"))
        self.assertNotIn("sk-1234567890", intent_150)
        self.assertNotIn("sk-1234567890", intent_full)
        self.assertIn("REDACTED", intent_150)
        self.assertIn("请检查", intent_150)
        self.assertNotIn("CONTEXT_SUMMARY", intent_150)

        tcs = [
            {
                "id": "t1",
                "name": "edit_file",
                "args": {
                    "Path": '"/Users/dev/proj/agy_dashboard/server.py"',
                    "Replacement": '"ok"',
                },
            },
            {
                "id": "t2",
                "name": "write_file",
                "args": {
                    "Path": '"/Users/dev/proj/tests/test_review.py"',
                },
            },
            {
                "id": "t3",
                "name": "run_command",
                "args": {
                    "CommandLine": '"python3 -m unittest discover -s tests && export API_KEY=AIzaSyTestSecretKey1234567890123456"',
                },
            },
            {
                "id": "t4",
                "name": "invoke_subagent",
                "args": {
                    "Role": '"Code Reviewer"',
                    "TypeName": '"research"',
                },
            },
        ]
        act = summarize_turn_actions(
            tcs,
            error_msgs=[],
            workspace_cwd="/Users/dev/proj",
        )
        self.assertEqual(act["files_edited"], ["agy_dashboard/server.py"])
        self.assertEqual(act["files_written"], ["tests/test_review.py"])
        self.assertEqual(len(act["commands"]), 1)
        self.assertNotIn("AIzaSy", act["commands"][0]["cmd"])
        self.assertEqual(act["subagents"], ["Code Reviewer"])
        self.assertIn("修改 1 文件", act["summary_text"])
        self.assertIn("新建/写入 1 文件", act["summary_text"])
        self.assertIn("执行 1 次命令", act["summary_text"])

        raw_out = (
            "## 完成总结\n\n"
            "已完成服务端路由与 Mode A 零 Token 摘要抽取。\n\n"
            "- 新增 `/api/review` 接口\n"
            "- 过滤敏感凭据 `sk-abcde1234567890abcdef`\n"
        )
        concl = extract_core_conclusion(raw_out, limit=260)
        self.assertIn("已完成服务端路由与 Mode A 零 Token 摘要抽取", concl)
        self.assertIn("• 新增 `/api/review` 接口", concl)
        self.assertNotIn("sk-abcde", concl)

        out_ok = format_outcome_line(conclusion=concl, turn_status="Completed", termination_reason="NO_TOOL_CALL")
        self.assertIn("[正常完成]", out_ok)
        out_err = format_outcome_line(conclusion="", turn_status="Error", termination_reason="ERROR", error_text="quota exhausted")
        self.assertIn("[异常中断]", out_err)
        self.assertIn("quota exhausted", out_err)
        out_err_bare = format_outcome_line(conclusion="", turn_status="Error", termination_reason="ERROR", error_text="")
        self.assertIn("[异常中断]", out_err_bare)
        self.assertIn("ERROR", out_err_bare)

    def test_parse_transcript_multiturn_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            demo_work_dir = os.path.join(os.path.expanduser("~"), "Work", "demo-proj")
            demo_file = os.path.join(demo_work_dir, "server.py")
            tp = os.path.join(tmpdir, "transcript.jsonl")
            _write_jsonl(
                tp,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-04T10:00:00Z",
                        "content": "<USER_REQUEST>修复 server.py 端口监听逻辑</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-04T10:00:05Z",
                        "status": "DONE",
                        "model": "claude-sonnet-4-6",
                        "input_tokens": 1200,
                        "cache_read_tokens": 5000,
                        "output_tokens": 300,
                        "tool_calls": [
                            {
                                "id": "c1",
                                "name": "edit_file",
                                "args": {"Path": json.dumps(demo_file)},
                            }
                        ],
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-04T10:00:12Z",
                        "status": "DONE",
                        "model": "claude-sonnet-4-6",
                        "input_tokens": 800,
                        "cache_read_tokens": 6000,
                        "output_tokens": 250,
                        "content": "已更新 server.py 端口复用逻辑并完成自检。",
                    },
                    {
                        "step_index": 3,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-04T10:05:00Z",
                        "content": "<USER_REQUEST>运行端到端回归测试</USER_REQUEST>",
                    },
                    {
                        "step_index": 4,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-04T10:05:04Z",
                        "status": "RUNNING",
                        "model": "gemini-3.1-pro-high",
                        "input_tokens": 900,
                        "output_tokens": 100,
                        "tool_calls": [
                            {
                                "id": "c2",
                                "name": "run_command",
                                "args": {"CommandLine": '"python3 -m unittest"'},
                            }
                        ],
                    },
                    {
                        "step_index": 5,
                        "type": "ERROR_MESSAGE",
                        "created_at": "2026-12-04T10:05:10Z",
                        "status": "ERROR",
                        "error": "Backend timeout",
                    },
                ],
            )
            parsed = parse_transcript_turns(tp, workspace_cwd="", is_session_running=False, now_epoch=2_000_000_000)
            self.assertEqual(parsed["inferred_cwd"], demo_work_dir)
            self.assertEqual(len(parsed["turns"]), 2)
            t1, t2 = parsed["turns"]
            self.assertEqual(t1["status"], "Completed")
            self.assertEqual(t1["intent"], "修复 server.py 端口监听逻辑")
            self.assertEqual(t1["actions"]["files_edited"], ["server.py"])
            self.assertIn("[正常完成]", t1["outcome"])
            self.assertEqual(t2["status"], "Error")
            self.assertIn("[异常中断]", t2["outcome"])
            self.assertIn("Backend timeout", t2["outcome"])
            self.assertEqual(parsed["status"], "Error")

    def test_store_sync_query_handoff_and_mode_b_async(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "review.db")
            cfg_path = os.path.join(tmpdir, "review_cfg.json")
            hooks_path = os.path.join(tmpdir, "hooks.json")

            called_event = threading.Event()
            seen_ctx: list[dict] = []

            def fake_llm(ctx: dict, cfg: dict) -> dict:
                seen_ctx.append(ctx)
                called_event.set()
                return {
                    "summary": "重构了训练调度器并修复单测断言。",
                    "tags": ["调度器", "单测修复"],
                    "model": "gemini-2.5-flash",
                }

            store = ConversationReviewStore(
                db_path=db_path,
                config_path=cfg_path,
                hooks_json_path=hooks_path,
                llm_call_fn=fake_llm,
            )
            # Verify Mode A ON & Mode B OFF by default
            cfg = store.get_config()
            self.assertEqual(cfg["summary_mode"], "A")
            self.assertFalse(cfg["llm_async_enabled"])

            tp_root = os.path.join(tmpdir, "root.jsonl")
            _write_jsonl(
                tp_root,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-04T12:00:00Z",
                        "content": "<USER_REQUEST>优化 trainer.py 的断点续训并验证</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-04T12:00:15Z",
                        "status": "DONE",
                        "model": "claude-opus-4-6-thinking",
                        "input_tokens": 1000,
                        "cache_read_tokens": 4000,
                        "output_tokens": 500,
                        "tool_calls": [
                            {"id": "t1", "name": "edit_file", "args": {"Path": '"/work/repo-a/trainer.py"'}},
                            {"id": "t2", "name": "run_command", "args": {"CommandLine": '"pytest -q"'}},
                        ],
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-04T12:00:30Z",
                        "status": "DONE",
                        "model": "claude-opus-4-6-thinking",
                        "input_tokens": 700,
                        "output_tokens": 350,
                        "content": "断点保存逻辑已修复，pytest 全部通过。",
                    },
                ],
            )
            tp_sub = os.path.join(tmpdir, "sub.jsonl")
            _write_jsonl(
                tp_sub,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-04T12:00:05Z",
                        "content": "Subagent scan",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-04T12:00:10Z",
                        "status": "DONE",
                        "model": "gemini-3-flash",
                        "content": "Scan done.",
                    },
                ],
            )
            now_ep = int(datetime(2026, 12, 4, 12, 10, 0, tzinfo=timezone.utc).timestamp())
            counts = store.sync_from_snapshot(
                sessions_meta=[
                    {
                        "session_id": "sess-root-1",
                        "root_session_id": "sess-root-1",
                        "is_subagent": False,
                        "title": "Trainer Resume Fix",
                        "cwd": "/work/repo-a",
                        "surface": "cli",
                        "provider": "subscription",
                        "transcript_path": tp_root,
                        "is_running": False,
                        "is_terminal_open": True,
                        "subagent_count": 1,
                        "in_tokens": 1700,
                        "cache_tokens": 4000,
                        "out_tokens": 850,
                        "gross_tokens": 6550,
                        "started_at": now_ep - 600,
                        "last_active_at": now_ep - 500,
                    },
                    {
                        "session_id": "sess-sub-1",
                        "root_session_id": "sess-root-1",
                        "is_subagent": True,
                        "title": "research",
                        "cwd": "/work/repo-a",
                        "surface": "cli",
                        "provider": "subscription",
                        "transcript_path": tp_sub,
                        "is_running": False,
                        "is_terminal_open": False,
                        "subagent_count": 0,
                        "in_tokens": 100,
                        "cache_tokens": 0,
                        "out_tokens": 50,
                        "gross_tokens": 150,
                        "started_at": now_ep - 580,
                        "last_active_at": now_ep - 570,
                    },
                ],
                now_sec=now_ep,
            )
            self.assertEqual(counts["total_sessions"], 1)
            self.assertFalse(called_event.is_set())

            # Query default (roots only) + search by edited filename
            q_res = store.query_sessions(cwd="/work/repo-a", status="Completed", query="trainer.py", now_epoch=now_ep)
            self.assertEqual(len(q_res["sessions"]), 1)
            sess = q_res["sessions"][0]
            self.assertEqual(sess["turn_count"], 1)
            self.assertIn("handoff_markdown", sess)
            self.assertIn("# AGY Session Handoff:", sess["handoff_markdown"])
            self.assertIn("trainer.py", sess["handoff_markdown"])

            # Include subagents toggle returns both
            q_all = store.query_sessions(include_subagents=True, now_epoch=now_ep)
            self.assertEqual(len(q_all["sessions"]), 2)

            # Hook ingestion with fullyIdle=False is ignored without clobbering
            ignored = store.ingest_hook({"fullyIdle": False, "conversationId": "sess-root-1"})
            self.assertEqual(ignored.get("ignored"), "not_fully_idle")

            # Hook ingestion with fullyIdle=True marks hook_synced and keeps Mode B off until toggled
            hook_res = store.ingest_hook(
                {
                    "fullyIdle": True,
                    "conversationId": "sess-root-1",
                    "cwd": "/work/repo-a",
                    "transcriptPath": tp_root,
                    "terminationReason": "NO_TOOL_CALL",
                },
                now_epoch=now_ep + 10,
            )
            self.assertTrue(hook_res["ok"])
            det = store.get_session_detail("sess-root-1")
            assert det is not None
            self.assertTrue(det["hook_synced"])

            # Enable Mode B and trigger async summarize
            store.update_config({"summary_mode": "B", "llm_async_enabled": True})
            store.llm_worker.enqueue("sess-root-1")
            self.assertTrue(called_event.wait(timeout=3.0))
            # Wait briefly for worker DB write commit
            deadline = time.time() + 2.0
            updated = None
            while time.time() < deadline:
                updated = store.get_session_detail("sess-root-1")
                if updated and updated["session_summary"].get("llm_summary"):
                    break
                time.sleep(0.05)
            assert updated is not None
            self.assertEqual(updated["session_summary"]["llm_summary"], "重构了训练调度器并修复单测断言。")
            self.assertEqual(updated["turns"][-1]["mode_b_summary"], "重构了训练调度器并修复单测断言。")
            md_after = build_handoff_markdown(updated, updated["turns"])
            self.assertIn("## 语义摘要 (Mode B)", md_after)

    def test_end_to_end_http_api_and_stop_hook_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            os.makedirs(os.path.join(tmpdir, "annotations"))
            os.makedirs(os.path.join(tmpdir, "presence"))
            os.makedirs(os.path.join(tmpdir, "brain", "sess-http-1", ".system_generated", "logs"))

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
            now_dt = datetime.now(timezone.utc)
            ts_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "sess-http-1",
                    "Review UI Task",
                    "Build review page",
                    2,
                    now_dt.strftime("%Y-%m-%d %H:%M:%S+00:00"),
                    '["file:///tmp/my-app"]',
                    "CASCADE_RUN_STATUS_IDLE",
                    "",
                    0,
                    "",
                    "antigravity-cli",
                    "",
                ),
            )
            conn.commit()
            conn.close()

            tp = os.path.join(tmpdir, "brain", "sess-http-1", ".system_generated", "logs", "transcript.jsonl")
            _write_jsonl(
                tp,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": ts_iso,
                        "content": "<USER_REQUEST>新增对话回顾分页并测试接口</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": ts_iso,
                        "status": "DONE",
                        "model": "claude-sonnet-4-6",
                        "input_tokens": 500,
                        "cache_read_tokens": 2000,
                        "output_tokens": 120,
                        "content": "已完成对话回顾 UI 与 HTTP API 验证。",
                    },
                ],
            )

            # Verify test collector isolates review DB away from repo .data/ and never touches host dirs
            empty_hooks = os.path.join(tmpdir, "hooks.json")
            collector = AgyTokenCollector(
                cli_dir=tmpdir,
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
            self.assertTrue(collector.review_store.db_path.startswith(tmpdir))

            handler_cls = create_handler(collector)

            def invoke_http(method: str, path: str, body_obj: dict | None = None) -> tuple[int, bytes]:
                body_bytes = json.dumps(body_obj, ensure_ascii=False).encode("utf-8") if body_obj is not None else b""
                raw_req = (
                    f"{method} {path} HTTP/1.1\r\n"
                    f"Host: localhost\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(body_bytes)}\r\n"
                    f"\r\n"
                ).encode("utf-8") + body_bytes
                out_buf = io.BytesIO()

                class DummySocket:
                    def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                        return io.BytesIO(raw_req) if "r" in mode else out_buf

                    def sendall(self, data: bytes) -> None:
                        out_buf.write(data)

                handler_cls(DummySocket(), ("127.0.0.1", 12345), None)  # type: ignore[arg-type]
                raw_resp = out_buf.getvalue()
                head, body = raw_resp.split(b"\r\n\r\n", 1)
                status_line = head.splitlines()[0].decode("ascii", errors="replace")
                status_code = int(status_line.split()[1])
                return status_code, body

            # 1. Static HTML contains review page tab
            st_html, html_bytes = invoke_http("GET", "/")
            self.assertEqual(st_html, 200)
            html = html_bytes.decode("utf-8")
            self.assertIn('id="page-review"', html)
            self.assertIn('data-page="review"', html)

            # 2. /api/stats contains review counters
            st_stats, stats_bytes = invoke_http("GET", "/api/stats?window=7d")
            self.assertEqual(st_stats, 200)
            stats = json.loads(stats_bytes.decode("utf-8"))
            self.assertEqual(stats["summary"]["review_total_sessions"], 1)
            self.assertEqual(stats["summary"]["review_total_turns"], 1)

            # 3. /api/review & /api/review/session & /api/review/config
            st_rev, rev_bytes = invoke_http("GET", "/api/review?range=all")
            self.assertEqual(st_rev, 200)
            rev = json.loads(rev_bytes.decode("utf-8"))
            self.assertEqual(len(rev["sessions"]), 1)
            self.assertEqual(rev["sessions"][0]["session_id"], "sess-http-1")
            self.assertEqual(rev["config"]["summary_mode"], "A")
            self.assertFalse(rev["config"]["llm_async_enabled"])

            st_det, det_bytes = invoke_http("GET", "/api/review/session?id=sess-http-1")
            self.assertEqual(st_det, 200)
            det = json.loads(det_bytes.decode("utf-8"))
            self.assertTrue(det["ok"])
            self.assertIn("新增对话回顾分页并测试接口", det["session"]["handoff_markdown"])

            # Mode B summarize rejects when Mode B is disabled
            st_sum_off, sum_off_bytes = invoke_http("POST", "/api/review/summarize", {"session_id": "sess-http-1"})
            self.assertEqual(st_sum_off, 400)
            self.assertEqual(json.loads(sum_off_bytes.decode("utf-8")).get("error"), "mode_b_disabled")

            # Toggle Mode B + approval_os_notify via /api/review/config and verify order=asc / agent=__all__ params
            st_cfg_on, cfg_on_bytes = invoke_http(
                "POST",
                "/api/review/config",
                {"summary_mode": "B", "llm_async_enabled": True, "approval_os_notify": True},
            )
            self.assertEqual(st_cfg_on, 200)
            cfg_on = json.loads(cfg_on_bytes.decode("utf-8"))["config"]
            self.assertTrue(cfg_on["llm_async_enabled"])
            self.assertTrue(cfg_on["approval_os_notify"])
            st_cfg_off, cfg_off_bytes = invoke_http(
                "POST",
                "/api/review/config",
                {"summary_mode": "A", "llm_async_enabled": False, "approval_os_notify": False},
            )
            self.assertEqual(st_cfg_off, 200)
            cfg_off = json.loads(cfg_off_bytes.decode("utf-8"))["config"]
            self.assertFalse(cfg_off["llm_async_enabled"])
            self.assertFalse(cfg_off["approval_os_notify"])

            st_rev_asc, rev_asc_bytes = invoke_http("GET", "/api/review?range=all&order=asc&agent=__all__")
            self.assertEqual(st_rev_asc, 200)
            rev_asc = json.loads(rev_asc_bytes.decode("utf-8"))
            self.assertEqual(rev_asc["order"], "asc")
            self.assertEqual(rev_asc["agent"], "__all__")
            self.assertTrue(rev_asc["effective_include_subagents"])

            # 4. Verify scripts/agy_stop_review_hook.py payload extraction + POST /api/review/hook
            spec = importlib.util.spec_from_file_location("agy_stop_review_hook", HOOK_SCRIPT)
            assert spec is not None and spec.loader is not None
            hook_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(hook_mod)

            class _MockResp:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            posted_requests: list[tuple[str, bytes]] = []

            def _fake_urlopen(req, timeout=1.2):
                posted_requests.append((req.full_url, req.data or b""))
                status_h, body_h = invoke_http(
                    "POST",
                    "/api/review/hook",
                    json.loads((req.data or b"{}").decode("utf-8")),
                )
                self.assertEqual(status_h, 200, body_h.decode("utf-8"))
                return _MockResp()

            hook_payload = {
                "conversationId": "sess-hook-2",
                "cwd": "/tmp/hook-proj",
                "transcriptPath": tp,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
            with mock.patch.object(hook_mod.urllib.request, "urlopen", side_effect=_fake_urlopen):
                self.assertTrue(hook_mod.process_hook_payload(hook_payload))
            self.assertEqual(len(posted_requests), 1)

            st_hk, hk_bytes = invoke_http("GET", "/api/review/session?id=sess-hook-2")
            self.assertEqual(st_hk, 200)
            hook_det = json.loads(hk_bytes.decode("utf-8"))
            self.assertTrue(hook_det["ok"])
            self.assertTrue(hook_det["session"]["hook_synced"])
            self.assertEqual(hook_det["session"]["cwd"], "/tmp/hook-proj")

            # 5. Subprocess non-blocking resilience (closed/unreachable port + fullyIdle=False)
            hook_in = json.dumps(hook_payload)
            env_dead = dict(os.environ)
            env_dead["AGY_DASHBOARD_REVIEW_URL"] = "http://127.0.0.1:1/api/review/hook"
            proc_dead = subprocess.run(
                [sys.executable, HOOK_SCRIPT],
                input=hook_in,
                text=True,
                capture_output=True,
                env=env_dead,
                timeout=5,
            )
            self.assertEqual(proc_dead.returncode, 0)
            self.assertEqual(proc_dead.stdout.strip(), "{}")

            proc_idle = subprocess.run(
                [sys.executable, HOOK_SCRIPT],
                input=json.dumps({**hook_payload, "fullyIdle": False}),
                text=True,
                capture_output=True,
                env=env_dead,
                timeout=5,
            )
            self.assertEqual(proc_idle.returncode, 0)
            self.assertEqual(proc_idle.stdout.strip(), "{}")

            # 6. Test installer script safely merges & uninstalls hooks.json (official named-hook schema)
            hooks_file = os.path.join(tmpdir, "config", "hooks.json")
            os.makedirs(os.path.dirname(hooks_file), exist_ok=True)
            with open(hooks_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "user-existing": {
                            "enabled": True,
                            "Stop": [{"type": "command", "command": "echo ok"}],
                        }
                    },
                    f,
                )
            p_apply = subprocess.run(
                [sys.executable, INSTALL_SCRIPT, "--hooks-file", hooks_file, "--apply"],
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(p_apply.returncode, 0, p_apply.stderr)
            with open(hooks_file, "r", encoding="utf-8") as f:
                merged = json.load(f)
            self.assertIn("user-existing", merged)
            self.assertIn("agy-dashboard-review", merged)
            entry = merged["agy-dashboard-review"]
            self.assertTrue(entry["enabled"])
            self.assertEqual(entry["Stop"][0]["type"], "command")
            self.assertIn("agy_stop_review_hook.py", entry["Stop"][0]["command"])
            self.assertEqual(entry["Stop"][0]["timeout"], 5)

            p_un = subprocess.run(
                [sys.executable, INSTALL_SCRIPT, "--hooks-file", hooks_file, "--uninstall"],
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(p_un.returncode, 0, p_un.stderr)
            with open(hooks_file, "r", encoding="utf-8") as f:
                after_un = json.load(f)
            self.assertIn("user-existing", after_un)
            self.assertNotIn("agy-dashboard-review", after_un)

    def test_agent_search_matched_turns_chronological_order_and_db_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "legacy_reviews.db")
            cfg_path = os.path.join(tmpdir, "review_config.json")

            # Seed legacy schema WITHOUT agent_name column to test safe ALTER TABLE migration
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE review_sessions (
                    session_id TEXT PRIMARY KEY,
                    root_session_id TEXT NOT NULL,
                    is_subagent INTEGER NOT NULL DEFAULT 0,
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
                    transcript_path TEXT NOT NULL DEFAULT '',
                    transcript_mtime_ns INTEGER NOT NULL DEFAULT 0,
                    transcript_size INTEGER NOT NULL DEFAULT 0,
                    session_summary_json TEXT NOT NULL DEFAULT '{}',
                    search_text TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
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
                )
                """
            )
            conn.commit()
            conn.close()

            store = ConversationReviewStore(
                db_path=db_path,
                config_path=cfg_path,
                hooks_json_path=os.path.join(tmpdir, "hooks.json"),
            )
            conn_chk = sqlite3.connect(db_path)
            cols = {r[1] for r in conn_chk.execute("PRAGMA table_info(review_sessions)").fetchall()}
            conn_chk.close()
            self.assertIn("agent_name", cols)
            self.assertFalse(store.get_config()["approval_os_notify"])
            store.update_config({"approval_os_notify": True})
            self.assertTrue(store.get_config()["approval_os_notify"])

            tp_old = os.path.join(tmpdir, "main_old.jsonl")
            _write_jsonl(
                tp_old,
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-04T10:00:00Z", "content": "<USER_REQUEST>修复 alpha.py 读取越界</USER_REQUEST>"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-04T10:00:20Z", "status": "DONE", "model": "gemini-4-carbon", "tool_calls": [{"id": "a1", "name": "edit_file", "args": {"Path": '"/work/repo/alpha.py"'}}], "content": "已修复 alpha.py。"},
                    {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-04T10:01:00Z", "content": "<USER_REQUEST>发布构建脚本</USER_REQUEST>"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-04T10:01:20Z", "status": "DONE", "model": "gemini-4-carbon", "content": "构建完成。"},
                ],
            )
            tp_new = os.path.join(tmpdir, "main_new.jsonl")
            _write_jsonl(
                tp_new,
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-04T11:00:00Z", "content": "<USER_REQUEST>检查配置文件</USER_REQUEST>"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-04T11:00:15Z", "status": "DONE", "model": "claude-sonnet-4-6", "content": "配置正常。"},
                    {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-04T11:02:00Z", "content": "<USER_REQUEST>优化 beta_cache.py 命中率</USER_REQUEST>"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-04T11:02:30Z", "status": "DONE", "model": "claude-sonnet-4-6", "tool_calls": [{"id": "b1", "name": "edit_file", "args": {"Path": '"/work/repo/beta_cache.py"'}}], "content": "beta_cache.py 缓存命中率提升。"},
                    {"step_index": 4, "type": "USER_INPUT", "created_at": "2026-12-04T11:04:00Z", "content": "<USER_REQUEST>运行全套单测</USER_REQUEST>"},
                    {"step_index": 5, "type": "PLANNER_RESPONSE", "created_at": "2026-12-04T11:04:20Z", "status": "DONE", "model": "claude-sonnet-4-6", "content": "全部通过。"},
                ],
            )
            tp_sub = os.path.join(tmpdir, "sub_coder.jsonl")
            _write_jsonl(
                tp_sub,
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-04T10:30:00Z", "content": "<USER_REQUEST>在后台修补 hidden_worker.py 并发锁</USER_REQUEST>"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-04T10:30:20Z", "status": "DONE", "model": "gemini-3-flash", "tool_calls": [{"id": "s1", "name": "edit_file", "args": {"Path": '"/work/repo/hidden_worker.py"'}}], "content": "hidden_worker.py 死锁已清除。"},
                ],
            )

            now_ep = int(datetime(2026, 12, 4, 11, 10, 0, tzinfo=timezone.utc).timestamp())
            store.sync_from_snapshot(
                sessions_meta=[
                    {
                        "session_id": "sess-main-old",
                        "root_session_id": "sess-main-old",
                        "is_subagent": False,
                        "agent_name": "",
                        "title": "Old Main Session",
                        "cwd": "/work/repo",
                        "transcript_path": tp_old,
                        "is_running": False,
                        "started_at": now_ep - 4200,
                        "last_active_at": now_ep - 300,
                    },
                    {
                        "session_id": "sess-main-new",
                        "root_session_id": "sess-main-new",
                        "is_subagent": False,
                        "agent_name": "CodeReviewer",
                        "title": "New Main Agent Session",
                        "cwd": "/work/repo",
                        "transcript_path": tp_new,
                        "is_running": False,
                        "started_at": now_ep - 600,
                        "last_active_at": now_ep - 60,
                    },
                    {
                        "session_id": "sess-sub-coder",
                        "root_session_id": "sess-main-old",
                        "is_subagent": True,
                        "agent_name": "CodexWorker",
                        "title": "Worker Subagent",
                        "cwd": "/work/repo",
                        "transcript_path": tp_sub,
                        "is_running": False,
                        "started_at": now_ep - 2400,
                        "last_active_at": now_ep - 120,
                    },
                ],
                now_sec=now_ep,
            )

            # Session chronological order (desc vs asc)
            q_desc = store.query_sessions(order="desc", now_epoch=now_ep)
            self.assertEqual([s["session_id"] for s in q_desc["sessions"]], ["sess-main-new", "sess-main-old"])
            q_asc = store.query_sessions(order="asc", now_epoch=now_ep)
            self.assertEqual([s["session_id"] for s in q_asc["sessions"]], ["sess-main-old", "sess-main-new"])

            # Searching subagent content while in default main scope surfaces hidden_subagent_match_count
            q_hidden = store.query_sessions(query="hidden_worker.py", now_epoch=now_ep)
            self.assertEqual(q_hidden["sessions"], [])
            self.assertEqual(q_hidden["summary"]["hidden_subagent_match_count"], 1)
            self.assertEqual({a["agent_name"] for a in q_hidden["agents"]}, {"CodeReviewer", "CodexWorker"})

            # Global (__all__) search includes subagents and extracts matched_turns + snippets
            q_global = store.query_sessions(query="hidden_worker.py", agent="__all__", now_epoch=now_ep)
            self.assertTrue(q_global["effective_include_subagents"])
            self.assertEqual([s["session_id"] for s in q_global["sessions"]], ["sess-sub-coder"])
            self.assertEqual(q_global["sessions"][0]["matched_turn_indices"], [1])
            self.assertIn("hidden_worker.py", q_global["sessions"][0]["matched_turns"][0]["snippet"])

            # Per-agent filter (case-insensitive) + keyword returns exact matched turn index 2
            q_ag = store.query_sessions(query="beta_cache.py", agent="codereviewer", now_epoch=now_ep)
            self.assertEqual([s["session_id"] for s in q_ag["sessions"]], ["sess-main-new"])
            self.assertEqual(q_ag["sessions"][0]["matched_turn_indices"], [2])
            self.assertEqual(q_ag["sessions"][0]["matched_turns"][0]["turn_index"], 2)

            # Role scopes (__subagent__ and __main__)
            q_sub_only = store.query_sessions(agent="__subagent__", now_epoch=now_ep)
            self.assertEqual([s["session_id"] for s in q_sub_only["sessions"]], ["sess-sub-coder"])
            q_main_only = store.query_sessions(agent="__main__", include_subagents=True, now_epoch=now_ep)
            self.assertEqual({s["session_id"] for s in q_main_only["sessions"]}, {"sess-main-new", "sess-main-old"})

    def test_private_sqlite_permissions_and_packaged_hook_module(self) -> None:
        import stat
        from agy_dashboard import hooks as pkg_hooks

        with tempfile.TemporaryDirectory() as td:
            data_dir = os.path.join(td, "priv_data")
            db_p = os.path.join(data_dir, "conversation_reviews.db")
            cfg_p = os.path.join(data_dir, "review_config.json")
            hooks_p = os.path.join(td, "hooks.json")

            store = ConversationReviewStore(
                db_path=db_p,
                config_path=cfg_p,
                hooks_json_path=hooks_p,
            )
            store.update_config({"summary_mode": "A"})

            # H-06: Verify 0700 directory and 0600 on DB, WAL, SHM, and config JSON
            self.assertEqual(stat.S_IMODE(os.stat(data_dir).st_mode), 0o700)
            for candidate in (db_p, f"{db_p}-wal", f"{db_p}-shm", cfg_p):
                if os.path.exists(candidate):
                    self.assertEqual(
                        stat.S_IMODE(os.stat(candidate).st_mode),
                        0o600,
                        f"Expected 0600 on {candidate}",
                    )

            # M-04: Simulate wheel install where repo/scripts/ does NOT exist
            hook_cmd, installer_cmd, _ = pkg_hooks.resolve_hook_commands(repo_root=os.path.join(td, "no_repo_scripts"))
            self.assertIn("-m agy_dashboard.hooks --run-stop-hook", hook_cmd)
            self.assertIn("-m agy_dashboard.hooks --apply", installer_cmd)

            with mock.patch("agy_dashboard.hooks.resolve_hook_commands", return_value=(hook_cmd, installer_cmd, hook_cmd)):
                rc_apply = pkg_hooks.main(["--hooks-file", hooks_p, "--apply"])
                self.assertEqual(rc_apply, 0)
                self.assertTrue(store._hook_status(0)["hooks_registered"])
                rc_uninst = pkg_hooks.main(["--hooks-file", hooks_p, "--uninstall"])
                self.assertEqual(rc_uninst, 0)
                self.assertFalse(store._hook_status(0)["hooks_registered"])


if __name__ == "__main__":
    unittest.main()
