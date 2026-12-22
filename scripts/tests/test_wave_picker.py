import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import wave_picker as wp  # noqa: E402

FIX = SCRIPTS / "tests" / "fixtures"


class WaveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self.tmp.name)
        self.orders = wp.read_orders_csv(FIX / "open_sales_orders_sample.csv")
        self.bom, self.stock = wp.load_bom(FIX / "packaging_bom_sample.json")
        self.plan = wp.plan_wave(self.orders, self.bom, self.stock)

    def tearDown(self):
        self.tmp.cleanup()

    def decision(self, so):
        return [r for r in self.plan["picklist"] if r["so_no"] == so]

    def test_partial_quantity_uses_open_qty(self):
        row = self.decision("SO-1002")[0]
        self.assertEqual((row["open_qty"], row["decision"]), ("3", "PICK"))

    def test_cancelled_and_fully_delivered_are_skipped(self):
        self.assertEqual(self.decision("SO-1005")[0]["reason"], "CANCELLED_OR_CLOSED")
        self.assertEqual(self.decision("SO-1007")[0]["reason"], "FULLY_DELIVERED")

    def test_missing_bom_blocks_only_that_order(self):
        row = self.decision("SO-1004")[0]
        self.assertEqual((row["decision"], row["reason"]), ("BLOCKED", "BLOCKED_MISSING_BOM"))
        self.assertEqual(self.decision("SO-1001")[0]["decision"], "PICK")

    def test_insufficient_packaging_blocks_order_and_issues_nothing_for_it(self):
        blocked = [b for b in self.plan["blocked"] if b["so_no"] == "SO-1006"][0]
        self.assertEqual(blocked["reason"], "BLOCKED_INSUFFICIENT_PACKAGING")
        issued_orders = {i["so_no"] for items in self.plan["issues_by_slot"].values() for i in items}
        self.assertNotIn("SO-1006", issued_orders)

    def test_unknown_slot_is_never_picked(self):
        self.assertEqual(self.decision("SO-1008")[0]["reason"], "UNKNOWN_SLOT")
        self.assertEqual(self.decision("SO-1008")[0]["decision"], "BLOCKED")

    def test_stock_is_allocated_deterministically(self):
        self.assertEqual(self.plan["stock_after"]["BOX-S"], "6")
        again = wp.plan_wave(self.orders, self.bom, self.stock)
        self.assertEqual(again["stock_after"], self.plan["stock_after"])

    def test_outputs_are_pending_and_never_posted(self):
        out = wp.write_outputs(self.plan, self.staging, "20260821", dry_run=True)
        self.assertTrue(out["picklist_files"])
        for f in out["material_issue_files"]:
            record = json.loads(Path(f).read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "PENDING")
            self.assertIsNone(record["approved_by"])
            self.assertEqual(record["payload"]["doctype"], "Stock Entry")
            self.assertEqual(record["payload"]["stock_entry_type"], "Material Issue")

    def test_picklist_file_name_matches_spec(self):
        out = wp.write_outputs(self.plan, self.staging, "20260821", dry_run=True)
        names = {Path(p).name for p in out["picklist_files"]}
        self.assertIn("wave_picklist_20260821_WEBSHOP_SHIPROCKET.csv", names)

    def test_missing_columns_refused(self):
        bad = self.staging / "bad.csv"
        bad.write_text("so_no,sku_code\nSO-1,KT-02\n", encoding="utf-8")
        with self.assertRaises(wp.WaveError):
            wp.read_orders_csv(bad)

    def test_bad_stock_number_refused(self):
        bad = self.staging / "bom.json"
        bad.write_text(json.dumps({"bom": {}, "stock": {"BOX-S": "lots"}}), encoding="utf-8")
        with self.assertRaises(wp.WaveError):
            wp.load_bom(bad)

    def test_cli_dry_run_returns_pending(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = wp.run(["--dry-run", "--staging-dir", str(self.staging), "--stamp", "20260821"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["status"], "PENDING")


if __name__ == "__main__":
    unittest.main()
