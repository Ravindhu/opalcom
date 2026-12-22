import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import run_engine as eng  # noqa: E402

FIXTURES = SCRIPTS / "tests" / "fixtures"


class WiringTests(unittest.TestCase):
    def test_full_cycle_order_respects_dependencies(self):
        names = [n for n, _ in eng.build_full_cycle_steps(FIXTURES, None, None, False, dry_run=True)]
        self.assertLess(names.index("cod-firewall"), names.index("shiprocket-stage"))
        self.assertLess(names.index("email-fetch"), names.index("ceo-digest"))
        self.assertEqual(names[-2:], ["ceo-digest", "execute-approved"])  # executor is the final step, dry-run in the cycle

    def test_dry_run_full_cycle_has_no_errors_on_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            steps = eng.build_full_cycle_steps(FIXTURES, None, Path(tmp), False, dry_run=True)
            results = eng.run_full_cycle(steps)
            errors = {k: v for k, v in results.items() if v.get("status") == "ERROR"}
            self.assertEqual(errors, {})
            self.assertEqual(results["cod-firewall"]["status"], "OK")
            self.assertEqual(results["bank-od"]["status"], "OK")
            self.assertEqual(results["dead-stock"]["status"], "OK")
            self.assertEqual(results["email-fetch"]["status"], "OK")

    def test_live_email_skipped_in_full_cycle(self):
        step = eng.email_step(dry_run=False, staging_dir=None)
        self.assertEqual(step({})["status"], "SKIPPED")

    def test_missing_inputs_skip_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            results = eng.run_full_cycle(eng.build_full_cycle_steps(Path(tmp), None, Path(tmp), False, dry_run=True))
            for name in ("cod-firewall", "shiprocket-stage", "ad-margin", "bank-od", "dead-stock", "wave-picker"):
                self.assertEqual(results[name]["status"], "SKIPPED", name)


if __name__ == "__main__":
    unittest.main()
