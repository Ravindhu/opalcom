"""FR-21 dead-stock aging alerts at 30, 60 and 90 days. Read-only, informational."""
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bank_od_and_liquidation as bol  # noqa: E402
from config_util import load_automation_rules  # noqa: E402

AS_OF = date(2026, 12, 22)


def row(sku, days, qty=10, cost="100"):
    return {"sku_code": sku, "qty_on_hand": str(qty), "unit_cost_inr": cost, "days_since_last_sale": str(days)}


class AgingAlertTests(unittest.TestCase):
    def setUp(self):
        self.rules = load_automation_rules()

    def test_bands_and_severity_at_boundaries(self):
        rows = [row("A", 29), row("B", 30), row("C", 59), row("D", 60), row("E", 89), row("F", 90), row("G", 400)]
        got = {a["sku_code"]: a for a in bol.aging_alerts(rows, self.rules, AS_OF)}
        self.assertNotIn("A", got)  # under 30 days: no alert
        self.assertEqual((got["B"]["band_days"], got["B"]["severity"]), (30, "info"))
        self.assertEqual((got["C"]["band_days"], got["C"]["severity"]), (30, "info"))
        self.assertEqual((got["D"]["band_days"], got["D"]["severity"]), (60, "warning"))
        self.assertEqual((got["E"]["band_days"], got["E"]["severity"]), (60, "warning"))
        self.assertEqual((got["F"]["band_days"], got["F"]["severity"]), (90, "danger"))
        self.assertEqual((got["G"]["band_days"], got["G"]["severity"]), (90, "danger"))

    def test_zero_stock_never_alerts(self):
        self.assertEqual(bol.aging_alerts([row("Z", 200, qty=0)], self.rules, AS_OF), [])

    def test_value_at_cost_and_sort_order(self):
        rows = [row("MID", 65, qty=2, cost="50"), row("OLD", 120, qty=3, cost="10"), row("BIG", 95, qty=10, cost="20")]
        out = bol.aging_alerts(rows, self.rules, AS_OF)
        self.assertEqual([a["sku_code"] for a in out], ["BIG", "OLD", "MID"])  # danger first, then by value
        self.assertEqual(out[0]["value_at_cost_inr"], "200.00")
        self.assertEqual(out[0]["as_of"], "2026-12-22")

    def test_does_not_change_bundling_proposals(self):
        rows = [row("SLOW", 70, qty=5, cost="10"), row("BEST", 5, qty=20, cost="10")]
        rows[0].update(price_inc_gst="999", fee_pct="10", gst_pct="18")
        rows[1].update(price_inc_gst="999", fee_pct="10", gst_pct="18")
        before = bol.dead_stock_bundles(rows, self.rules, AS_OF)
        bol.aging_alerts(rows, self.rules, AS_OF)
        self.assertEqual(before, bol.dead_stock_bundles(rows, self.rules, AS_OF))


if __name__ == "__main__":
    unittest.main()
