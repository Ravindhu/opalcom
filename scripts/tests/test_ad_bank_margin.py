import csv
import json
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import ad_margin_controller as amc  # noqa: E402
import bank_od_and_liquidation as bol  # noqa: E402
from config_util import load_automation_rules  # noqa: E402
from margin_rules import MarginError, floor_price_inc_gst, net_margin_pct  # noqa: E402

FIX = SCRIPTS / "tests" / "fixtures"
RULES = load_automation_rules()


class MarginMathTests(unittest.TestCase):
    def test_floor_price_meets_floor_after_rounding(self):
        for cost, fee, floor in (("400", "20", "25"), ("520", "20", "28"), ("123.45", "0", "25")):
            price = floor_price_inc_gst(Decimal(cost), Decimal(18), Decimal(fee), Decimal(floor))
            self.assertGreaterEqual(net_margin_pct(price, Decimal(18), Decimal(fee), Decimal(cost)), Decimal(floor))

    def test_impossible_floor_refused(self):
        with self.assertRaises(MarginError):
            floor_price_inc_gst(Decimal(100), Decimal(18), Decimal(80), Decimal(30))

    def test_non_positive_price_refused(self):
        with self.assertRaises(MarginError):
            net_margin_pct(Decimal(0), Decimal(18), Decimal(20), Decimal(10))


class AdControllerTests(unittest.TestCase):
    def setUp(self):
        self.rows = {r["sku_code"]: r for r in amc.read_metrics(FIX / "ad_sku_metrics_sample.csv")}

    def test_pause_wins_when_cover_is_low(self):
        out = amc.evaluate_sku(self.rows["KT-02"], RULES)
        self.assertEqual(out["ad_decision"], "PAUSE")
        self.assertIn("PAUSE", [p["action"] for p in out["proposals"]])

    def test_reduce_bid_when_tacos_erodes_margin(self):
        out = amc.evaluate_sku(self.rows["EB-01"], RULES)
        self.assertEqual(out["ad_decision"], "REDUCE_BID")
        bid = [p for p in out["proposals"] if p["action"] == "REDUCE_BID"][0]
        self.assertEqual(bid["proposed"], "7.65")  # 9.00 less 15%

    def test_scale_budget_needs_high_cover_and_30_percent(self):
        out = amc.evaluate_sku(self.rows["LB-04"], RULES)
        self.assertEqual(out["ad_decision"], "SCALE_BUDGET")
        budget = [p for p in out["proposals"] if p["action"].startswith("SCALE")][0]
        self.assertEqual(budget["proposed"], "3450.00")

    def test_deal_lock_blocks_repricing(self):
        out = amc.evaluate_sku(self.rows["TL-03"], RULES)
        self.assertIn("LOCKED", [p["action"] for p in out["proposals"]])
        self.assertFalse(any(p["action"] == "BUYBOX_NUDGE" for p in out["proposals"]))

    def test_no_nudge_when_competitor_at_or_below_floor(self):
        row = dict(self.rows["KT-02"], competitor_buybox_price="800.00")
        bb = amc.evaluate_buybox(row, RULES, Decimal(25))
        self.assertEqual(bb["action"], "NO_ACTION")
        self.assertIsNone(bb["proposed"])

    def test_unknown_channel_and_zero_sales_refused(self):
        self.assertEqual(amc.evaluate_sku(dict(self.rows["KT-02"], channel_type="SNAPDEAL"), RULES)["status"], "REFUSED")
        self.assertEqual(amc.evaluate_sku(dict(self.rows["KT-02"], total_sales_inr="0"), RULES)["status"], "REFUSED")

    def test_run_writes_pending_proposals_and_diff(self):
        d = Path(tempfile.mkdtemp())
        out = amc.run_controller(list(self.rows.values()), RULES, d, "20260822", dry_run=True)
        self.assertEqual(out["status"], "PENDING")
        payload = json.loads(Path(out["files"][0]).read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "PENDING")
        self.assertFalse(payload["payload"]["ca_verified"])
        with Path(out["files"][1]).open(encoding="utf-8") as fh:
            self.assertGreater(len(list(csv.DictReader(fh))), 0)


class BankTests(unittest.TestCase):
    def test_reconciliation_statuses(self):
        bank = bol.read_csv(FIX / "bank_statement_sample.csv", ["txn_date", "description", "debit_inr", "credit_inr", "utr"])
        settle = bol.read_csv(FIX / "settlements_sample.csv", ["channel", "settlement_id", "settlement_date", "amount_inr", "utr"])
        out = bol.reconcile(bank, settle, 2)
        s = out["summary"]
        self.assertEqual(s.get("MATCHED"), 2)
        self.assertEqual(s.get("DUPLICATE_UTR"), 2)
        self.assertEqual(s.get("UNMATCHED_CREDIT"), 1)
        self.assertEqual(s.get("AMOUNT_MISMATCH"), 1)

    def test_missing_payout_and_date_window(self):
        bank = [{"txn_date": "2026-08-30", "description": "NEFT CR", "debit_inr": "", "credit_inr": "100.00", "utr": "U1"}]
        settle = [{"channel": "Amazon", "settlement_id": "S1", "settlement_date": "2026-08-01", "amount_inr": "100.00", "utr": "U1"},
                  {"channel": "Meesho", "settlement_id": "S2", "settlement_date": "2026-08-01", "amount_inr": "5.00", "utr": "U2"}]
        out = bol.reconcile(bank, settle, 2)
        statuses = {f["status"] for f in out["findings"]}
        self.assertIn("DATE_OUTSIDE_WINDOW", statuses)
        self.assertIn("MISSING_PAYOUT", statuses)

    def test_drawing_power_breakdown_and_labels(self):
        inputs = json.loads((FIX / "dp_inputs_sample.json").read_text(encoding="utf-8"))
        dp = bol.drawing_power(inputs, RULES)
        self.assertEqual(dp["breakdown"]["drawing_power_inr"], "430500.00")
        self.assertEqual(dp["breakdown"]["receivables_advance_inr"], "168000.00")
        self.assertFalse(dp["ca_verified"])
        self.assertTrue(dp["label"].startswith("CALCULATED ONLY"))
        self.assertEqual(len(dp["excluded"]), 3)  # OLD-07, NOT-PAID, R-003

    def test_negative_drawing_power_floors_at_zero(self):
        inputs = {"as_of": "2026-08-31", "stock_items": [], "receivables": [],
                  "unpaid_creditors": [{"creditor": "x", "amount_inr": "500.00"}]}
        dp = bol.drawing_power(inputs, RULES)
        self.assertEqual(dp["breakdown"]["drawing_power_inr"], "0.00")
        self.assertTrue(dp["breakdown"]["floored_at_zero"])

    def test_dead_stock_pairs_and_respects_floor(self):
        rows = bol.read_csv(FIX / "inventory_aging_sample.csv",
                            ["sku_code", "qty_on_hand", "unit_cost_inr", "price_inc_gst", "gst_pct", "fee_pct", "days_since_last_sale"])
        proposals = bol.dead_stock_bundles(rows, RULES, date(2026, 8, 31))
        proposed = [p for p in proposals if p["status"] == "PROPOSED"]
        self.assertEqual(len(proposed), 2)
        for p in proposed:
            self.assertGreaterEqual(Decimal(p["pricing"]["blended_net_margin_pct"]), Decimal(20))
            self.assertIn("NOT PUBLISHED", p["publish"])
            self.assertEqual(p["valid_until"], "2026-09-30")

    def test_dead_stock_rejects_when_floor_unreachable(self):
        rules = json.loads(json.dumps(RULES))
        rules["dead_stock"]["bundle_net_margin_floor_pct"] = "90.0"
        rows = bol.read_csv(FIX / "inventory_aging_sample.csv",
                            ["sku_code", "qty_on_hand", "unit_cost_inr", "price_inc_gst", "gst_pct", "fee_pct", "days_since_last_sale"])
        statuses = {p["status"] for p in bol.dead_stock_bundles(rows, rules, date(2026, 8, 31))}
        self.assertEqual(statuses, {"REJECTED_BELOW_FLOOR"})


if __name__ == "__main__":
    unittest.main()
