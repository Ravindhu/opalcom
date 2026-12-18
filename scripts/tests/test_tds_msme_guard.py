import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(SCRIPTS))

import tds_msme_guard as g  # noqa: E402

RULES = json.loads((SCRIPTS / "config" / "tds_msme_rules.json").read_text(encoding="utf-8"))
AS_OF = date(2026, 12, 18)


def load_payables():
    with (FIXTURES / "payables_sample.csv").open(newline="", encoding="utf-8") as fh:
        return [{k: (v or "").strip() for k, v in r.items()} for r in csv.DictReader(fh)]


class ChallanDateTests(unittest.TestCase):
    def test_december_deduction_due_7th_of_january(self):
        self.assertEqual(g.challan_dates(2026, 12), (date(2027, 1, 3), date(2027, 1, 7)))

    def test_march_deduction_due_30_april(self):
        self.assertEqual(g.challan_dates(2026, 3), (date(2026, 4, 3), date(2026, 4, 30)))


class TdsRateTests(unittest.TestCase):
    rates = RULES["tds_rates"]

    def test_194c_individual_one_percent(self):
        self.assertEqual(g.tds_amount(Decimal("8000.00"), "194C", "INDIVIDUAL_HUF", self.rates), Decimal("80.00"))

    def test_194c_other_two_percent(self):
        self.assertEqual(g.tds_amount(Decimal("20000.00"), "194C", "OTHER", self.rates), Decimal("400.00"))

    def test_194j_falls_back_to_other_rate(self):
        self.assertEqual(g.tds_amount(Decimal("15000.00"), "194J", "INDIVIDUAL_HUF", self.rates), Decimal("1500.00"))

    def test_unconfigured_section_raises(self):
        with self.assertRaises(ValueError):
            g.tds_amount(Decimal("100.00"), "194Q", "OTHER", self.rates)


class MsmeStatusTests(unittest.TestCase):
    def test_thresholds(self):
        cases = {34: "WITHIN_TERMS", 35: "APPROACHING", 40: "PRIORITY_NOW", 44: "PRIORITY_NOW", 45: "BREACH"}
        for days, expected in cases.items():
            with self.subTest(days=days):
                self.assertEqual(g.msme_status(days, RULES), expected)


class AnalyseTests(unittest.TestCase):
    def setUp(self):
        self.result = g.analyse(load_payables(), AS_OF, RULES)

    def test_micro_small_first_oldest_first(self):
        order = [i["invoice_no"] for i in self.result["items"]]
        self.assertEqual(order, ["INV-101", "INV-102", "INV-105", "INV-103"])
        self.assertEqual(self.result["items"][0]["msme_status"], "PRIORITY_NOW")
        self.assertEqual(self.result["items"][0]["days_outstanding"], 43)

    def test_paid_invoices_excluded_from_ap(self):
        numbers = {i["invoice_no"] for i in self.result["items"]}
        self.assertNotIn("INV-104", numbers)
        self.assertNotIn("INV-106", numbers)

    def test_medium_flagged_for_ca_review(self):
        medium = next(i for i in self.result["items"] if i["invoice_no"] == "INV-105")
        self.assertEqual(medium["priority_class"], "MEDIUM_CA_REVIEW")

    def test_accrued_tds_estimate_covers_unpaid_only(self):
        # INV-102 194C 2% of 20000 = 400.00; INV-103 194J 10% of 15000 = 1500.00
        self.assertEqual(self.result["accrued_tds_estimate"], "1900.00")

    def test_payable_after_tds(self):
        item = next(i for i in self.result["items"] if i["invoice_no"] == "INV-102")
        self.assertEqual(item["payable_after_tds"], "23200.00")

    def test_december_challan_from_paid_invoice(self):
        challan = self.result["challans"][0]
        self.assertEqual(challan["period"], "2026-12")
        self.assertEqual(challan["total_tds"], "80.00")
        self.assertEqual(challan["due_date"], "2027-01-07")
        self.assertEqual(challan["status"], "SCHEDULED")


def _row(**overrides):
    base = {
        "invoice_no": "T-1", "supplier": "Test", "msme_type": "Micro", "invoice_date": "2026-11-01",
        "taxable_amount": "1000.00", "gross_amount": "1000.00", "tds_section": "NONE",
        "payee_type": "OTHER", "paid_date": "",
    }
    base.update(overrides)
    return base


class MediumAndReferenceDateTests(unittest.TestCase):
    def test_medium_not_auto_prioritised_over_older_other(self):
        rows = [
            _row(invoice_no="MED-10", msme_type="Medium", invoice_date="2026-12-08"),
            _row(invoice_no="OTH-100", msme_type="Non-MSME", invoice_date="2026-09-09"),
        ]
        items = g.analyse(rows, AS_OF, RULES)["items"]
        self.assertEqual([i["invoice_no"] for i in items], ["OTH-100", "MED-10"])
        self.assertEqual(items[1]["priority_class"], "MEDIUM_CA_REVIEW")

    def test_acceptance_date_overrides_invoice_date(self):
        rows = [_row(invoice_date="2026-11-01", acceptance_date="2026-12-01")]
        item = g.analyse(rows, AS_OF, RULES)["items"][0]
        self.assertEqual(item["days_outstanding"], 17)
        self.assertEqual(item["reference_date_source"], "acceptance_date")

    def test_15_day_limit_without_written_agreement(self):
        rows = [
            _row(invoice_no="NO-AGR", invoice_date="2026-12-01"),
            _row(invoice_no="AGR", invoice_date="2026-12-01", written_agreement="YES"),
        ]
        items = {i["invoice_no"]: i for i in g.analyse(rows, AS_OF, RULES)["items"]}
        self.assertEqual(items["NO-AGR"]["legal_limit_days"], 15)
        self.assertTrue(items["NO-AGR"]["legal_limit_exceeded"])
        self.assertEqual(items["AGR"]["legal_limit_days"], 45)
        self.assertFalse(items["AGR"]["legal_limit_exceeded"])

    def test_non_msme_has_no_legal_limit_flag(self):
        item = g.analyse([_row(msme_type="Non-MSME")], AS_OF, RULES)["items"][0]
        self.assertIsNone(item["legal_limit_exceeded"])


class RunTests(unittest.TestCase):
    def test_ca_unverified_warning_printed(self):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                g.run(["--input", str(FIXTURES / "payables_sample.csv"), "--as-of", "2026-12-18", "--staging-dir", tmp])
            summary = json.loads(buf.getvalue())
            self.assertFalse(summary["rules_ca_verified"])
            self.assertIn("CA sign-off", summary["warning"])

    def test_dry_run_writes_two_pending_proposals(self):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = g.run(["--input", str(FIXTURES / "payables_sample.csv"), "--as-of", "2026-12-18", "--staging-dir", tmp])
            self.assertEqual(code, 0)
            files = sorted(Path(tmp).glob("*.json"))
            self.assertEqual(len(files), 2)
            for f in files:
                self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["status"], "PENDING")

    def test_live_flag_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = g.run(["--input", str(FIXTURES / "payables_sample.csv"), "--staging-dir", tmp, "--live"])
            self.assertEqual(code, 3)
            self.assertEqual(list(Path(tmp).glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
