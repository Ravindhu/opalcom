import json
import sys
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import ai_cost_governor as gov  # noqa: E402
import log_ai_usage as usage  # noqa: E402
import send_digest as digest  # noqa: E402

CONFIG = SCRIPTS / "config" / "ai_governor.json"
IST = ZoneInfo("Asia/Kolkata")
WHEN = datetime(2026, 12, 18, 9, 30, tzinfo=IST)


class UsageLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "usage_log.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_first_call_creates_standard_schema(self):
        usage.record_call(model="claude-haiku-5-5", input_tokens=1000, output_tokens=200,
                          cost_inr="0.42", usage_path=self.path, config_path=CONFIG, when=WHEN)
        log = json.loads(self.path.read_text(encoding="utf-8"))
        day = log["2026-12-18"]
        self.assertEqual(day["spend_inr"], 0.42)
        self.assertEqual(day["calls"][0]["model"], "claude-haiku-5-5")
        self.assertEqual(day["calls"][0]["input_tokens"], 1000)
        self.assertEqual(set(day["calls"][0]), {"timestamp", "model", "input_tokens", "output_tokens", "cost_inr"})

    def test_calls_accumulate_spend(self):
        for cost in ("50.00", "30.25"):
            usage.record_call(model="claude-sonnet-5-5", input_tokens=1, output_tokens=1,
                              cost_inr=cost, usage_path=self.path, config_path=CONFIG, when=WHEN)
        day = json.loads(self.path.read_text(encoding="utf-8"))["2026-12-18"]
        self.assertEqual(day["spend_inr"], 80.25)
        self.assertEqual(len(day["calls"]), 2)

    def test_dry_run_writes_nothing(self):
        result = usage.record_call(model="claude-haiku-5-5", input_tokens=1, output_tokens=1,
                                   cost_inr="1.00", usage_path=self.path, config_path=CONFIG, when=WHEN, dry_run=True)
        self.assertFalse(self.path.exists())
        self.assertTrue(result["dry_run"])
        self.assertIsNone(result["written_to"])

    def test_unknown_model_and_negative_values_rejected(self):
        with self.assertRaises(ValueError):
            usage.make_call("gpt-x", 1, 1, Decimal("1"), WHEN)
        with self.assertRaises(ValueError):
            usage.make_call("claude-haiku-5-5", -1, 1, Decimal("1"), WHEN)
        with self.assertRaises(ValueError):
            usage.make_call("claude-haiku-5-5", 1, 1, Decimal("-0.01"), WHEN)

    def test_governor_reads_new_schema_and_halts_at_85_percent(self):
        for cost in ("127.50",):
            usage.record_call(model="claude-opus-5-5", input_tokens=1, output_tokens=1,
                              cost_inr=cost, usage_path=self.path, config_path=CONFIG, when=WHEN)
        state = gov.status(WHEN.date(), usage_path=self.path, config_path=CONFIG)
        self.assertEqual(state["spend_today_inr"], "127.50")
        self.assertEqual(state["state"], "HALT_NON_CRITICAL")
        self.assertEqual(state["calls_today"], 1)

    def test_governor_accepts_legacy_string_spend(self):
        self.path.write_text(json.dumps({"2026-12-18": {"spend_inr": "12.50"}}), encoding="utf-8")
        state = gov.status(WHEN.date(), usage_path=self.path, config_path=CONFIG)
        self.assertEqual(state["spend_today_inr"], "12.50")


class DigestDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "last_digest.txt"
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()

    def _sender(self, token, payload):
        self.sent.append((token, payload))

    def test_dry_run_logs_and_never_sends(self):
        result = digest.deliver(["line"], dry_run=True, token="123:REAL", chat_id="42",
                                sender=self._sender, digest_file=self.file, when=WHEN)
        self.assertEqual(result["status"], "LOGGED")
        self.assertEqual(self.sent, [])
        self.assertIn("CEO Digest 18 Dec 2026", self.file.read_text(encoding="utf-8"))

    def test_placeholder_credentials_log_without_failing(self):
        result = digest.deliver(["line"], dry_run=False, token="CHANGE_ME_telegram_bot_token", chat_id="42",
                                sender=self._sender, digest_file=self.file, when=WHEN)
        self.assertEqual(result["status"], "LOGGED")
        self.assertEqual(self.sent, [])

    def test_blank_credentials_log_without_failing(self):
        result = digest.deliver(["line"], dry_run=False, token="", chat_id="",
                                sender=self._sender, digest_file=self.file, when=WHEN)
        self.assertEqual(result["status"], "LOGGED")

    def test_real_credentials_send(self):
        result = digest.deliver(["line"], dry_run=False, token="123:REAL", chat_id="42",
                                sender=self._sender, digest_file=self.file, when=WHEN)
        self.assertEqual(result["status"], "SENT")
        self.assertEqual(self.sent[0][1]["chat_id"], "42")

    def test_send_failure_reports_class_only_and_hides_token(self):
        def failing(token, payload):
            raise RuntimeError(f"boom at https://api.telegram.org/bot{token}/sendMessage")
        result = digest.deliver(["line"], dry_run=False, token="123:SECRET", chat_id="42",
                                sender=failing, digest_file=self.file, when=WHEN)
        self.assertEqual(result, {"status": "SEND_FAILED", "error": "RuntimeError", "file": str(self.file)})
        self.assertNotIn("SECRET", json.dumps(result))

    def test_placeholder_detection(self):
        self.assertTrue(digest.is_placeholder(None))
        self.assertTrue(digest.is_placeholder("your_token_here"))
        self.assertTrue(digest.is_placeholder("CHANGE_ME_x"))
        self.assertFalse(digest.is_placeholder("123456:AAEabc"))


if __name__ == "__main__":
    unittest.main()
