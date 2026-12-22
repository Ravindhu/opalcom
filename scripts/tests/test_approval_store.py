import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import approval_store as ast  # noqa: E402


class ApprovalStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.audit = self.dir / "audit.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_safe_name_rejects_traversal_and_separators(self):
        for bad in ("../x", "a/b", "", "..", ".hidden", "x" * 200):
            with self.subTest(bad=bad), self.assertRaises(ast.ApprovalError):
                ast.safe_name(bad)
        self.assertEqual(ast.safe_name("awb_booking_20260822_SO-2001.json"), "awb_booking_20260822_SO-2001.json")

    def test_stage_pending_writes_pending_record_with_hash(self):
        path = ast.stage_pending(self.dir, "a.json", "test_action", {"x": 1})
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "PENDING")
        self.assertIsNone(record["approved_by"])
        self.assertEqual(len(record["payload_hash"]), 64)

    def test_decide_moves_pending_only_and_is_idempotent(self):
        path = ast.stage_pending(self.dir, "a.json", "t", {"x": 1})
        first = ast.decide(path, "APPROVED", actor_id="42", audit_path=self.audit)
        self.assertTrue(first["changed"])
        again = ast.decide(path, "APPROVED", actor_id="42", audit_path=self.audit)
        self.assertFalse(again["changed"])
        flip = ast.decide(path, "REJECTED", actor_id="43", audit_path=self.audit)
        self.assertFalse(flip["changed"])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "APPROVED")

    def test_decide_audits_actor_and_transition(self):
        path = ast.stage_pending(self.dir, "b.json", "t", {"x": 1})
        ast.decide(path, "REJECTED", actor_id="777", actor_name="promoter", audit_path=self.audit)
        entry = json.loads(self.audit.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(entry["to"], "REJECTED")
        self.assertEqual(entry["actor_id"], "777")
        self.assertIn("at", entry)

    def test_decide_rejects_unknown_target(self):
        path = ast.stage_pending(self.dir, "c.json", "t", {})
        with self.assertRaises(ast.ApprovalError):
            ast.decide(path, "EXECUTED", actor_id="1", audit_path=self.audit)

    def test_require_live_needs_flag_and_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ast.ApprovalError):
                ast.require_live(True)
        with mock.patch.dict(os.environ, {ast.LIVE_ENV: "1"}, clear=True):
            with self.assertRaises(ast.ApprovalError):
                ast.require_live(False)
            ast.require_live(True)

    def test_locked_update_is_atomic_and_returns_result(self):
        target = self.dir / "state.json"
        result = ast.locked_update_json(target, {}, lambda d: d.update({"k": 1}) or "done")
        self.assertEqual(result, "done")
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"k": 1})
        self.assertFalse(list(self.dir.glob("*.tmp")))


if __name__ == "__main__":
    unittest.main()
