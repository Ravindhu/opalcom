"""Gateway CSV adapter and settlement/bank reconciler: parsing, GSTIN state warnings, refunds, cross-checks, D8 refusal."""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gst_filing_prep as gfp  # noqa: E402
import reconcile_settlements as rs  # noqa: E402

RULES = gfp.load_rules()
PERIOD = "2026-12"


def _by_id(sales):
    return {s["payment_id"]: s for s in sales}


class GatewayAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rows = gfp.read_csv(rs.FIXTURE_DIR / f"gateway_payments_{PERIOD}.csv")
        cls.res = rs.adapt_payments(rows, PERIOD, RULES)
        cls.sales = _by_id(cls.res["sales"])

    def test_only_captured_and_refunded_are_included(self):
        self.assertNotIn("pay_F007", self.sales)  # failed
        self.assertEqual(self.res["skipped_status"], 1)
        self.assertEqual(len(self.sales), 7)

    def test_payment_outside_period_is_not_included(self):
        rows = [{"payment_id": "x", "created_at": "2026-11-02 10:00:00", "status": "captured", "method": "upi",
                 "amount_paise": "100", "fee_paise": "0", "tax_paise": "0", "amount_refunded_paise": "0",
                 "refund_created_at": "", "settlement_id": "", "notes": ""}]
        self.assertEqual(rs.adapt_payments(rows, PERIOD, RULES)["sales"], [])

    def test_paise_are_converted_and_net_is_computed(self):
        f1 = self.sales["pay_F001"]
        self.assertEqual((f1["gross_inr"], f1["fee_inr"], f1["tax_inr"]), (Decimal("1499.00"), Decimal("29.98"), Decimal("5.39")))
        self.assertEqual(f1["net_inr"], Decimal("1463.63"))

    def test_notes_state_maps_to_place_of_supply(self):
        self.assertEqual(self.sales["pay_F001"]["place_of_supply"], "29")
        self.assertFalse(self.sales["pay_F001"]["state_assumed"])
        self.assertEqual(self.sales["pay_F008"]["place_of_supply"], "32")

    def test_missing_state_is_assumed_to_supplier_state_and_flagged(self):
        f3 = self.sales["pay_F003"]
        self.assertEqual(f3["place_of_supply"], RULES["supplier_state_code"])
        self.assertTrue(f3["state_assumed"])
        self.assertIn("STATE_ASSUMED", f3["warnings"])

    def test_malformed_notes_are_excluded_as_exceptions(self):
        self.assertNotIn("pay_F009", self.sales)
        reasons = {e["payment_id"]: e["reason"] for e in self.res["exceptions"]}
        self.assertTrue(reasons["pay_F009"].startswith("NOTES_UNPARSEABLE"))

    def test_unknown_state_name_is_an_exception(self):
        rows = [{"payment_id": "y", "created_at": "2026-12-01 10:00:00", "status": "captured", "method": "upi",
                 "amount_paise": "100", "fee_paise": "0", "tax_paise": "0", "amount_refunded_paise": "0",
                 "refund_created_at": "", "settlement_id": "", "notes": json.dumps({"state": "Atlantis"})}]
        res = rs.adapt_payments(rows, PERIOD, RULES)
        self.assertEqual(res["sales"], [])
        self.assertTrue(res["exceptions"][0]["reason"].startswith("STATE_NAME_UNKNOWN"))

    def test_notes_must_be_a_json_object(self):
        with self.assertRaises(ValueError):
            rs.parse_notes("[1, 2]")
        self.assertEqual(rs.parse_notes(""), {})


class GstinStateWarningTests(unittest.TestCase):
    def setUp(self):
        self.res = rs.adapt_payments(gfp.read_csv(rs.FIXTURE_DIR / f"gateway_payments_{PERIOD}.csv"), PERIOD, RULES)
        self.sales = _by_id(self.res["sales"])

    def test_gstin_prefix_mismatch_emits_warning(self):
        f4 = self.sales["pay_F004"]  # GSTIN 29 (Karnataka) but state Maharashtra (27)
        self.assertIn("GSTIN_STATE_MISMATCH: GSTIN starts 29 but place of supply is 27", f4["warnings"])
        self.assertEqual(f4["place_of_supply"], "27")

    def test_matching_gstin_prefix_emits_no_warning(self):
        self.assertNotIn("GSTIN_STATE_MISMATCH", self.sales["pay_F001"]["warnings"])
        self.assertNotIn("GSTIN_STATE_MISMATCH", self.sales["pay_F008"]["warnings"])

    def test_mismatch_row_is_kept_for_review_not_dropped(self):
        self.assertIn("pay_F004", self.sales)


class RefundAndSettlementTests(unittest.TestCase):
    def setUp(self):
        self.res = rs.adapt_payments(gfp.read_csv(rs.FIXTURE_DIR / f"gateway_payments_{PERIOD}.csv"), PERIOD, RULES)
        self.sales = _by_id(self.res["sales"])

    def test_prior_month_refund_flags_credit_note_in_period(self):
        f6 = self.sales["pay_F006"]  # captured 28 Nov, refunded 9 Dec
        self.assertTrue(f6["credit_note_required"])
        self.assertIn("PRIOR_MONTH_REFUND", f6["warnings"])

    def test_same_month_refund_does_not_flag_credit_note(self):
        self.assertFalse(self.sales["pay_F005"]["credit_note_required"])
        self.assertEqual(self.sales["pay_F005"]["net_inr"], Decimal("-14.16"))

    def test_settlement_and_bank_cross_check(self):
        recon = rs.reconcile(self.res["sales"], gfp.read_csv(rs.FIXTURE_DIR / f"gateway_settlements_{PERIOD}.csv"),
                             gfp.read_csv(rs.FIXTURE_DIR / f"gateway_bank_credits_{PERIOD}.csv"))
        rows = {r["settlement_id"]: r for r in recon["rows"]}
        self.assertEqual(rows["SET-1201"]["status"], "OK")
        self.assertEqual(rows["SET-1201"]["expected_net_inr"], Decimal("4001.29"))
        self.assertEqual(rows["SET-1202"]["expected_net_inr"], Decimal("708.70"))
        self.assertEqual(rows["SET-1202"]["status"], "REVIEW")
        self.assertIn("BANK_VARIANCE -8.70", rows["SET-1202"]["detail"])
        self.assertEqual(rows["SET-1202"]["bank_variance_inr"], Decimal("-8.70"))

    def test_bank_unmatched_utr_is_reported(self):
        settlements = [{"settlement_id": "SET-9", "settled_on": "2026-12-30", "amount_inr": "0", "utr": "NOPE"}]
        recon = rs.reconcile([], settlements, [])
        self.assertEqual(recon["rows"][0]["status"], "REVIEW")
        self.assertIn("BANK_UNMATCHED", recon["rows"][0]["detail"])

    def test_unmatched_bank_credit_is_a_review_item(self):
        bank = gfp.read_csv(rs.FIXTURE_DIR / f"gateway_bank_credits_{PERIOD}.csv") + [
            {"txn_date": "2026-12-27", "description": "NEFT CR UNKNOWN", "credit_inr": "1500.00", "utr": "FAKEUTR000000099"}]
        settlements = gfp.read_csv(rs.FIXTURE_DIR / f"gateway_settlements_{PERIOD}.csv")
        recon = rs.reconcile(self.res["sales"], settlements, bank)
        self.assertEqual([b["utr"] for b in recon["bank_only"]], ["FAKEUTR000000099"])
        self.assertEqual(recon["bank_only"][0]["status"], "REVIEW")
        self.assertEqual(recon["bank_only"][0]["credit_inr"], Decimal("1500.00"))

    def test_variance_at_exactly_tolerance_is_not_a_review(self):
        sales = [{"settlement_id": "SET-5", "net_inr": Decimal("100.00")}]
        settlements = [{"settlement_id": "SET-5", "settled_on": "2026-12-01", "amount_inr": "101.00", "utr": "U5"}]
        bank = [{"txn_date": "2026-12-01", "credit_inr": "101.00", "utr": "U5"}]
        row = rs.reconcile(sales, settlements, bank)["rows"][0]
        self.assertEqual(row["status"], "OK")
        bank_within = [{"txn_date": "2026-12-01", "credit_inr": "101.01", "utr": "U5"}]  # 0.01 off: still OK
        self.assertEqual(rs.reconcile(sales, settlements, bank_within)["rows"][0]["status"], "OK")
        bank_over = [{"txn_date": "2026-12-01", "credit_inr": "102.01", "utr": "U5"}]  # 1.01 off: REVIEW
        self.assertEqual(rs.reconcile(sales, settlements, bank_over)["rows"][0]["status"], "REVIEW")

    def test_settlement_variance_is_a_review_item(self):
        sales = [{"settlement_id": "SET-6", "net_inr": Decimal("100.00")}]
        settlements = [{"settlement_id": "SET-6", "settled_on": "2026-12-01", "amount_inr": "90.00", "utr": "U6"}]
        bank = [{"txn_date": "2026-12-01", "credit_inr": "90.00", "utr": "U6"}]
        row = rs.reconcile(sales, settlements, bank)["rows"][0]
        self.assertEqual(row["status"], "REVIEW")
        self.assertIn("SETTLEMENT_VARIANCE -10.00", row["detail"])

    def test_marketplace_channel_is_carried_through_and_defaults_to_gateway(self):
        sales = [{"settlement_id": "SET-7", "net_inr": Decimal("5.00")}]
        settlements = [{"settlement_id": "SET-7", "settled_on": "2026-12-01", "amount_inr": "5.00", "utr": "U7",
                        "channel": "marketplace_amazon"}]
        self.assertEqual(rs.reconcile(sales, settlements, [])["rows"][0]["channel"], "marketplace_amazon")
        settlements[0].pop("channel")
        self.assertEqual(rs.reconcile(sales, settlements, [])["rows"][0]["channel"], "gateway")

    def test_run_summary_counts_review_items_and_lists_bank_only_credits(self):
        with tempfile.TemporaryDirectory() as t:
            src = Path(t) / "in"
            shutil.copytree(rs.FIXTURE_DIR, src)
            (src / f"gateway_bank_credits_{PERIOD}.csv").write_text(
                "txn_date,description,credit_inr,utr\n"
                "2026-12-08,RAZORPAY SETTLEMENT SET-1201,4001.29,FAKEUTR000000011\n"
                "2026-12-22,RAZORPAY SETTLEMENT SET-1202,700.00,FAKEUTR000000012\n"
                "2026-12-27,NEFT CR UNKNOWN,1500.00,FAKEUTR000000099\n", encoding="utf-8")
            summary = rs.run_gateway(PERIOD, input_dir=src, output_dir=Path(t) / "out", rules=RULES)
        self.assertEqual(summary["review_items"], 2)  # SET-1202 bank variance + unknown credit
        self.assertEqual(summary["bank_only_credits"][0]["utr"], "FAKEUTR000000099")

    def test_settlement_id_absent_from_file_is_reported_as_orphan(self):
        recon = rs.reconcile(self.res["sales"], [], [])
        self.assertIn("SET-1201", recon["orphan_settlement_ids"])

    def test_gateway_fee_gst_candidate_is_sum_of_included_tax(self):
        with tempfile.TemporaryDirectory() as t:
            summary = rs.run_gateway(PERIOD, input_dir=rs.FIXTURE_DIR, output_dir=Path(t), rules=RULES)
        self.assertEqual(summary["gateway_fee_gst_candidate_inr"], Decimal("21.05"))
        self.assertEqual(summary["ca_verified"], False)
        self.assertEqual(summary["status"], "PENDING_CA_REVIEW")


class GatewayRunnerTests(unittest.TestCase):
    def test_dry_run_writes_outputs_to_given_folder(self):
        with tempfile.TemporaryDirectory() as t:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = rs.run(["--period", PERIOD, "--dry-run", "--output-dir", t])
            self.assertEqual(code, 0)
            for name in ("gateway_sales_202612.csv", "gateway_recon_202612.csv", "gateway_summary_202612.json"):
                self.assertTrue((Path(t) / name).exists(), name)
            summary = json.loads((Path(t) / "gateway_summary_202612.json").read_text(encoding="utf-8"))
            self.assertIs(summary["ca_verified"], False)

    def test_live_is_refused_with_exit_3(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = rs.run(["--period", PERIOD, "--live"])
        self.assertEqual(code, rs.EXIT_REFUSED)
        self.assertIn("REFUSED", out.getvalue())

    def test_period_must_be_yyyy_mm(self):
        with self.assertRaises(gfp.GstError):
            rs.run(["--period", "2026/12", "--dry-run"])

    def test_paths_are_repo_relative(self):
        self.assertEqual(rs.FIXTURE_DIR, Path(gfp.REPO_ROOT) / "scripts" / "tests" / "fixtures" / "gateway")
        self.assertTrue(rs.STAGING_ROOT.is_relative_to(gfp.REPO_ROOT))


if __name__ == "__main__":
    unittest.main()
