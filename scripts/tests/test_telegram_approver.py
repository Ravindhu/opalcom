import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import telegram_approver as tg  # noqa: E402
from approval_store import stage_pending, load_record  # noqa: E402

CHAT, USER = "111111", "222222"


class BotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.staging = self.d / "staging"
        self.staging.mkdir()
        self.state = self.d / "state.json"
        self.p = stage_pending(self.staging, "awb_booking_SO-1.json", "shiprocket_awb_booking", {"so_no": "SO-1"})
        self.audit = self.d / "audit.jsonl"
        patcher = mock.patch("approval_store.AUDIT_PATH", self.audit)  # never write the real audit log from tests
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def msg(self, text, uid=1, chat=CHAT, user=USER):
        return {"update_id": uid, "message": {"chat": {"id": int(chat)}, "from": {"id": int(user)}, "text": text}}

    def cb(self, data, uid=2, chat=CHAT, user=USER):
        return {"update_id": uid, "callback_query": {"id": "cb", "from": {"id": int(user)}, "data": data,
                                                       "message": {"chat": {"id": int(chat)}}}}

    def handle(self, update):
        return tg.handle_update(update, staging_dir=self.staging, chat_id=CHAT, users={USER})

    def test_parse_command(self):
        self.assertEqual(tg.parse_command("/approve  X "), ("/approve", "X"))
        self.assertEqual(tg.parse_command("/pending@mybot"), ("/pending", ""))
        self.assertEqual(tg.parse_command(""), ("", ""))

    def test_unauthorised_chat_or_user_changes_nothing(self):
        r1 = self.handle(self.msg("/approve awb_booking_SO-1", chat="999999"))
        r2 = self.handle(self.msg("/approve awb_booking_SO-1", user="333333"))
        self.assertEqual(r1["action"], "REFUSED_UNAUTHORISED")
        self.assertEqual(r2["action"], "REFUSED_UNAUTHORISED")
        self.assertEqual(load_record(self.p)["status"], "PENDING")

    def test_approve_and_reject_change_status_only(self):
        self.handle(self.msg("/approve awb_booking_SO-1"))
        record = load_record(self.p)
        self.assertEqual(record["status"], "APPROVED")
        self.assertEqual(record["payload"], {"so_no": "SO-1"})  # execution is not triggered by approval

    def test_once_approved_reject_is_refused(self):
        self.handle(self.msg("/approve awb_booking_SO-1"))
        r = self.handle(self.msg("/reject awb_booking_SO-1", uid=5))
        self.assertEqual(r["action"], "NO_CHANGE")
        self.assertEqual(load_record(self.p)["status"], "APPROVED")

    def test_callback_button_approves(self):
        r = self.handle(self.cb("approve:awb_booking_SO-1"))
        self.assertEqual(r["action"], "APPROVED")
        self.assertEqual(r["callback_id"], "cb")

    def test_path_traversal_id_is_refused(self):
        r = self.handle(self.msg("/approve ../../etc/passwd"))
        self.assertEqual(r["action"], "REFUSED")

    def test_pending_lists_only_pending(self):
        other = stage_pending(self.staging, "other.json", "t", {})
        self.handle(self.msg("/approve other"))
        r = self.handle(self.msg("/pending", uid=7))
        self.assertIn("awb_booking_SO-1", r["reply"])
        self.assertNotIn("other", r["reply"])

    def test_batch_duplicates_processed_once_and_replay_is_noop(self):
        updates = [self.msg("/approve awb_booking_SO-1", uid=10), self.msg("/approve awb_booking_SO-1", uid=10)]
        out = tg.process_updates(updates, staging_dir=self.staging, chat_id=CHAT, users={USER}, state_path=self.state)
        self.assertEqual(out["processed"], 1)
        again = tg.process_updates(updates, staging_dir=self.staging, chat_id=CHAT, users={USER}, state_path=self.state)
        self.assertEqual(again["processed"], 0)
        self.assertEqual(again["duplicates_skipped"], 2)

    def test_audit_records_user_and_transition(self):
        tg.process_updates([self.msg("/approve awb_booking_SO-1", uid=20)], staging_dir=self.staging,
                           chat_id=CHAT, users={USER}, state_path=self.state)
        lines = [json.loads(x) for x in self.audit.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(x.get("to") == "APPROVED" and x.get("actor_id") == USER for x in lines))

    def test_empty_allowlist_refuses_everyone(self):
        with mock.patch.dict(os.environ, {"TELEGRAM_ALLOWED_USER_IDS": "", "TELEGRAM_CHAT_ID": CHAT}, clear=True):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = tg.run(["--staging-dir", str(self.staging), "--state", str(self.state),
                               "--updates-file", str(tg.FIXTURE)])
        self.assertEqual(code, 3)

    def test_live_requires_env_flag(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            code = tg.run(["--live", "--staging-dir", str(self.staging), "--state", str(self.state)])
        self.assertEqual(code, 3)

    def test_fixture_run_dry_run_is_ok(self):
        with mock.patch.dict(os.environ, {"TELEGRAM_ALLOWED_USER_IDS": USER, "TELEGRAM_CHAT_ID": CHAT}, clear=True):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = tg.run(["--staging-dir", str(self.staging), "--state", str(self.state), "--updates-file", str(tg.FIXTURE)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["dry_run"], True)


if __name__ == "__main__":
    unittest.main()
