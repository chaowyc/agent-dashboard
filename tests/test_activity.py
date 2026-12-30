import tempfile
import unittest

from agy_dashboard.activity import collect_activity, external_activity
from agy_dashboard.codex_activity import probe_codex


class ActivityTests(unittest.TestCase):
    def test_codex_evidence_and_command_privacy(self):
        nodes = {sid: dict(is_active=True, root_id="root", title=sid, last_active_epoch=123)
                 for sid in ("root", "writer", "worker", "wait", "recent")}
        live = {"threads": {sid: dict(status="active", flags=flags, subagent=True)
                            for sid, flags in [("worker", []), ("wait", ["waitingOnApproval"])]},
                "commands": [("worker", "42")]}
        rows = external_activity("Codex", nodes, {"writer", "root"}, 150, live)
        for group, expected in dict(online="root", workers="worker", approvals="wait", recent="recent").items():
            self.assertEqual([item["id"] for item in rows[group]], [expected])
        self.assertEqual(rows["commands"][0]["root_id"], "root")
        self.assertIn("#42", rows["commands"][0]["event"])
        with tempfile.TemporaryDirectory() as empty:
            self.assertFalse(probe_codex(empty)["commands_complete"])

    def test_deepseek_requires_lock_and_unfinished_turn(self):
        nodes = {sid: dict(root_id="root", is_active=True, turn_running=sid != "done")
                 for sid in ("child", "unlocked", "done")}
        rows = external_activity("DeepSeek", nodes, {"child", "done"}, 150)
        self.assertEqual([row["id"] for row in rows["workers"]], ["child"])
        self.assertEqual([row["id"] for row in rows["recent"]], ["unlocked"])

    def test_agy_deduplicates_pending_excludes_offline_and_waiting_workers(self):
        meta = {sid: dict(parent_conversation_id=parent, status="CASCADE_RUN_STATUS_RUNNING") for sid, parent in
                [("child", "root"), ("pending", "root"), ("orphan", "gone")]}
        approval = dict(conv_id="pending", root_id="root", title="worker", tool_name="shell", surfaced_at=111)
        agy = dict(meta_map=meta, ann_map={}, active_locks={"root"}, pending_approvals=[approval, approval],
                   find_root=lambda sid: meta.get(sid, {}).get("parent_conversation_id", sid))
        rows = collect_activity(agy, {}, {}, 150)
        for group, expected in [("workers", "child"), ("online", "root"), ("approvals", "pending")]:
            self.assertEqual([row["id"] for row in rows[group]], [expected])
        self.assertFalse(rows["codex_commands_complete"])
