import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import ai_cost_governor as gov  # noqa: E402
import run_engine as eng  # noqa: E402


def _boom(_results):
    raise ValueError("simulated module failure")


class FullCycleIsolationTests(unittest.TestCase):
    def test_one_module_error_does_not_block_others(self):
        steps = [
            ("broken", _boom),
            ("healthy", lambda r: {"status": "OK"}),
            ("also-healthy", lambda r: {"status": "OK", "value": 2}),
        ]
        results = eng.run_full_cycle(steps)
        self.assertEqual(results["broken"]["status"], "ERROR")
        self.assertIn("simulated module failure", results["broken"]["error"])
        self.assertEqual(results["healthy"]["status"], "OK")
        self.assertEqual(results["also-healthy"]["value"], 2)

    def test_digest_reports_errors_and_skips(self):
        lines = eng.digest_lines({
            "flipkart-orders": {"status": "SKIPPED", "reason": "no files"},
            "tds-msme": {"status": "ERROR", "error": "ValueError: boom"},
        })
        self.assertTrue(any("skipped" in line for line in lines))
        self.assertTrue(any("ERROR ValueError: boom" in line for line in lines))
        self.assertIn("Telegram/WhatsApp delivery is not built", lines[-1])

    def test_live_mode_refused_for_full_cycle(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = eng.run(["--dry-run", "--live", "--mode", "full-cycle"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(buf.getvalue())["status"], "REFUSED")


class AiCostGovernorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.config = SCRIPTS / "config" / "ai_governor.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _log(self, spend):
        path = self.dir / "usage_log.json"
        path.write_text(json.dumps({"2026-12-18": {"spend_inr": spend}}), encoding="utf-8")
        return path

    def test_missing_log_reports_zero_spend(self):
        result = gov.status(date(2026, 12, 18), usage_path=self.dir / "absent.json", config_path=self.config)
        self.assertEqual(result["log"], "NO_LOG")
        self.assertEqual(result["spend_today_inr"], "0.00")
        self.assertEqual(result["state"], "OK")

    def test_halt_threshold_is_85_percent_of_cap(self):
        at_threshold = gov.status(date(2026, 12, 18), usage_path=self._log("127.50"), config_path=self.config)
        below = gov.status(date(2026, 12, 18), usage_path=self._log("127.49"), config_path=self.config)
        self.assertEqual(at_threshold["halt_at_inr"], "127.50")
        self.assertEqual(at_threshold["state"], "HALT_NON_CRITICAL")
        self.assertEqual(below["state"], "OK")

    def test_other_days_are_ignored(self):
        path = self.dir / "usage_log.json"
        path.write_text(json.dumps({"2026-12-17": {"spend_inr": "500"}}), encoding="utf-8")
        result = gov.status(date(2026, 12, 18), usage_path=path, config_path=self.config)
        self.assertEqual(result["spend_today_inr"], "0.00")


if __name__ == "__main__":
    unittest.main()
