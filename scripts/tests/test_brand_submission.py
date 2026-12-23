"""Brand Registry live path: readiness gates, summary-only body, and executor behaviour (fake transport, no network)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import approval_store as aps  # noqa: E402
import brand_registry_filing as brf  # noqa: E402
import execute_approved as ea  # noqa: E402
from approval_store import APPROVED, decide, load_record, stage_pending  # noqa: E402

READY = {"action": "brand_registry_filing", "as_of": "2026-12-23", "brand_name": "Opalcom", "marketplaces": ["amazon_in"],
         "ready_for_submission": True, "blockers": [], "placeholder_fields": [], "live_effect": "none",
         "live_submission": "NOT_BUILT",
         "documents": [{"key": "trademark_certificate", "label": "TM", "status": "PRESENT", "files": ["trademark_certificate.pdf"]}]}
GOOD_CFG = {"base_url": "https://brand.example.invalid/api", "submit_path": "/filings", "verified": True}
UNVERIFIED_CFG = {"base_url": "[REPLACE_BRAND_REGISTRY_BASE_URL]", "submit_path": "[REPLACE_BRAND_REGISTRY_SUBMIT_PATH]", "verified": False}
ENV_OK = {"BRAND_REGISTRY_TOKEN": "fake-token-value"}


def no_erp():
    raise AssertionError("ERP must not be touched")


class ReadinessTests(unittest.TestCase):
    def test_not_ready_filing_blocks(self):
        reason = brf.submission_blocker(dict(READY, ready_for_submission=False, blockers=["x"]), GOOD_CFG, ENV_OK)
        self.assertIn("filing not ready", reason)

    def test_unverified_endpoint_blocks(self):
        self.assertIn("not verified", brf.submission_blocker(READY, dict(GOOD_CFG, verified=False), ENV_OK))

    def test_placeholder_endpoint_blocks_even_if_marked_verified(self):
        self.assertIn("placeholder", brf.submission_blocker(READY, dict(UNVERIFIED_CFG, verified=True), ENV_OK))

    def test_missing_or_placeholder_token_blocks(self):
        self.assertIn("TOKEN", brf.submission_blocker(READY, GOOD_CFG, {}))
        self.assertIn("TOKEN", brf.submission_blocker(READY, GOOD_CFG, {"BRAND_REGISTRY_TOKEN": "CHANGE_ME_x"}))

    def test_all_gates_open_returns_none(self):
        self.assertIsNone(brf.submission_blocker(READY, GOOD_CFG, ENV_OK))

    def test_shipped_endpoint_config_is_unverified(self):
        cfg = brf.load_endpoint()
        self.assertIs(cfg["verified"], False)
        self.assertIn("not verified", brf.submission_blocker(READY, cfg, ENV_OK))


class SubmitTests(unittest.TestCase):
    def test_submit_sends_summary_only_with_bearer_token(self):
        calls = []

        def transport(method, url, body, token):
            calls.append((method, url, body, token))
            return {"reference": "BR-1"}

        receipt = brf.submit_live(READY, GOOD_CFG, ENV_OK, transport=transport)
        self.assertEqual(receipt["reference"], "BR-1")
        method, url, body, token = calls[0]
        self.assertEqual((method, url, token), ("POST", "https://brand.example.invalid/api/filings", "fake-token-value"))
        self.assertEqual(body["documents"], [{"key": "trademark_certificate", "files": ["trademark_certificate.pdf"]}])
        self.assertNotIn("content", json.dumps(body))

    def test_submit_refuses_without_calling_transport(self):
        called = []
        with self.assertRaises(brf.BrandRegistryError):
            brf.submit_live(READY, UNVERIFIED_CFG, ENV_OK, transport=lambda *a: called.append(a))
        self.assertEqual(called, [])


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.tmp = Path(self._t.name)
        self.staging = self.tmp / "staging"; self.staging.mkdir()
        self.audit = self.tmp / "audit.jsonl"
        self._p = mock.patch.object(aps, "AUDIT_PATH", self.audit); self._p.start()

    def tearDown(self):
        self._p.stop(); self._t.cleanup()

    def approved_filing(self, filing=READY):
        path = stage_pending(self.staging, "brand_registry_filing_20261223.json", "brand_registry_filing", filing)
        decide(path, APPROVED, actor_id="1", audit_path=self.audit)
        return path

    def run_live(self, env, transport=None, live=True):
        return ea.execute_all(self.staging, live=live, env=env, sr_transport=None, sr_ids={}, bookings_path=self.tmp / "b.json",
                              details_dir=self.tmp, price_list="Standard Selling", erp_factory=no_erp,
                              brand_transport=transport)

    def test_dry_run_plans_without_claiming(self):
        path = self.approved_filing()
        before = path.read_text()
        out = self.run_live(env={}, live=False)
        self.assertEqual(out["results"][0]["outcome"], "PLANNED")
        self.assertEqual(path.read_text(), before)

    def test_unverified_endpoint_leaves_approval_intact_and_calls_nothing(self):
        path = self.approved_filing()
        called = []
        out = self.run_live(env=dict(ENV_OK), transport=lambda *a: called.append(a))
        self.assertEqual(out["results"][0]["outcome"], "SKIPPED_NOT_READY")
        self.assertEqual(called, [])
        rec = load_record(path)
        self.assertEqual(rec["status"], "APPROVED")
        self.assertIsNone(rec.get("executed_at"))

    def test_ready_endpoint_submits_once_and_marks_executed(self):
        path = self.approved_filing()
        calls = []
        with mock.patch.object(brf, "load_endpoint", return_value=GOOD_CFG):
            out = self.run_live(env=dict(ENV_OK), transport=lambda m, u, b, t: calls.append(u) or {"reference": "BR-9"})
        self.assertEqual(out["results"][0]["outcome"], "EXECUTED")
        self.assertEqual(len(calls), 1)
        rec = load_record(path)
        self.assertEqual(rec["status"], "EXECUTED")
        self.assertEqual(rec["execution"]["actions"][0]["reference"], "BR-9")
        again = self.run_live(env=dict(ENV_OK), transport=lambda *a: calls.append(a))
        self.assertEqual(again["results"][0]["outcome"], "SKIPPED_ALREADY_EXECUTED")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
