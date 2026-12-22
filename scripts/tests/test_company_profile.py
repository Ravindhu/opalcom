"""Company identifiers: data/company_profile.json first, COMPANY_* env fallback, placeholders never overwrite."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config_util as cu  # noqa: E402
from common import REPO_ROOT  # noqa: E402

PROFILE = {"importer_name": "FAKE TRADING CO", "address": "1 Example Street", "customer_care": "care@example.invalid",
           "gstin": "27AAAAA0000A1Z5", "iec": "AAAAA0000A", "lut_arn": "AD3303260FAKE01", "ad_code": "1234567"}


class ProfileTests(unittest.TestCase):
    def test_file_takes_precedence_over_env(self):
        import json
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "company_profile.json"
            path.write_text(json.dumps(PROFILE), encoding="utf-8")
            got = cu.load_company_profile(path=path, env={"COMPANY_GSTIN": "99ZZZZZ9999Z9Z9"})
            self.assertEqual(got["gstin"], "27AAAAA0000A1Z5")

    def test_env_fallback_when_file_absent(self):
        with tempfile.TemporaryDirectory() as t:
            got = cu.load_company_profile(path=Path(t) / "absent.json",
                                          env={"COMPANY_GSTIN": "27AAAAA0000A1Z5", "COMPANY_IEC": "AAAAA0000A"})
            self.assertEqual(got["gstin"], "27AAAAA0000A1Z5")
            self.assertEqual(got["iec"], "AAAAA0000A")
            self.assertEqual(got["lut_arn"], "")

    def test_overlay_fills_export_and_import_blocks(self):
        import json
        export = json.loads((REPO_ROOT / "scripts/config/export_rules.json").read_text(encoding="utf-8"))
        out = cu.overlay_export_rules(export, PROFILE)
        self.assertEqual(out["exporter"]["iec"], "AAAAA0000A")
        self.assertEqual(out["exporter"]["legal_name"], "FAKE TRADING CO")
        self.assertEqual(out["lut"]["lut_arn"], "AD3303260FAKE01")
        self.assertEqual(out["lut"]["lut_financial_year"], "2026-27")  # untouched
        self.assertEqual(export["lut"]["lut_arn"], "TODO_LUT_ARN")  # input not mutated
        imp = cu.overlay_import_rules({"importer": {"name": "[REPLACE]", "address": "x", "customer_care": "y"}}, PROFILE)
        self.assertEqual(imp["importer"]["name"], "FAKE TRADING CO")
        self.assertEqual(imp["importer"]["gstin"], "27AAAAA0000A1Z5")

    def test_placeholder_and_blank_values_never_overwrite(self):
        profile = dict(PROFILE, lut_arn="TODO_LUT_ARN", iec="", gstin="[REPLACE_33_GSTIN]")
        out = cu.overlay_export_rules({"exporter": {"iec": "[REPLACE_IEC_10_DIGIT]", "gstin": "[REPLACE_33]"},
                                       "lut": {"lut_arn": "TODO_LUT_ARN", "ad_code": "TODO_AD_CODE"}}, profile)
        self.assertEqual(out["exporter"]["iec"], "[REPLACE_IEC_10_DIGIT]")
        self.assertEqual(out["exporter"]["gstin"], "[REPLACE_33]")
        self.assertEqual(out["lut"]["lut_arn"], "TODO_LUT_ARN")


if __name__ == "__main__":
    unittest.main()
