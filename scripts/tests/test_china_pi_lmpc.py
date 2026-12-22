import copy
import csv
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

import china_import_calculator as cic  # noqa: E402
import lmpc_pdf  # noqa: E402

PI_SAMPLE = SCRIPTS / "tests" / "fixtures" / "email_attachments" / "pi_sample_factory.txt"


def importer_rules():
    rules = json.loads(cic.RULES_PATH.read_text(encoding="utf-8"))
    rules["importer"] = {"name": "Demo Importer Pvt Ltd (fake)", "address": "1 Fake Street, Chennai", "customer_care": "care@example.invalid"}
    return rules


class PiParseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fixture_parses_both_lines_with_currency_and_id(self):
        parsed = cic.parse_pi_text(PI_SAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(parsed["pi_id"], "PI-2026-0007")
        self.assertEqual(parsed["currency"], "USD")
        self.assertEqual([r["sku_code"] for r in parsed["rows"]], ["EB-01", "KT-02"])
        self.assertEqual(parsed["rows"][1]["unit_fob_foreign"], "7.50")
        self.assertEqual(parsed["issues"], [])

    def test_rmb_is_normalised_to_cny(self):
        text = "Proforma Invoice No: PI-9\nCurrency: RMB\nEB-01 | Earbuds | 8518 | 10 | 3.20 | 0.1 | 0.001\n"
        self.assertEqual(cic.parse_pi_text(text)["currency"], "CNY")

    def test_bad_rows_are_reported_as_issues(self):
        text = "Proforma Invoice No: PI-9\nCurrency: USD\nEB-01 | Earbuds | 8518 | 0 | 3.20 | 0.1 | 0.001\nEB-01 | Dup | 8518 | 5 | 3.20 | 0.1 | 0.001\n"
        issues = cic.parse_pi_text(text)["issues"]
        self.assertTrue(any("qty must be above zero" in i for i in issues))
        self.assertTrue(any("duplicate SKU" in i for i in issues))

    def test_unparsed_table_line_needs_ai_flag(self):
        text = "Proforma Invoice No: PI-9\nCurrency: USD\nEB-01 | Earbuds | 8518 | ten | 3.20 | 0.1 | 0.001\n"
        parsed = cic.parse_pi_text(text)
        self.assertEqual(len(parsed["unparsed_table_lines"]), 1)
        rows, note = cic.ai_pi_rows(parsed["unparsed_table_lines"], dry_run=False, allow_ai=False, today=None)
        self.assertEqual(rows, [])
        self.assertIn("--ai-fallback", note)

    def test_ai_never_runs_in_dry_run(self):
        rows, note = cic.ai_pi_rows(["x | y | z | w"], dry_run=True, allow_ai=True, today=None)
        self.assertEqual(rows, [])
        self.assertIn("dry-run", note)

    def test_ai_refused_with_placeholder_key(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "CHANGE_ME_key"}):
            with self.assertRaises(cic.ImportError_):
                cic.ai_pi_rows(["x | y | z | w"], dry_run=False, allow_ai=True, today=__import__("datetime").date(2026, 8, 20))

    def test_run_parse_pi_writes_csv_and_discovery_skips_it(self):
        result = cic.run_parse_pi(PI_SAMPLE, dry_run=True, allow_ai=False, output_dir=self.out, today=None)
        self.assertEqual(result["status"], "PENDING")
        written = Path(result["written_to"])
        self.assertEqual(written.name, "pi_PI-2026-0007.csv")
        with written.open(encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 2)
        self.assertEqual(cic.discover(self.out), [])  # parsed proforma output is not a manifest

    def test_missing_currency_is_refused(self):
        bad = self.out / "pi_bad.txt"
        bad.write_text("Proforma Invoice No: PI-8\nEB-01 | Earbuds | 8518 | 10 | 3.20 | 0.1 | 0.001\n", encoding="utf-8")
        with self.assertRaises(cic.ImportError_):
            cic.run_parse_pi(bad, dry_run=True, allow_ai=False, output_dir=self.out, today=None)

    def test_cli_parse_pi_dry_run(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cic.run(["--parse-pi", str(PI_SAMPLE), "--dry-run", "--pi-output-dir", str(self.out)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue().split("\n{", 1)[-1] if "\n{" in buf.getvalue() else buf.getvalue()[buf.getvalue().index("{"):])["pi_id"], "PI-2026-0007")


class LmpcTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.products = self.out / "products.csv"
        self.products.write_text("sku_code,product_name\nEB-01,Bluetooth Earbuds\nKT-02,Electric Kettle\n", encoding="utf-8")
        self.extras = {"EB-01": {"net_quantity_label": "1 Pc", "mrp_inr": "1299", "month_year_of_import": "08/2026"},
                       "KT-02": {"net_quantity_label": "1 Pc", "mrp_inr": "899", "month_year_of_import": "08/2026"}}

    def tearDown(self):
        self.tmp.cleanup()

    def test_placeholder_importer_keeps_labels_incomplete(self):
        result = cic.generate_lmpc(self.products, cic.load_rules(cic.RULES_PATH)[0], self.out, self.extras)
        self.assertEqual(result["rendered"], [])
        self.assertEqual(len(result["skipped"]), 2)
        self.assertIn("importer_name", result["skipped"][0]["missing_fields"])
        self.assertFalse(result["ca_verified"])

    def test_complete_label_renders_pdf(self):
        result = cic.generate_lmpc(self.products, importer_rules(), self.out, self.extras)
        self.assertEqual(result["pdf_count"], 2)
        for item in result["rendered"]:
            self.assertTrue(Path(item["written_to"]).exists())
            self.assertTrue(item["written_to"].endswith("_lmpc.pdf"))

    def test_month_missing_keeps_kettle_incomplete(self):
        no_month = copy.deepcopy(self.extras)
        no_month["KT-02"].pop("month_year_of_import")
        result = cic.generate_lmpc(self.products, importer_rules(), self.out, no_month)
        self.assertEqual([s["sku_code"] for s in result["skipped"]], ["KT-02"])
        self.assertIn("month_year_of_import", result["skipped"][0]["missing_fields"])

    def test_html_fallback_when_reportlab_missing(self):
        target = self.out / "X_lmpc.pdf"
        with mock.patch.object(lmpc_pdf, "REPORTLAB_AVAILABLE", False):
            info = lmpc_pdf.render(target, "Product: X\nImporter: Y")
        self.assertFalse(info["pdf_produced"])
        self.assertTrue(info["written_to"].endswith(".html"))
        self.assertIn("no PDF produced", info["fallback"])

    def test_overflowing_label_is_refused_not_clipped(self):
        long_text = "\n".join(f"Line {i}" for i in range(40))
        with self.assertRaises(lmpc_pdf.LabelFitError):
            lmpc_pdf.render(self.out / "long_lmpc.pdf", long_text)

    def test_bad_input_columns_refused(self):
        bad = self.out / "bad.csv"
        bad.write_text("sku,name\nA,B\n", encoding="utf-8")
        with self.assertRaises(cic.ImportError_):
            cic.generate_lmpc(bad, importer_rules(), self.out, {})


if __name__ == "__main__":
    unittest.main()
