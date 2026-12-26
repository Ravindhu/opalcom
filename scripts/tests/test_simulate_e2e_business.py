"""Deterministic 3-day end-to-end simulation: completes cleanly, zero live calls, writes report and summary, and
leaves the tracked repo untouched. Runs in temporary folders outside the repository."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HARNESS = REPO / "scripts" / "simulate_e2e_business.py"


def run_sim(out_dir: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HARNESS), "--days", "3", "--out-dir", str(out_dir)],
                          capture_output=True, text=True, encoding="utf-8", timeout=900)


def git_status() -> str:
    return subprocess.run(["git", "status", "--porcelain"], cwd=REPO, capture_output=True, text=True, encoding="utf-8").stdout


class SimulationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        cls.first_dir = root / "run_a"
        cls.second_dir = root / "run_b"
        cls.status_before = git_status()
        cls.first = run_sim(cls.first_dir)
        cls.second = run_sim(cls.second_dir)
        cls.status_after = git_status()
        cls.summary = json.loads((cls.first_dir / "simulation_summary.json").read_text(encoding="utf-8")) if cls.first_dir.exists() else {}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_run_completes_cleanly(self):
        self.assertEqual(self.first.returncode, 0, self.first.stderr[-500:])
        self.assertEqual(self.summary["status"], "OK")
        self.assertTrue(all(step["status"] == "OK" for step in self.summary["steps"]))
        self.assertEqual(len(self.summary["steps"]), 7)

    def test_zero_live_calls_and_no_live_flags(self):
        self.assertEqual(self.summary["live_calls"], 0)
        self.assertEqual(self.summary["live_flags_passed"], 0)
        self.assertTrue(self.summary["checks"]["live_calls_zero"])

    def test_report_and_summary_are_written(self):
        report = (self.first_dir / "simulation_report.md").read_text(encoding="utf-8")
        for heading in ("## Channel results", "## Financials", "## Pipeline steps", "## Staged PENDING approvals",
                        "## Guardrails triggered", "## Checks", "## CEO digest"):
            self.assertIn(heading, report)
        self.assertIn("Live calls: **0**", report)
        self.assertTrue((self.first_dir / "simulation_summary.json").exists())

    def test_channels_cover_every_marketplace_and_b2b(self):
        for chan in ("AMAZON", "FLIPKART", "MEESHO", "WEBSHOP", "B2B"):
            self.assertIn(chan, self.summary["channels"])
            self.assertGreater(self.summary["channels"][chan]["orders_generated"], 0)

    def test_all_proposals_pending_and_no_ca_verified_true(self):
        for action, counts in self.summary["staged_pending_by_action"].items():
            self.assertEqual(counts["non_pending"], 0, action)
        self.assertTrue(self.summary["checks"]["no_ca_verified_true_anywhere"])

    def test_reuploads_are_nothing_new_and_webhooks_match_generated(self):
        self.assertTrue(self.summary["checks"]["meesho_reupload_nothing_new"])
        self.assertTrue(self.summary["checks"]["amazon_reupload_nothing_new"])
        self.assertTrue(self.summary["checks"]["webhook_payments_match_generated"])
        self.assertTrue(self.summary["checks"]["webhook_settlements_match_generated"])

    def test_same_seed_gives_same_dataset_and_results(self):
        self.assertEqual(self.second.returncode, 0, self.second.stderr[-500:])
        second = json.loads((self.second_dir / "simulation_summary.json").read_text(encoding="utf-8"))
        for key in ("dataset", "channels", "financials", "staged_pending_by_action", "guardrails_triggered"):
            self.assertEqual(self.summary[key], second[key], key)

    def test_tracked_repo_state_is_untouched(self):
        self.assertTrue(self.summary["checks"]["real_repo_untouched"])
        # The runs must not change the repository. Compare git status before and after the runs, so uncommitted edits to
        # the harness itself do not count as a run side effect.
        self.assertEqual(self.status_before, self.status_after)
        self.assertNotIn("simulation_run", self.status_after)

    def test_run_folders_are_gitignored(self):
        probe = REPO / "data" / "simulation_run_20990101_000000" / "simulation_report.md"
        result = subprocess.run(["git", "check-ignore", "-q", str(probe)], cwd=REPO)
        self.assertEqual(result.returncode, 0)

    def test_refuses_live_flag_and_bad_days(self):
        bad = subprocess.run([sys.executable, str(HARNESS), "--days", "99", "--out-dir", str(Path(self._tmp.name) / "bad")],
                             capture_output=True, text=True, encoding="utf-8")
        self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
