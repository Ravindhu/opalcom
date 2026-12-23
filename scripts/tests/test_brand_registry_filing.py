"""Brand Registry filing checklist: placeholders and missing documents block readiness; live is always refused."""
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import brand_registry_filing as brf  # noqa: E402

TEMPLATE = brf.PROFILE_PATH
COMPLETE = {
    "_note": "x", "brand_name": "FAKE HOME CO", "store_url": "https://fake-store.example.invalid",
    "positioning": "Durable everyday essentials for the fake household.",
    "trademark": {"owner_name": "FAKE OWNER", "registration_number": "1234567", "class": "21", "status": "REGISTERED"},
    "marketplaces": ["amazon_in"], "verified": True,
    "required_documents": [{"key": "trademark_certificate", "label": "TM"}, {"key": "packaging_proof", "label": "LMPC"}],
}


class BrandRegistryTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.tmp = Path(self._t.name)
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        self.staging = self.tmp / "staging"
        self.staging.mkdir()

    def tearDown(self):
        self._t.cleanup()

    def test_template_is_blocked_by_placeholders_and_missing_documents(self):
        filing = brf.build_filing(json.loads(TEMPLATE.read_text(encoding="utf-8")), self.vault, date(2026, 12, 23))
        self.assertFalse(filing["ready_for_submission"])
        self.assertIn("store_url", filing["placeholder_fields"])
        self.assertNotIn("brand_name", filing["placeholder_fields"])  # set to Opalcom by the owner
        self.assertIn("trademark.registration_number", filing["placeholder_fields"])
        self.assertTrue(any("missing vault documents" in b for b in filing["blockers"]))
        self.assertTrue(any("not yet verified" in b for b in filing["blockers"]))

    def test_complete_profile_with_documents_is_ready(self):
        (self.vault / "trademark_certificate.pdf").write_text("fake")
        (self.vault / "packaging_proof.jpg").write_text("fake")
        filing = brf.build_filing(COMPLETE, self.vault, date(2026, 12, 23))
        self.assertTrue(filing["ready_for_submission"], filing["blockers"])
        self.assertEqual(filing["live_submission"], "NOT_BUILT")
        self.assertEqual(filing["live_effect"], "none")

    def test_one_missing_document_is_named(self):
        (self.vault / "trademark_certificate.pdf").write_text("fake")
        filing = brf.build_filing(COMPLETE, self.vault, date(2026, 12, 23))
        self.assertFalse(filing["ready_for_submission"])
        self.assertIn("packaging_proof", " ".join(filing["blockers"]))

    def test_unverified_profile_blocks_even_when_complete(self):
        profile = dict(COMPLETE, verified=False)
        (self.vault / "trademark_certificate.pdf").write_text("fake")
        (self.vault / "packaging_proof.jpg").write_text("fake")
        self.assertFalse(brf.build_filing(profile, self.vault, date(2026, 12, 23))["ready_for_submission"])

    def test_live_is_always_refused_and_stages_nothing(self):
        out = brf.run(["--live", "--staging-dir", str(self.staging)])
        self.assertEqual(out, brf.EXIT_REFUSED)
        self.assertEqual(list(self.staging.glob("*.json")), [])

    def test_dry_run_stages_one_pending_record_with_no_live_effect(self):
        from approval_store import load_record
        profile = self.tmp / "profile.json"
        profile.write_text(json.dumps(COMPLETE), encoding="utf-8")
        code = brf.run(["--profile", str(profile), "--vault-dir", str(self.vault), "--staging-dir", str(self.staging),
                        "--as-of", "2026-12-23"])
        self.assertEqual(code, 0)
        files = list(self.staging.glob("brand_registry_filing_*.json"))
        self.assertEqual(len(files), 1)
        rec = load_record(files[0])
        self.assertEqual(rec["status"], "PENDING")
        self.assertEqual(rec["payload"]["live_effect"], "none")


if __name__ == "__main__":
    unittest.main()
