"""Unit & integration tests for optional standalone `~/.local/bin/agy-map`."""

from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import json
import os
import pty
import select
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import termios
import time
import unittest
from pathlib import Path

AGY_MAP_BIN = (
    os.environ.get("AGY_MAP_BIN")
    or shutil.which("agy-map")
    or os.path.expanduser("~/.local/bin/agy-map")
)


def load_agy_map_module():
    loader = importlib.machinery.SourceFileLoader("agy_map_mod", AGY_MAP_BIN)
    spec = importlib.util.spec_from_loader("agy_map_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules["agy_map_mod"] = mod
    loader.exec_module(mod)
    return mod


def build_fake_cli_dir(root: Path, *, live_cids: tuple[str, ...] = (), lock_holders: list | None = None) -> dict[str, str]:
    cli = root / "antigravity-cli"
    (cli / "presence").mkdir(parents=True, exist_ok=True)
    (cli / "annotations").mkdir(parents=True, exist_ok=True)
    db_path = cli / "conversation_summaries.db"

    cid_main = "11111111-2222-3333-4444-aaaaaaaaaaaa"
    cid_other = "99999999-8888-7777-6666-bbbbbbbbbbbb"
    cid_sub = "cccccccc-1111-2222-3333-dddddddddddd"

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT,
            preview TEXT,
            step_count INTEGER,
            last_modified_time TEXT,
            workspace_uris TEXT,
            status TEXT,
            parent_conversation_id TEXT,
            nesting_depth INTEGER,
            agent_name TEXT,
            app_data_dir TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cid_main,
            "Demo Project Main",
            "Run experiment",
            12,
            "2026-12-05T15:00:00Z",
            json.dumps(["file:///workspace/demo-project"]),
            "RUNNING",
            "",
            0,
            "antigravity",
            "antigravity-cli",
        ),
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cid_other,
            "Other Project",
            "Inspect server",
            4,
            "2026-12-05T14:00:00Z",
            json.dumps(["file:///workspace/other-repo"]),
            "DONE",
            "",
            0,
            "antigravity",
            "antigravity-cli",
        ),
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cid_sub,
            "Helper Subagent",
            "Check logs",
            3,
            "2026-12-05T15:01:00Z",
            json.dumps(["file:///workspace/demo-project"]),
            "DONE",
            cid_main,
            1,
            "research",
            "antigravity-cli",
        ),
    )
    conn.commit()
    conn.close()

    # Custom pbtxt title with escaped UTF-8 Chinese
    ann_path = cli / "annotations" / f"{cid_main}.pbtxt"
    ann_path.write_text('title: "\\350\\256\\272\\346\\226\\207\\344\\270\\273\\347\\272\\277"\npinned: true\n', encoding="utf-8")

    # Populate transcripts
    main_logs = cli / "brain" / cid_main / ".system_generated" / "logs"
    main_logs.mkdir(parents=True, exist_ok=True)
    main_tp = main_logs / "transcript.jsonl"
    main_full = main_logs / "transcript_full.jsonl"

    steps_main = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-05T14:50:00Z",
            "content": "<USER_REQUEST>\n帮我看下 `src/main.py` 为什么报错 <div>tag</div>\n</USER_REQUEST>\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-05T14:50:02Z",
            "model": "gemini-4-hydrogen-xhigh",
            "input_tokens": 12000,
            "cache_read_tokens": 48000,
            "output_tokens": 350,
            "tool_calls": [
                {"name": "read_file", "args": {"Path": '"/workspace/demo-project/src/main.py"'}},
                {"name": "run_command", "args": {"CommandLine": '"pytest -q tests/test_a.py sk-abcdefghijklmnop123456"'}},
            ],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "ERROR",
            "created_at": "2026-12-05T14:50:05Z",
            "content": "Command exited with code 2.\nTraceback:\nModuleNotFoundError: foo",
            "truncated_fields": ["content"],
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-05T14:50:10Z",
            "model": "gemini-4-hydrogen-xhigh",
            "input_tokens": 1500,
            "cache_read_tokens": 62000,
            "output_tokens": 420,
            "content": "已定位问题，需要修改 `src/main.py`。",
        },
        {
            "step_index": 4,
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "status": "DONE",
            "created_at": "2026-12-05T14:52:00Z",
            "content": "# Resuming from a compaction\nSummary of previous steps.",
        },
        {
            "step_index": 5,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-05T14:55:00Z",
            "content": "<USER_REQUEST>\n修好它并补测\n</USER_REQUEST>",
        },
        {
            "step_index": 6,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-05T14:55:03Z",
            "model": "gemini-4-argon-high",
            "input_tokens": 8000,
            "cache_read_tokens": 16000,
            "output_tokens": 900,
            "tool_calls": [
                {"name": "edit_file", "args": {"Path": '"/workspace/demo-project/src/main.py"'}},
            ],
        },
        {
            "step_index": 7,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-05T14:55:12Z",
            "model": "gemini-4-argon-high",
            "input_tokens": 900,
            "cache_read_tokens": 25000,
            "output_tokens": 600,
            "content": "已修复完成 [main.py](file:///workspace/demo-project/src/main.py)。",
        },
    ]
    main_tp.write_text("\n".join(json.dumps(s) for s in steps_main) + "\n", encoding="utf-8")

    steps_full = list(steps_main)
    steps_full[2] = dict(steps_main[2], content="FULL TRACEBACK LINE 1\nModuleNotFoundError: exact_full_detail")
    main_full.write_text("\n".join(json.dumps(s) for s in steps_full) + "\n", encoding="utf-8")

    for cid in (cid_other, cid_sub):
        ldir = cli / "brain" / cid / ".system_generated" / "logs"
        ldir.mkdir(parents=True, exist_ok=True)
        (ldir / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-05T14:00:00Z",
                    "content": f"<USER_REQUEST>\nPrompt for {cid[:6]}\n</USER_REQUEST>",
                }
            )
            + "\n",
            encoding="utf-8",
        )

    for cid in live_cids:
        lp = cli / "presence" / f"{cid}.lock"
        fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if lock_holders is not None:
            lock_holders.append(fd)

    return {"cli": str(cli), "main": cid_main, "other": cid_other, "sub": cid_sub}


@unittest.skipUnless(
    os.path.isfile(AGY_MAP_BIN),
    "optional standalone agy-map script not installed",
)
class AgyMapTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_agy_map_module()

    def test_cjk_display_width_and_wrapping(self) -> None:
        m = self.mod
        self.assertEqual(m.display_width("中文abc"), 7)
        trunc = m.truncate_display("中文测试长标题内容", 8)
        self.assertLessEqual(m.display_width(trunc), 8)
        self.assertTrue(trunc.endswith(".."))
        wrapped = m.wrap_display("写个独立的窄边tmux导览工具", 8)
        for line in wrapped:
            self.assertLessEqual(m.display_width(line), 8)

    def test_extract_user_preserves_html_tags_and_redacts_secrets(self) -> None:
        m = self.mod
        raw = "<USER_REQUEST>\nCheck <div>hello</div> with sk-1234567890abcdef123456\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignore</ADDITIONAL_METADATA>"
        summary, full = m.extract_user_text(raw)
        self.assertIn("<div>hello</div>", summary)
        self.assertIn("[REDACTED]", full)
        self.assertNotIn("sk-1234567890", full)
        self.assertNotIn("ignore", full)

    def test_incremental_tailing_compaction_and_truncation_reset(self) -> None:
        m = self.mod
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tp = root / "transcript.jsonl"
            full_p = root / "transcript_full.jsonl"
            tailer = m.TranscriptTailer(str(tp), str(full_p))

            # Partial trailing line must not advance offset prematurely
            first_obj = {
                "step_index": 0,
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-05T14:50:00Z",
                "content": "<USER_REQUEST>\n第一问\n</USER_REQUEST>",
            }
            partial_second = '{"step_index":1,"type":"PLANNER_RESPONSE"'
            tp.write_text(json.dumps(first_obj) + "\n" + partial_second, encoding="utf-8")
            self.assertTrue(tailer.poll())
            self.assertEqual(len(tailer.turns), 1)
            self.assertEqual(len(tailer.steps), 1)

            # Complete the second line
            second_obj = {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-05T14:50:02Z",
                "model": "gemini-4-hydrogen-medium",
                "input_tokens": 5000,
                "cache_read_tokens": 10000,
                "output_tokens": 200,
                "tool_calls": [{"name": "edit_file", "args": {"Path": '"/tmp/foo.py"'}}],
            }
            tp.write_text(json.dumps(first_obj) + "\n" + json.dumps(second_obj) + "\n", encoding="utf-8")
            self.assertTrue(tailer.poll())
            self.assertEqual(len(tailer.turns), 1)
            self.assertEqual(tailer.turns[0].files_edited, ["/tmp/foo.py"])
            self.assertEqual(tailer.turns[0].last_ctx_tok, 15000)

            # Rewind / shrink reset
            tp.write_text(json.dumps(first_obj) + "\n", encoding="utf-8")
            self.assertTrue(tailer.poll())
            self.assertEqual(len(tailer.steps), 1)
            self.assertEqual(tailer.turns[0].files_edited, [])

    def test_store_live_lock_workspace_matching_and_pbtxt(self) -> None:
        m = self.mod
        holders: list[int] = []
        try:
            with tempfile.TemporaryDirectory() as td:
                info = build_fake_cli_dir(Path(td), live_cids=("11111111-2222-3333-4444-aaaaaaaaaaaa",), lock_holders=holders)
                store = m.AgyStore(cli_dir=info["cli"])

                # Subagents excluded by default
                sessions = store.list_sessions(target_cwd="/workspace/demo-project")
                cids = [s.cid for s in sessions]
                self.assertEqual(cids[0], info["main"])
                self.assertNotIn(info["sub"], cids)
                self.assertTrue(sessions[0].is_live)
                self.assertEqual(sessions[0].title, "论文主线")

                # Subagents included when enabled
                with_sub = store.list_sessions(target_cwd="/workspace/demo-project", include_subagents=True)
                self.assertIn(info["sub"], [s.cid for s in with_sub])
        finally:
            for fd in holders:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                except OSError:
                    pass

    def test_snapshot_renderer_and_filters_at_narrow_width(self) -> None:
        m = self.mod
        with tempfile.TemporaryDirectory() as td:
            info = build_fake_cli_dir(Path(td))
            store = m.AgyStore(cli_dir=info["cli"])
            sess, _, _ = m.resolve_target_session(store, fallback_cwd="/workspace/demo-project")
            self.assertIsNotNone(sess)
            tailer = m.TranscriptTailer(sess.transcript_path, sess.full_transcript_path)
            tailer.poll()
            self.assertEqual(len(tailer.turns), 2)
            self.assertTrue(tailer.turns[1].has_compaction_before)
            self.assertEqual(tailer.turns[0].errors[0].startswith("exit 2:"), True)

            # Lazy full transcript fetch on truncated error step
            full_txt = tailer.fetch_full_step_content(tailer.steps[2])
            self.assertIn("exact_full_detail", full_txt)

            for vmode in ("cards", "compact", "steps"):
                st = m.AppState(view_mode=vmode, target_cwd="/workspace/demo-project")
                lines = m.render_text_snapshot(sess, tailer.turns, tailer.steps, st, width=28, height=26)
                self.assertEqual(len(lines), 26)
                for ln in lines:
                    self.assertEqual(m.display_width(ln), 28, f"width mismatch in {vmode}: {ln!r}")

            st_err = m.AppState(errors_only=True, target_cwd="/workspace/demo-project")
            self.assertEqual(len(m.filter_turns(tailer.turns, st_err)), 1)

            st_q = m.AppState(search_query="修好", target_cwd="/workspace/demo-project")
            self.assertEqual([t.turn_num for t in m.filter_turns(tailer.turns, st_q)], [2])

    def test_cli_once_and_json_and_pty_curses_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            info = build_fake_cli_dir(Path(td))
            # --once
            proc = subprocess.run(
                [AGY_MAP_BIN, "--cli-dir", info["cli"], "--cwd", "/workspace/demo-project", "--once", "-W", "30", "-H", "22"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out_lines = proc.stdout.splitlines()
            self.assertEqual(len(out_lines), 22)
            self.assertIn("COMPACT", proc.stdout)
            self.assertIn("demo-project", out_lines[0])

            # --json
            proc_j = subprocess.run(
                [AGY_MAP_BIN, "--cli-dir", info["cli"], "--cwd", "/workspace/demo-project", "--json"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(proc_j.returncode, 0, proc_j.stderr)
            data = json.loads(proc_j.stdout)
            self.assertEqual(data["session"]["cid"], info["main"])
            self.assertEqual(len(data["turns"]), 2)

            # Interactive curses smoke test via PTY (launch at 30x24, send view/search/detail/sessions then 'q')
            master_fd, slave_fd = pty.openpty()
            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 30, 0, 0))
            env = dict(os.environ)
            env["TERM"] = "xterm-256color"
            env["LINES"] = "24"
            env["COLUMNS"] = "30"
            p = subprocess.Popen(
                [AGY_MAP_BIN, "--cli-dir", info["cli"], "--cwd", "/workspace/demo-project"],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                close_fds=True,
            )
            os.close(slave_fd)
            buf = b""

            def drain() -> None:
                nonlocal buf
                while select.select([master_fd], [], [], 0.03)[0]:
                    try:
                        chunk = os.read(master_fd, 65536)
                        if not chunk:
                            break
                        buf += chunk
                    except OSError:
                        break

            try:
                time.sleep(0.35)
                drain()
                for seq in (b"m", b"m", b"p", b"/", "修好".encode("utf-8"), b"\r", b"\x1b", b"\r", b"j", b"q", b"t", b"q", b"q"):
                    os.write(master_fd, seq)
                    time.sleep(0.10)
                    drain()
                deadline = time.time() + 4.0
                while p.poll() is None and time.time() < deadline:
                    drain()
                    time.sleep(0.04)
                drain()
                rc = p.poll()
            finally:
                os.close(master_fd)
                if p.poll() is None:
                    p.kill()
            self.assertEqual(rc, 0, buf.decode("utf-8", errors="replace"))
            decoded = buf.decode("utf-8", errors="replace")
            self.assertIn("demo-project", decoded)
            self.assertIn("(1)", decoded)


if __name__ == "__main__":
    unittest.main()
