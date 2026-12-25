"""Dry-run tests for the Razorpay settlement and bank reconciler and the RTO grading and claim drafts.

Covers: gross, MDR, 18% GST and net split maths; IGST versus CGST and SGST; blocked GST split without a gateway profile;
UTR matching and the ₹0.50 penny tolerance; open disputes as exposure; balanced Journal Entries; B2B Payment Entries; RTO
three-bucket grading; Safe-T, SPF and Meesho claim packet gates (window, photo, value, path); stock-entry targets; fake-ID and
PII hygiene in the fixtures; and --live exit 3 for both scripts.
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import razorpay_bank_recon as rbr  # noqa: E402
import rto_claims_prep as rto  # noqa: E402
from common import IST  # noqa: E402
from gst_filing_prep import read_csv  # noqa: E402

FIX = SCRIPTS / "tests" / "fixtures" / "recon"
RZP_PROFILE = FIX / "gateway_profile.fixture.json"
FAKE_GATEWAY_GSTIN = "29AAAAA0000A1Z5"
RULES_RZP = rbr.load_rules()
RULES_RTO = rto.load_rules()


def fixture_rzp(profile_state: str | None = "29", status: str = "OK") -> dict:
    payments = read_csv(FIX / "razorpay_payments_2026-12.csv")
    settlements = read_csv(FIX / "razorpay_settlements_2026-12.csv")
    bank = read_csv(FIX / "bank_credits_2026-12.csv")
    return rbr.analyse(payments, settlements, bank, RULES_RZP, profile_state, status)


def by_id(result: dict) -> dict:
    return {r["settlement_id"]: r for r in result["records"]}


def codes(record: dict) -> set[str]:
    return {e["code"] for e in record["exceptions"]}


def payment_row(**over) -> dict:
    base = {"payment_id": "pay_T1", "settlement_id": "SET-T", "channel": "B2C_WEBSHOP", "invoice_ref": "",
            "customer_code": "", "captured_at": "2026-12-03 10:00:00", "method": "upi", "amount_paise": "149900",
            "fee_paise": "2998", "tax_paise": "540", "refund_paise": "0", "dispute_status": "NONE",
            "dispute_amount_paise": "0"}
    base.update(over)
    return base


def run_quiet(fn, argv) -> int:
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(argv)


class RazorpaySplitTests(unittest.TestCase):
    def test_settlement_split_maths_for_set_r1(self):
        r = by_id(fixture_rzp())["SET-R1"]
        self.assertEqual(r["gross_inr"], "2398.00")
        self.assertEqual(r["refunds_inr"], "200.00")
        self.assertEqual(r["mdr_fee_inr"], "47.96")
        self.assertEqual(r["gst_on_fee_inr"], "8.64")
        self.assertEqual(r["net_computed_inr"], "2141.40")
        self.assertEqual(r["net_stated_inr"], "2141.40")
        self.assertEqual(r["gst_split"]["type"], "IGST")
        self.assertEqual(r["gst_split"]["igst"], "8.64")
        self.assertEqual(codes(r), set())

    def test_gst_on_fee_is_18_percent_within_fifty_paise(self):
        r = by_id(fixture_rzp())["SET-R1"]
        self.assertEqual(r["gst_expected_inr"], "8.63")  # 18% of 47.96 = 8.6328
        self.assertLessEqual(abs(Decimal(r["gst_expected_inr"]) - Decimal(r["gst_on_fee_inr"])), Decimal("0.50"))

    def test_gst_rate_mismatch_is_flagged_and_blocks_the_journal(self):
        pay = payment_row(payment_id="pay_T2", settlement_id="SET-T", amount_paise="1180000", fee_paise="23600",
                          tax_paise="5000", invoice_ref="INV-FAKE-0009", channel="B2B_PAYMENT_LINK")
        sett = {"settlement_id": "SET-T", "settled_on": "2026-12-12", "utr": "FAKEUTR-T0000001",
                "amount_paise": str(1180000 - 23600 - 5000)}
        bank = {"FAKEUTR-T0000001": {"credit_inr": str(Decimal(sett["amount_paise"]) / 100), "utr": "FAKEUTR-T0000001",
                                     "description": "RAZORPAY SETTLEMENT SET-T", "txn_date": "2026-12-12"}}
        rec, je = rbr.settle_one(sett, [pay], bank, RULES_RZP, "29", "OK")
        self.assertIn("GST_RATE_MISMATCH", codes(rec))
        self.assertEqual(je["status"], "BLOCKED")

    def test_refund_and_chargeback_reduce_the_clearing_side_not_the_fee(self):
        r = by_id(fixture_rzp())["SET-R3"]
        self.assertEqual(r["chargebacks_inr"], "599.00")
        self.assertEqual(r["refunds_inr"], "0.00")
        self.assertEqual(r["net_computed_inr"], "473.08")

    def test_open_dispute_is_exposure_and_not_deducted(self):
        r = by_id(fixture_rzp())["SET-R3"]
        self.assertIn("OPEN_DISPUTE_EXPOSURE", codes(r))
        self.assertEqual(r["chargebacks_inr"], "599.00")  # only the LOST amount is deducted


class GstSplitTests(unittest.TestCase):
    def test_igst_when_gateway_state_differs_from_supplier(self):
        s = rbr.split_gst(Decimal("8.64"), "29", "33")
        self.assertEqual((s["type"], s["igst"], s["cgst"], s["sgst"]), ("IGST", "8.64", "0.00", "0.00"))

    def test_cgst_and_sgst_when_gateway_state_matches_supplier(self):
        s = rbr.split_gst(Decimal("8.64"), "33", "33")
        self.assertEqual((s["type"], s["cgst"], s["sgst"], s["igst"]), ("CGST_SGST", "4.32", "4.32", "0.00"))

    def test_odd_paise_split_still_sums_to_the_tax(self):
        s = rbr.split_gst(Decimal("3.97"), "33", "33")
        self.assertEqual(Decimal(s["cgst"]) + Decimal(s["sgst"]), Decimal("3.97"))

    def test_gst_split_blocked_without_a_gateway_profile(self):
        r = by_id(fixture_rzp(profile_state=None, status="BLOCKED_PROFILE_ABSENT"))["SET-R1"]
        self.assertIsNone(r["gst_split"])
        self.assertIn("GST_SPLIT_BLOCKED", codes(r))
        self.assertEqual(r["status"], "BLOCKED")

    def test_load_provider_state_refuses_placeholder_and_bad_format_and_never_returns_the_gstin(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "ph.json").write_text(json.dumps({"gateway_gstin": "CHANGE_ME_GSTIN"}), encoding="utf-8")
            (t / "bad.json").write_text(json.dumps({"gateway_gstin": "29AAAAA0000A1X5"}), encoding="utf-8")
            self.assertEqual(rbr.load_provider_state(t / "ph.json"), (None, "BLOCKED_GSTIN_NOT_CONFIGURED"))
            self.assertEqual(rbr.load_provider_state(t / "bad.json"), (None, "BLOCKED_GSTIN_FORMAT"))
            self.assertEqual(rbr.load_provider_state(t / "absent.json"), (None, "BLOCKED_PROFILE_ABSENT"))
        state, status = rbr.load_provider_state(RZP_PROFILE)
        self.assertEqual((state, status), ("29", "OK"))
        self.assertNotIn(FAKE_GATEWAY_GSTIN, json.dumps([state, status]))


class BankMatchTests(unittest.TestCase):
    def test_utr_match_flags_unmatched_settlement_and_unmatched_razorpay_line_only(self):
        result = fixture_rzp()
        self.assertIn("UNMATCHED_UTR", codes(by_id(result)["SET-R3"]))
        unmatched = [u["utr"] for u in result["unmatched_bank_lines"]]
        self.assertEqual(unmatched, ["FAKEUTR-R0000099"])  # the NEFT line from a non-Razorpay party is ignored

    def test_penny_variance_of_seventy_five_paise_is_flagged(self):
        r = by_id(fixture_rzp())["SET-R2"]
        self.assertIn("PENNY_VARIANCE", codes(r))
        self.assertEqual(r["bank_variance_inr"], "0.75")

    def test_variance_of_exactly_fifty_paise_is_not_flagged_but_fifty_one_is(self):
        pay = [payment_row(payment_id="pay_T3", settlement_id="SET-V", channel="B2B_PAYMENT_LINK", invoice_ref="INV-FAKE-0002",
                           customer_code="CUST-FAKE-02", amount_paise="1180000", fee_paise="23600", tax_paise="4248")]
        sett = {"settlement_id": "SET-V", "settled_on": "2026-12-12", "utr": "FAKEUTR-V0000001", "amount_paise": "1152152"}
        at_limit = {"FAKEUTR-V0000001": {"credit_inr": "11521.02", "utr": "FAKEUTR-V0000001",
                                         "description": "RAZORPAY SETTLEMENT SET-V", "txn_date": "2026-12-12"}}
        over = {"FAKEUTR-V0000001": {**at_limit["FAKEUTR-V0000001"], "credit_inr": "11521.01"}}
        self.assertNotIn("PENNY_VARIANCE", codes(rbr.settle_one(sett, pay, at_limit, RULES_RZP, "29", "OK")[0]))
        self.assertIn("PENNY_VARIANCE", codes(rbr.settle_one(sett, pay, over, RULES_RZP, "29", "OK")[0]))


class JournalAndPaymentEntryTests(unittest.TestCase):
    def test_every_journal_entry_balances_and_stays_pending_with_ca_false(self):
        result = fixture_rzp()
        for je in result["journals"]:
            self.assertTrue(je["balanced"])
            self.assertEqual(je["ca_verified"], False)
            self.assertEqual(je["_submit"], "NOT_SUBMITTED")
        self.assertEqual([j["status"] for j in result["journals"]], ["PENDING", "PENDING", "PENDING"])

    def test_b2b_payment_entry_references_the_invoice_and_is_pending(self):
        pe = fixture_rzp()["payment_entries"][0]
        self.assertEqual(pe["doctype"], "Payment Entry")
        self.assertEqual(pe["party"], "CUST-FAKE-01")
        self.assertEqual(pe["paid_amount"], "11800.00")
        self.assertEqual(pe["references"][0]["reference_name"], "INV-FAKE-0001")
        self.assertEqual(pe["status"], "PENDING")
        self.assertEqual(pe["ca_verified"], False)

    def test_payment_entry_without_invoice_reference_is_blocked(self):
        pay = [payment_row(payment_id="pay_T4", settlement_id="SET-N", channel="B2B_PAYMENT_LINK", invoice_ref="",
                           customer_code="CUST-FAKE-03", amount_paise="100000", fee_paise="2000", tax_paise="360")]
        result = rbr.analyse(pay, [], [], RULES_RZP, "29", "OK")
        self.assertEqual(result["payment_entries"][0]["status"], "BLOCKED")
        self.assertEqual(result["payment_entries"][0]["references"], [])


class RazorpayRunTests(unittest.TestCase):
    def test_run_writes_a_pending_packet_with_fixture_counts_and_no_gstin(self):
        with tempfile.TemporaryDirectory() as t:
            code = run_quiet(rbr.run, ["--dry-run", "--as-of", "2026-12-25", "--profile", str(RZP_PROFILE),
                                       "--out-root", t])
            self.assertEqual(code, 0)
            text = (Path(t) / "razorpay_recon_20261225.json").read_text(encoding="utf-8")
        packet = json.loads(text)
        self.assertEqual(packet["status"], "PENDING")
        self.assertIs(packet["ca_verified"], False)
        self.assertEqual(packet["counts"]["settlements"], 3)
        self.assertEqual(packet["counts"]["payment_entries"], 1)
        self.assertNotIn(FAKE_GATEWAY_GSTIN, text)

    def test_invalid_period_is_refused(self):
        with self.assertRaises(rbr.ReconError):
            run_quiet(rbr.run, ["--dry-run", "--period", "2026-13", "--profile", str(RZP_PROFILE)])

    def test_live_flag_exits_three(self):
        self.assertEqual(run_quiet(rbr.run, ["--live"]), rbr.EXIT_REFUSED)


class RtoGradingTests(unittest.TestCase):
    def test_three_bucket_grading_by_condition(self):
        self.assertEqual(rto.grade({"return_id": "X", "condition_code": "OK_SEALED"}, RULES_RTO)["bucket"], "RESELLABLE")
        self.assertEqual(rto.grade({"return_id": "X", "condition_code": "OPENED_USED_GOOD"}, RULES_RTO)["bucket"],
                         "REFURBISHABLE")
        damaged = rto.grade({"return_id": "X", "condition_code": "OPENED_DAMAGED"}, RULES_RTO)
        self.assertEqual((damaged["bucket"], damaged["defect_code"]), ("WRITE_OFF_CLAIM", "DAMAGED_TRANSIT"))
        self.assertEqual(rto.grade({"return_id": "X", "condition_code": "EMPTY_BOX"}, RULES_RTO)["defect_code"], "EMPTY_BOX")
        wrong = rto.grade({"return_id": "X", "condition_code": "WRONG_ITEM"}, RULES_RTO)
        self.assertEqual((wrong["bucket"], wrong["defect_code"]), ("WRITE_OFF_CLAIM", "WRONG_ITEM_RETURNED"))

    def test_unknown_condition_code_is_refused(self):
        with self.assertRaises(rto.RtoError):
            rto.grade({"return_id": "X", "condition_code": "MYSTERY"}, RULES_RTO)

    def test_fixture_bucket_counts(self):
        rows = read_csv(FIX / "rto" / "returns_scan_log.csv")
        result = rto.analyse(rows, RULES_RTO, datetime(2026, 12, 25).date())
        self.assertEqual(result["counts"], {"RESELLABLE": 1, "REFURBISHABLE": 1, "WRITE_OFF_CLAIM": 6})


class ClaimGateTests(unittest.TestCase):
    def rows(self):
        return read_csv(FIX / "rto" / "returns_scan_log.csv")

    def analyse_on(self, day: str):
        return rto.analyse(self.rows(), RULES_RTO, datetime.fromisoformat(day).date())

    def test_claims_drafted_only_for_marketplace_open_window_with_photo(self):
        result = self.analyse_on("2026-12-25")
        ids = {c["claim_id"] for c in result["claims"]}
        self.assertEqual(ids, {"FLIPKART_SPF-FAKEAWB00000003", "MEESHO_CLAIM-FAKEAWB00000004",
                               "AMAZON_SAFE_T-FAKEAWB00000008"})
        reasons = {n["return_id"]: n["reason"] for n in result["not_drafted"]}
        self.assertEqual(reasons, {"R-005": "NO_CLAIM_PATH", "R-006": "CLAIM_WINDOW_CLOSED", "R-007": "NO_PHOTO_EVIDENCE"})

    def test_safe_t_packet_has_the_required_fields(self):
        c = next(c for c in self.analyse_on("2026-12-25")["claims"] if c["claim_type"] == "AMAZON_SAFE_T")
        self.assertEqual(c["order_id"], "AMZ-FAKE-1005")
        self.assertEqual(c["awb"], "FAKEAWB00000008")
        self.assertEqual(c["return_tracking_id"], "FAKERT00000008")
        self.assertEqual(c["defect_code"], "DAMAGED_TRANSIT")
        self.assertEqual(c["photo_refs"], ["s3://opalcom-media/returns/FAKEAWB00000008/unbox.jpg"])
        self.assertEqual(c["claim_value_inr"], "1499.00")
        self.assertEqual(c["status"], "PENDING")

    def test_window_boundary_open_on_last_day_and_closed_after(self):
        self.assertIn("MEESHO_CLAIM-FAKEAWB00000004",
                      {c["claim_id"] for c in self.analyse_on("2026-12-28")["claims"]})
        self.assertNotIn("MEESHO_CLAIM-FAKEAWB00000004",
                         {c["claim_id"] for c in self.analyse_on("2026-12-29")["claims"]})

    def test_late_draft_warning_inside_the_twelve_hour_lead(self):
        row = next(r for r in self.rows() if r["return_id"] == "R-003")
        g = rto.grade(row, RULES_RTO)
        late_start = datetime(2026, 12, 28, 12, 0, tzinfo=IST)  # after draft_by (11:59), before the window ends
        claim, reason = rto.claim_for(row, g, RULES_RTO, late_start)
        self.assertEqual(reason, "DRAFTED")
        self.assertTrue(any(w.startswith("LATE_DRAFT") for w in claim["warnings"]))

    def test_claim_value_above_order_value_is_refused(self):
        row = dict(next(r for r in self.rows() if r["return_id"] == "R-003"), claim_value_inr="2000.00")
        claim, reason = rto.claim_for(row, rto.grade(row, RULES_RTO), RULES_RTO,
                                      datetime(2026, 12, 25, tzinfo=IST))
        self.assertIsNone(claim)
        self.assertEqual(reason, "CLAIM_VALUE_EXCEEDS_ORDER")

    def test_path_traversal_in_photo_key_is_not_accepted_as_evidence(self):
        row = dict(next(r for r in self.rows() if r["return_id"] == "R-003"),
                   unboxing_photo_key="returns/../../etc/passwd")
        claim, reason = rto.claim_for(row, rto.grade(row, RULES_RTO), RULES_RTO, datetime(2026, 12, 25, tzinfo=IST))
        self.assertIsNone(claim)
        self.assertEqual(reason, "NO_PHOTO_EVIDENCE")

    def test_malformed_awb_is_refused_for_a_claimable_unit(self):
        row = dict(next(r for r in self.rows() if r["return_id"] == "R-003"), awb="AB-1")
        with self.assertRaises(rto.RtoError):
            rto.claim_for(row, rto.grade(row, RULES_RTO), RULES_RTO, datetime(2026, 12, 25, tzinfo=IST))


class StockEntryAndRunTests(unittest.TestCase):
    def test_stock_entries_target_the_bucket_warehouse(self):
        entries = {e["reference"]: e for e in rto.analyse(read_csv(FIX / "rto" / "returns_scan_log.csv"), RULES_RTO,
                                                           datetime(2026, 12, 25).date())["stock_entries"]}
        self.assertEqual(entries["R-001"]["to_warehouse"], "Good Warehouse - OPL")
        self.assertEqual(entries["R-002"]["to_warehouse"], "QC Repack Warehouse - OPL")
        self.assertEqual(entries["R-003"]["to_warehouse"], "Write-Off Claim Warehouse - OPL")
        self.assertEqual(entries["R-001"]["purpose"], "Material Transfer")
        self.assertEqual(entries["R-001"]["_submit"], "NOT_SUBMITTED")
        self.assertEqual(entries["R-001"]["status"], "PENDING")

    def test_rto_run_packet_is_pending_with_internal_s3_refs_only(self):
        with tempfile.TemporaryDirectory() as t:
            run_quiet(rto.run, ["--dry-run", "--as-of", "2026-12-25", "--out-root", t])
            packet = json.loads((Path(t) / "rto_claims_20261225.json").read_text(encoding="utf-8"))
        self.assertEqual(packet["status"], "PENDING")
        self.assertEqual(packet["claims_drafted"], 3)
        for c in packet["claims"]:
            self.assertEqual(c["status"], "PENDING")
            for ref in c["photo_refs"]:
                self.assertTrue(ref.startswith("s3://opalcom-media/returns/"))

    def test_rto_live_flag_exits_three(self):
        self.assertEqual(run_quiet(rto.run, ["--live"]), rto.EXIT_REFUSED)


class FixtureHygieneTests(unittest.TestCase):
    def texts(self):
        files = [p for p in FIX.rglob("*") if p.is_file()]
        self.assertTrue(files)
        return {p: p.read_text(encoding="utf-8") for p in files}

    def test_no_real_looking_gstin_pan_mobile_or_email(self):
        for path, text in self.texts().items():
            gstins = re.findall(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]\b", text)
            self.assertTrue(all(g == FAKE_GATEWAY_GSTIN for g in gstins), f"{path.name}: {gstins}")
            self.assertFalse(re.search(r"\b[A-Z]{5}\d{4}[A-Z]\b", text.replace(FAKE_GATEWAY_GSTIN, "")),
                             f"{path.name} has a PAN-shaped value")
            self.assertFalse(re.search(r"(?<!\d)(\+91)?[6-9]\d{9}(?!\d)", text), f"{path.name} has a mobile-shaped value")
            self.assertNotRegex(text, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}", f"{path.name} has an email")

    def test_identifiers_are_marked_fake(self):
        rto_rows = read_csv(FIX / "rto" / "returns_scan_log.csv")
        for r in rto_rows:
            self.assertIn("FAKE", r["order_id"])
            self.assertTrue(r["awb"].startswith("FAKEAWB"))
            self.assertTrue(r["return_tracking_id"].startswith("FAKERT"))
        for r in read_csv(FIX / "razorpay_settlements_2026-12.csv"):
            self.assertTrue(r["utr"].startswith("FAKEUTR"))
        for r in read_csv(FIX / "bank_credits_2026-12.csv"):
            self.assertTrue(r["utr"].startswith("FAKEUTR"))


if __name__ == "__main__":
    unittest.main()
