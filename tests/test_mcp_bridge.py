"""Temporary bridge database and loopback HTTP integration tests."""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agy_dashboard.mcp_bridge import DEFAULT_DB, BridgeError, MCPBridge
from agy_dashboard.server import create_handler


SCHEMA = """
CREATE TABLE endpoints(id TEXT PRIMARY KEY, provider, label, availability, observed_at, metadata_json);
CREATE TABLE routes(source_id, target_id, capability, reason, verified_at, proof_level, PRIMARY KEY(source_id,target_id));
CREATE TABLE handoffs(id TEXT PRIMARY KEY, source_id, target_id, title, created_at, observed_at, status,
    current_attempt_id, attention_acked_at, goal TEXT DEFAULT 'PRIVATE', result_ref TEXT DEFAULT 'PRIVATE');
CREATE TABLE handoff_events(seq INTEGER PRIMARY KEY, event_id, handoff_id, attempt_id, producer,
    kind, occurred_at, received_at, evidence_ref, detail_json, UNIQUE(handoff_id, producer, event_id));
"""

class BridgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "bridge #1.db"
        self.now = 1_700_000_000
        self.bridge = MCPBridge(self.path, clock=lambda: self.now)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)

    def handoff(self, hid="ho-1", age=0, *, source="desktop:1", target="codex:b"):
        at = self.now - age
        with self.db:
            self.db.execute("INSERT INTO handoffs(id,source_id,target_id,title,created_at,observed_at,status,"
                            "current_attempt_id) VALUES(?,?,?,?,?,?,?,?)",
                            (hid, source, target, "Fixture", at, at, "completed", "try-1"))

    def event(self, kind, producer, *, hid="ho-1", attempt="try-1", eid=None, ref="receipt", payload=None):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO handoff_events(event_id,handoff_id,attempt_id,producer,"
                            "kind,occurred_at,received_at,evidence_ref,detail_json) VALUES(?,?,?,?,?,?,?,?,?)",
                            (eid or kind, hid, attempt, producer, kind, self.now - 2, self.now, ref,
                             json.dumps(payload or {"output": "PRIVATE"})))

    def item(self):
        return self.bridge.handoff("ho-1")["data"]["handoff"]

    def endpoints(self):
        with self.db:
            self.db.executemany("INSERT INTO endpoints VALUES(?,?,?,?,?,'PRIVATE')", [
                ("desktop:1", "gemini-desktop", "Desktop fixture", "offline", self.now),
                ("codex:a", "codex", "Same directory", "online", self.now),
                ("codex:b", "codex", "Same directory", "offline", self.now)])
            self.db.execute("INSERT INTO routes VALUES('gemini-desktop','codex','supported',"
                            "'fixture direction',?,'ack')", (self.now,))

    def test_default_path_uses_configured_data_directory(self):
        default_path = self.path.with_name("bridge.db")
        with closing(sqlite3.connect(default_path)) as db:
            db.executescript(SCHEMA)
        self.handoff()
        with patch.dict(os.environ, {"MCP_BRIDGE_DATA_DIR": str(self.path.parent)}):
            self.assertEqual(MCPBridge().path, default_path)
            self.assertEqual(MCPBridge().overview()["data"]["handoffs"], [])
            self.assertEqual(MCPBridge(self.path).overview()["data"]["handoffs"][0]["id"], "ho-1")
        with patch.dict(os.environ):
            os.environ.pop("MCP_BRIDGE_DB", None)
            os.environ.pop("MCP_BRIDGE_DATA_DIR", None)
            self.assertEqual(MCPBridge().path, DEFAULT_DB)

    def test_goal_text_is_excluded_from_all_title_surfaces(self):
        self.handoff(age=120)
        goal = "  Private fixture instructions for the receiver\r\nPrivate second line."

        def check_title(title, expected):
            with self.db:
                self.db.execute("UPDATE handoffs SET title=?, goal=?", (title, goal))
            overview = self.bridge.overview()["data"]
            detail = self.item()
            for record in (overview["handoffs"][0], overview["attention"][0], detail):
                self.assertEqual(record["title"], expected)
                self.assertNotIn("Private", json.dumps(record))

        for derived in (goal.strip().splitlines()[0], "Private fixture…", "Private fixture", "  "):
            check_title(derived, "ho-1")
        check_title("Public legacy title", "Public legacy title")
        self.db.execute("ALTER TABLE handoffs ADD COLUMN title_explicit INTEGER")
        check_title("Private synthesized title", "ho-1")
        self.db.execute("UPDATE handoffs SET title_explicit=0")
        check_title("Private synthesized title", "ho-1")
        self.db.execute("UPDATE handoffs SET title_explicit=1")
        check_title("  " + goal.strip().splitlines()[0], "ho-1")
        check_title(None, "ho-1")
        check_title("Public title sk-12345678901234", "Public title [REDACTED]")

    def test_paired_alias_receipts_and_results_use_current_target_and_attempt(self):
        self.endpoints()
        self.handoff()
        self.db.executescript("""
            CREATE TABLE pairs(pair_id TEXT PRIMARY KEY, source_provider, target_provider);
            ALTER TABLE handoffs ADD COLUMN pair_id TEXT;
            INSERT INTO pairs VALUES('pair-selected', 'gemini-desktop', 'codex');
            INSERT INTO pairs VALUES('pair-other', 'gemini-desktop', 'deepseek');
            UPDATE handoffs SET source_id='sender', target_id='worker', pair_id='pair-selected';
        """)
        self.event("dispatched", "bridge:coordinator")
        self.event("completed", "target:deepseek", eid="other-pair")
        self.event("completed", "target:codex:a", eid="other-instance")
        self.event("completed", "target:codex", attempt="try-0", eid="other-attempt")
        self.now += 60
        before = self.bridge.overview()["data"]
        self.assertEqual(before["attention"][0]["attention_reason"], "ack_timeout")
        self.assertEqual(before["metrics"]["capability_verified_count"], 0)
        self.assertIsNone(self.item()["result_ref"])
        self.event("acknowledged", "target:codex")
        overview = self.bridge.overview()["data"]
        self.assertEqual(overview["attention"], [])
        self.assertEqual(overview["handoffs"][0]["status"], "acknowledged")
        self.assertEqual(overview["metrics"]["capability_verified_count"], 1)
        detail = self.item()
        self.assertEqual((detail["source_provider"], detail["target_provider"]), ("gemini-desktop", "codex"))
        self.assertEqual((detail["ack_latency_sec"], detail["route"]["proof_level"]), (60, "ack"))
        self.assertEqual([e["event_id"] for e in detail["events"] if e["target_receipt"]], ["acknowledged"])
        self.event("running", "target:worker")
        self.assertEqual(self.item()["status"], "running")
        self.event("completed", "target:codex", payload={"result_ref": "paired-result"})
        self.event("completed", "target:worker", attempt="try-0", eid="later-old", payload={"result_ref": "old"})
        self.event("completed", "target:codex:a", eid="later-other", payload={"result_ref": "other"})
        detail = self.item()
        self.assertEqual((detail["status"], detail["result_ref"]), ("completed", "paired-result"))

    def test_empty_missing_unreadable_and_stale_recovery(self):
        missing = self.path.with_name("missing.db")
        snap = MCPBridge(missing).overview()
        self.assertEqual((snap["state"], snap["warnings"][0]["code"], snap["observed_at"]),
                         ("partial", "not_configured", None))
        self.assertFalse(missing.exists())
        self.endpoints()
        empty = self.bridge.overview()
        self.assertEqual((empty["state"], empty["data"]["handoffs"]), ("ok", []))
        self.assertEqual(len(empty["data"]["routes"]), 1)
        self.now += 10
        self.assertEqual(empty["revision"], self.bridge.overview()["revision"])
        with self.db:
            self.db.execute("ALTER TABLE routes RENAME TO unavailable")
        stale = self.bridge.overview()
        self.assertEqual((stale["state"], stale["observed_at"], stale["data"]),
                         ("stale", empty["observed_at"], empty["data"]))
        with self.assertRaises(BridgeError) as err:
            MCPBridge(self.path).overview()
        self.assertEqual(err.exception.status, 503)
        self.assertNotIn(str(self.path), str(err.exception))
        with self.db:
            self.db.execute("ALTER TABLE unavailable RENAME TO routes")
        self.assertEqual(self.bridge.overview()["revision"], empty["revision"])

    def test_target_evidence_same_instance_attempt_duplicates_and_late_events(self):
        self.endpoints()
        self.handoff()
        self.event("dispatched", "bridge:coordinator")
        self.now += 2
        self.event("completed", "source:desktop:1")
        self.event("completed", "target:codex:a", eid="wrong-instance")
        self.event("completed", "target:codex:b", attempt="old", eid="old-attempt")
        self.assertEqual(self.item()["status"], "dispatched")
        self.now += 60
        snap = self.bridge.overview()
        self.assertEqual(snap["data"]["attention"][0]["attention_reason"], "ack_timeout")
        self.event("acknowledged", "target:codex")
        self.event("acknowledged", "target:codex")
        accepted = self.item()
        self.assertEqual(accepted["ack_latency_sec"], 62)
        self.assertEqual(accepted["status"], "acknowledged")
        self.assertIn("未登记执行结果回执", accepted["next_step"])
        self.assertEqual(self.bridge.overview()["data"]["attention"], [])
        self.assertEqual(len([e for e in accepted["events"] if e["kind"] == "acknowledged"]), 1)
        self.event("completed", "target:codex:b", payload={"result_ref": "fixture-result", "output": "PRIVATE"})
        self.event("queued", "source:desktop:1", eid="late")
        item = self.item()
        self.assertEqual((item["status"], item["result_ref"]), ("completed", "fixture-result"))
        self.assertNotIn("PRIVATE", json.dumps(item))
        self.event("failed", "target:codex:b")
        self.assertEqual(self.bridge.handoff("ho-1")["state"], "partial")
        self.assertEqual(self.item()["status"], "conflict")
        with self.db:
            self.db.execute("UPDATE handoffs SET attention_acked_at = ?", (self.now,))
        self.assertFalse(self.item()["needs_attention"])
        self.assertEqual(self.item()["status"], "conflict")

    def test_metrics_all_rows_paged_alerts_and_time_boundaries(self):
        self.endpoints()
        self.handoff("oldest", age=86401)
        for i in range(51):
            self.handoff(f"recent-{i:02}", age=i + 60)
        snap = self.bridge.overview()
        data = snap["data"]
        self.assertEqual((len(data["handoffs"]), len(data["attention"])), (50, 50))
        self.assertEqual(data["attention"][0]["id"], "oldest")
        self.assertNotIn("oldest", [h["id"] for h in data["handoffs"]])
        self.assertEqual(data["metrics"]["attention_count"], 52)
        self.assertEqual(data["metrics"]["window_24h_total"], 51)
        self.assertEqual(data["metrics"]["capability_declared_count"], 1)
        self.assertEqual(data["metrics"]["capability_verified_count"], 0)
        self.assertEqual(len(self.bridge.overview(2)["data"]["attention"]), 2)
        self.event("completed", "target:codex", hid="oldest")
        self.assertEqual(self.bridge.overview(2)["data"]["metrics"]["capability_verified_count"], 1)
        snap = self.bridge.overview()
        self.now += 1
        self.assertEqual(snap["revision"], self.bridge.overview()["revision"])
        self.now += 86400
        self.assertEqual(self.bridge.overview()["data"]["metrics"]["window_24h_total"], 0)
        self.assertNotEqual(snap["revision"], self.bridge.overview()["revision"])

    def test_coverage_deduplicates_directions_and_requires_receipt_and_proof(self):
        self.endpoints()
        self.handoff()
        self.db.executemany("INSERT INTO routes VALUES(?,?,?,NULL,NULL,?)", [
            ("desktop:1", "codex:b", "supported", "dispatch"),
            ("codex", "gemini-desktop", "supported", "result"),
            ("codex", "codex", "supported", "result"),
            ("new-provider", "gemini-desktop", "supported", "result"),
            ("deepseek", "codex", "unsupported", "none"),
        ])
        self.db.commit()

        def coverage():
            metrics = self.bridge.overview()["data"]["metrics"]
            return metrics["capability_declared_count"], metrics["capability_verified_count"]

        self.event("dispatched", "bridge:coordinator")
        self.event("acknowledged", "source:desktop:1")
        self.event("failed", "bridge:adapter", ref="unsupported-direction")
        self.assertEqual(coverage(), (2, 0))
        self.event("acknowledged", "target:codex:b")
        self.assertEqual(coverage(), (2, 0))
        with self.db:
            self.db.execute("UPDATE routes SET proof_level='acknowledged' WHERE target_id='codex:b'")
        self.assertEqual(coverage(), (2, 1))
        self.handoff("ho-again")
        self.event("completed", "target:codex", hid="ho-again")
        self.assertEqual(coverage(), (2, 1))
        self.handoff("ho-reverse", source="codex:b", target="desktop:1")
        self.event("completed", "target:desktop:1", hid="ho-reverse")
        self.assertEqual(coverage(), (2, 2))

    def test_timeout_changes_revision_and_named_predispatch_failure(self):
        self.handoff()
        before = self.bridge.overview()
        self.now += 60
        after = self.bridge.overview()
        self.assertEqual(after["data"]["metrics"]["attention_count"], 1)
        self.assertNotEqual(before["revision"], after["revision"])
        self.event("failed", "bridge:adapter", ref="unsupported-direction")
        self.assertEqual(self.item()["attention_reason"], "dispatch_rejected")

    def test_readonly_wal_and_bounded_detail(self):
        self.db.execute("PRAGMA journal_mode=WAL")
        self.handoff()
        for i in range(205):
            self.event("running", "target:codex:b", eid=f"e-{i}")
        with patch("agy_dashboard.mcp_bridge.sqlite3.connect", wraps=sqlite3.connect) as connect:
            item = self.item()
            self.assertTrue(connect.call_args.args[0].endswith("?mode=ro"))
            self.assertTrue(connect.call_args.kwargs["uri"])
        self.assertEqual((item["status"], item["event_count"], len(item["events"])), ("running", 205, 200))
        self.assertEqual(item["events"][-1]["event_id"], "e-204")
        self.assertEqual(self.db.execute("SELECT count(*) FROM handoff_events").fetchone()[0], 205)

    def test_authenticated_http_routes_on_ephemeral_port(self):
        self.handoff()
        adapter = Mock(wraps=self.bridge)
        auth = Mock()
        auth.authorize_request.return_value = (True, 200, "", "loopback")
        handler = create_handler(SimpleNamespace(cli_dir=str(self.path.parent)), mcp_bridge=adapter,
                                 auth_manager=auth, mobile_gateway=object())
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def request(path, method="GET"):
                    with closing(HTTPConnection(*server.server_address, timeout=3)) as client:
                        client.request(method, path)
                        response = client.getresponse()
                        self.assertEqual(response.getheader("Content-Type").split(";")[0], "application/json")
                        return response.status, json.loads(response.read())

                prefix = "/api/mcp-bridge"
                for code in (401, 403):
                    auth.authorize_request.return_value = (False, code, "denied", "external")
                    self.assertEqual(request(prefix + "/overview")[0], code)
                    self.assertEqual(request(prefix + "/handoffs/ho-1")[0], code)
                adapter.overview.assert_not_called()
                adapter.handoff.assert_not_called()
                auth.authorize_request.return_value = (True, 200, "", "loopback")
                self.assertEqual(request(prefix + "/overview")[1]["data"]["handoffs"][0]["id"], "ho-1")
                self.assertEqual(request(prefix + "/handoffs/ho-1")[1]["data"]["handoff"]["status"], "queued")
                for suffix, code in [("", 404), ("/overview;", 404), ("/handoffs/absent", 404), ("/unknown", 404),
                                     ("/overview/extra", 404), ("/handoffs/x/y", 404), ("/handoffs/%2e%2e", 400),
                                     ("/handoffs/hi%2fmore", 400), ("/overview?attention_page=0", 400)]:
                    with self.subTest(suffix=suffix):
                        self.assertEqual(request(prefix + suffix)[0], code)
                self.assertEqual(request(prefix + "/overview", "POST")[0], 404)
                adapter.overview.side_effect = OSError("PRIVATE")
                code, payload = request(prefix + "/overview")
                self.assertEqual((code, payload["error"]), (503, "source_unavailable"))
                self.assertNotIn("PRIVATE", json.dumps(payload))
                self.assertEqual(request("/api/health")[0], 200)
            finally:
                server.shutdown()
                thread.join()
