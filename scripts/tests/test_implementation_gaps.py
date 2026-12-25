"""Dry-run tests for the implementation-gap fixes (doc/agent/IMPLEMENTATION_PLAN.md).

F1 barcode scan verification before seal (FR-08). F2 coupon margin guard (FR-19; CLAUDE §2A.3 and §2A.4).
F3 marketplace fee drift vs rate cards (FR-16), gated on verified rate cards. F4 webstore order ingest (M1, provisional mapping).
All offline, all dry-run, all with synthetic fixtures. --live exits 3 for each script.
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import coupon_margin_guard as cg  # noqa: E402
import rate_card_drift as rd  # noqa: E402
import scan_pack_verifier as sv  # noqa: E402
from gst_filing_prep import read_csv  # noqa: E402

FIX = SCRIPTS / "tests" / "fixtures"
FLOORS = cg.load_floors()


def quiet(fn, argv) -> int:
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(argv)


class ScanVerifierTests(unittest.TestCase):
    def analyse_fixture(self):
        return sv.analyse(read_csv(FIX / "packing" / "pick_list.csv"), read_csv(FIX / "packing" / "scan_log.csv"))

    def status(self, result, order_id):
        return next(o for o in result["orders"] if o["order_id"] == order_id)

    def test_gs1_check_digit_accepts_valid_and_rejects_mistyped_codes(self):
        self.assertTrue(sv.gs1_check_ok("8901234000014"))  # EAN-13
        self.assertFalse(sv.gs1_check_ok("8901234000015"))  # check digit wrong
        self.assertFalse(sv.gs1_check_ok("890123400001"))  # length 12 but check fails for this body
        self.assertFalse(sv.gs1_check_ok("89012340000"))  # length 11 is not a GTIN length
        self.assertFalse(sv.gs1_check_ok("89012A400001"))  # not all digits

    def test_gs1_accepts_ean8(self):
        body = "1234567"
        total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
        check = (10 - total % 10) % 10
        self.assertTrue(sv.gs1_check_ok(body + str(check)))

    def test_verified_order_is_the_only_sealable_one(self):
        result = self.analyse_fixture()
        self.assertEqual(self.status(result, "ORD-FAKE-1")["status"], "VERIFIED")
        self.assertEqual(result["sealable"], ["ORD-FAKE-1"])
        self.assertTrue(all(not o["seal_allowed"] for o in result["orders"] if o["order_id"] != "ORD-FAKE-1"))

    def test_incomplete_wrong_item_not_scanned_bad_barcode_and_unknown_order(self):
        result = self.analyse_fixture()
        inc = self.status(result, "ORD-FAKE-2")
        self.assertEqual((inc["status"], inc["detail"]), ("INCOMPLETE_SCAN", ["8901234000038"]))
        wrong = self.status(result, "ORD-FAKE-3")
        self.assertEqual((wrong["status"], wrong["detail"]), ("WRONG_ITEM_SCANNED", ["8901234000021"]))
        self.assertEqual(self.status(result, "ORD-FAKE-4")["status"], "NOT_SCANNED")
        self.assertEqual(self.status(result, "ORD-FAKE-6")["status"], "BAD_BARCODE")
        self.assertEqual(self.status(result, "ORD-FAKE-9")["status"], "UNKNOWN_ORDER")

    def test_extra_scan_beyond_picked_quantity_is_wrong_item(self):
        pick = [{"order_id": "O1", "sku": "S", "barcode": "8901234000014", "qty": "1"}]
        scans = [{"order_id": "O1", "scanned_barcode": "8901234000014"},
                 {"order_id": "O1", "scanned_barcode": "8901234000014"}]
        self.assertEqual(sv.analyse(pick, scans)["orders"][0]["status"], "WRONG_ITEM_SCANNED")

    def test_run_writes_pending_packet_and_live_exits_three(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(quiet(sv.run, ["--dry-run", "--as-of", "2026-12-25", "--out-root", t]), 0)
            packet = json.loads((Path(t) / "scan_verify_20261225.json").read_text(encoding="utf-8"))
        self.assertEqual(packet["status"], "PENDING")
        self.assertEqual(packet["sealable"], ["ORD-FAKE-1"])
        self.assertEqual(quiet(sv.run, ["--live"]), sv.EXIT_REFUSED)


class CouponGuardTests(unittest.TestCase):
    def econ(self, **over):
        base = {"sku": "S", "price_inc_gst": "499.00", "mrp_inc_gst": "599.00", "gst_pct": "18", "fee_pct": "10",
                "variable_cost_inr": "250.00", "campaign_deal_lock": "0"}
        base.update(over)
        return base

    def coupon(self, **over):
        base = {"coupon_code": "C1", "sku": "S", "channel": "STOREFRONT", "discount_pct": "3", "stackable": "N"}
        base.update(over)
        return base

    def test_deal_lock_blocks_every_coupon_including_stackable(self):
        for stackable in ("N", "Y"):
            r = cg.evaluate(self.coupon(stackable=stackable), self.econ(campaign_deal_lock="1"), FLOORS)
            self.assertEqual(r["status"], "BLOCKED_DEAL_LOCK")

    def test_coupon_passes_when_margin_stays_at_or_above_the_channel_floor(self):
        r = cg.evaluate(self.coupon(discount_pct="3"), self.econ(), FLOORS)
        self.assertEqual(r["status"], "PENDING")
        self.assertEqual(r["post_discount_price_inc_gst"], "484.03")
        self.assertGreaterEqual(Decimal(r["post_discount_margin_pct"]), FLOORS["STOREFRONT"])

    def test_coupon_below_the_storefront_floor_is_blocked(self):
        r = cg.evaluate(self.coupon(discount_pct="10"), self.econ(), FLOORS)
        self.assertEqual(r["status"], "BLOCKED_MARGIN_FLOOR")
        self.assertLess(Decimal(r["post_discount_margin_pct"]), FLOORS["STOREFRONT"])

    def test_post_discount_price_rounds_up_to_the_paisa(self):
        r = cg.evaluate(self.coupon(discount_pct="10"), self.econ(price_inc_gst="100.01"), FLOORS)
        self.assertEqual(r["post_discount_price_inc_gst"], "90.01")  # 90.009 rounds up, never down

    def test_marketplace_channel_uses_the_marketplace_floor(self):
        r = cg.evaluate(self.coupon(channel="MARKETPLACE", discount_pct="3"), self.econ(), FLOORS)
        self.assertEqual(r["channel_floor_pct"], str(FLOORS["MARKETPLACE"]))

    def test_invalid_discount_unknown_sku_and_channel_are_refused(self):
        self.assertEqual(cg.evaluate(self.coupon(discount_pct="0"), self.econ(), FLOORS)["status"], "INVALID_DISCOUNT")
        self.assertEqual(cg.evaluate(self.coupon(discount_pct="100"), self.econ(), FLOORS)["status"], "INVALID_DISCOUNT")
        self.assertEqual(cg.evaluate(self.coupon(), None, FLOORS)["status"], "UNKNOWN_SKU")
        self.assertEqual(cg.evaluate(self.coupon(channel="AMAZON"), self.econ(), FLOORS)["status"], "INVALID_CHANNEL")

    def test_fixture_run_stages_only_passing_coupons_and_live_exits_three(self):
        with tempfile.TemporaryDirectory() as t:
            quiet(cg.run, ["--dry-run", "--as-of", "2026-12-25", "--out-root", t])
            packet = json.loads((Path(t) / "coupon_guard_20261225.json").read_text(encoding="utf-8"))
        staged = [c["coupon_code"] for c in packet["coupons"] if c["status"] == "PENDING"]
        self.assertEqual(staged, ["SAVE3"])
        self.assertEqual(packet["counts"]["BLOCKED_DEAL_LOCK"], 1)
        self.assertEqual(quiet(cg.run, ["--live"]), cg.EXIT_REFUSED)


class RateDriftTests(unittest.TestCase):
    FIXTURE_CARDS = FIX / "rate_drift" / "rate_cards"

    def cards(self):
        return {"meesho": json.loads((self.FIXTURE_CARDS / "meesho_fees.json").read_text(encoding="utf-8"))}

    def lines(self):
        return read_csv(FIX / "rate_drift" / "settlement_fee_lines.csv")

    def test_unverified_placeholder_cards_block_every_line_and_raise_no_alert(self):
        placeholder = json.loads((SCRIPTS.parent / "data" / "rate_cards" / "meesho_fees.json").read_text(encoding="utf-8"))
        result = rd.analyse(self.lines(), {"meesho": placeholder}, Decimal("1.5"))
        meesho = [l for l in result["lines"] if l["channel"] == "meesho"]
        self.assertTrue(all(l["status"] == "BLOCKED_UNVERIFIED_RATE_CARD" for l in meesho))
        self.assertFalse(any(l["status"].startswith("DRIFT") for l in result["lines"]))

    def test_missing_rate_card_is_blocked(self):
        result = rd.analyse(self.lines(), {"meesho": None}, Decimal("1.5"))
        self.assertEqual(result["card_status"]["meesho"], "BLOCKED_NO_RATE_CARD")

    def test_expected_fee_matches_the_structural_model(self):
        card = self.cards()["meesho"]
        self.assertEqual(rd.expected_fee(card, Decimal("500"), Decimal("0.4")), Decimal("112.10"))
        self.assertEqual(rd.expected_fee(card, Decimal("500"), Decimal("0.9")), Decimal("135.70"))
        self.assertIsNone(rd.expected_fee(card, Decimal("500"), Decimal("2.0")))  # above the last slab

    def test_over_and_under_charge_alerts_and_within_tolerance(self):
        result = rd.analyse(self.lines(), self.cards(), Decimal("1.5"))
        by = {l["order_id"]: l for l in result["lines"]}
        self.assertEqual(by["MSH-FAKE-1"]["status"], "WITHIN_TOLERANCE")
        self.assertEqual(by["MSH-FAKE-2"]["status"], "DRIFT_ALERT_OVERCHARGED")
        self.assertEqual(by["MSH-FAKE-2"]["variance_pct"], "3.48")
        self.assertEqual(by["MSH-FAKE-3"]["status"], "DRIFT_ALERT_UNDERCHARGED")
        self.assertEqual(by["MSH-FAKE-4"]["status"], "WITHIN_TOLERANCE")
        self.assertEqual(by["MSH-FAKE-5"]["status"], "NO_SLAB_FOR_WEIGHT")

    def test_threshold_boundary_is_strictly_above_one_point_five_percent(self):
        def line(deducted):
            return [{"channel": "meesho", "order_id": "B", "sku": "S", "order_value_inr": "500.00", "weight_kg": "0.4",
                     "fee_deducted_inr": deducted}]
        within = rd.analyse(line("113.78"), self.cards(), Decimal("1.5"))["lines"][0]  # 1.4987%
        over = rd.analyse(line("113.80"), self.cards(), Decimal("1.5"))["lines"][0]  # 1.5165%
        self.assertEqual(within["status"], "WITHIN_TOLERANCE")
        self.assertEqual(over["status"], "DRIFT_ALERT_OVERCHARGED")

    def test_default_threshold_comes_from_the_rules_file(self):
        self.assertEqual(rd.alert_threshold(), Decimal("1.5"))

    def test_live_flag_exits_three(self):
        self.assertEqual(quiet(rd.run, ["--live"]), rd.EXIT_REFUSED)


class WebstoreIngestTests(unittest.TestCase):
    def test_webstore_mapping_is_provisional_and_has_the_required_columns(self):
        mappings = json.loads((SCRIPTS / "config" / "channel_mappings.json").read_text(encoding="utf-8"))
        self.assertIn("webstore", mappings)
        self.assertIs(mappings["webstore"]["verified"], False)
        for col in ("channel_order_id", "sku", "quantity", "order_date", "amount"):
            self.assertIn(col, mappings["webstore"]["required"])

    def test_sample_is_staged_as_pending_with_provisional_warning(self):
        import channel_ingest
        with tempfile.TemporaryDirectory() as t:
            code = quiet(lambda argv: channel_ingest.run("webstore", argv),
                         ["--input", str(FIX / "webstore_sample.csv"), "--staging-dir", t])
            self.assertEqual(code, 0)
            written = list(Path(t).glob("*_order_import.json"))
            self.assertEqual(len(written), 1)
            doc = json.loads(written[0].read_text(encoding="utf-8"))
        self.assertEqual(doc["status"], "PENDING")
        self.assertIs(doc["payload"]["mapping_verified"], False)  # the approver sees the provisional status on the file

    def test_rerun_skips_duplicates_fr07(self):
        import channel_ingest
        with tempfile.TemporaryDirectory() as t:
            argv = ["--input", str(FIX / "webstore_sample.csv"), "--staging-dir", t]
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                channel_ingest.run("webstore", argv)
            # Same file, same rows: the normaliser keeps one row per (order, sku) and reports no conflict.
            rows = read_csv(FIX / "webstore_sample.csv")
            result = channel_ingest.normalise(rows + rows, json.loads(
                (SCRIPTS / "config" / "channel_mappings.json").read_text(encoding="utf-8"))["webstore"], "webstore")
            self.assertEqual(result.duplicates_skipped, len(rows))
            self.assertEqual(len(result.orders), len(rows))


class FixtureHygieneTests(unittest.TestCase):
    NEW_FIXTURE_DIRS = ["packing", "coupons", "rate_drift"]

    def test_no_real_looking_identifiers_in_new_fixtures(self):
        paths = [p for d in self.NEW_FIXTURE_DIRS for p in (FIX / d).rglob("*") if p.is_file()]
        paths.append(FIX / "webstore_sample.csv")
        self.assertTrue(paths)
        for path in paths:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"(?<!\d)(\+91)?[6-9]\d{9}(?!\d)", text), f"{path.name}: mobile-shaped value")
            self.assertIsNone(re.search(r"\b[A-Z]{5}\d{4}[A-Z]\b", text), f"{path.name}: PAN-shaped value")
            self.assertIsNone(re.search(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]\b", text), f"{path.name}: GSTIN-shaped value")
            self.assertNotRegex(text, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}", f"{path.name}: email")

    def test_order_ids_are_marked_fake(self):
        for row in read_csv(FIX / "webstore_sample.csv"):
            self.assertIn("FAKE", row["Order ID"])
        for row in read_csv(FIX / "rate_drift" / "settlement_fee_lines.csv"):
            self.assertIn("FAKE", row["order_id"])


if __name__ == "__main__":
    unittest.main()
