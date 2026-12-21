import csv
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import china_import_calculator as cic  # noqa: E402

RULES_PATH = SCRIPTS / "config" / "import_customs_rules.json"
FIXTURE = SCRIPTS / "tests" / "fixtures" / "china_shipment_sample.csv"
D = Decimal


def rules(**overrides):
    base = {
        "ca_verified": True, "default_fx_buffer_pct": 0, "sws_pct_of_bcd": 10, "landing_charge_pct": 0,
        "importer": {"name": "Test Co", "address": "Chennai", "customer_care": "care@example.test"},
        "default_port_code": "INMAA1",
        "watchlists": {
            "WPC": {"keywords": ["bluetooth", "earbud"]},
            "FSSAI": {"keywords": ["masala", "tea", "edible"], "exclude_if": ["organizer", "rack", "holder", "stand"]},
            "BIS": {"keywords": ["kettle", "led", "light bar", "rechargeable"]},
            "CPCB_EPR": {"keywords": ["plastic", "pp", "abs", "packaging"]},
            "LMPC": {"keywords": ["g pack"], "default_for_consumer_retail": True, "bulk_exempt_flag": "is_bulk_b2b"},
        },
        "lmpc_required_fields": ["importer_name"],
    }
    base.update(overrides)
    return base


def row(**kw):
    base = {
        "shipment_id": "SHP-T-1", "supplier_name": "Fake Supplier", "incoterm": "FOB", "currency": "USD",
        "fx_rate_inr": "80", "freight_total_foreign": "0", "insurance_total_foreign": "0",
        "cha_and_local_inr": "0", "sku_code": "X-1", "product_name": "Plain Item", "hsn_code": "9999",
        "qty": "100", "unit_fob_foreign": "1.00", "unit_weight_kg": "0.5", "unit_cbm": "0.001",
        "bcd_pct": "10", "igst_pct": "18",
    }
    base.update({k: str(v) for k, v in kw.items()})
    return base


class AllocationTests(unittest.TestCase):
    def test_allocate_sums_exactly_to_total(self):
        parts = cic.allocate(D("100.00"), [D("1"), D("1"), D("1")])
        self.assertEqual(sum(parts, D(0)), D("100.00"))

    def test_allocate_rejects_zero_basis(self):
        with self.assertRaises(cic.ImportError_):
            cic.allocate(D("10"), [D("0"), D("0")])

    def test_freight_follows_cbm_not_fob(self):
        lines = [row(sku_code="BIG", qty=100, unit_cbm="0.01", unit_fob_foreign="1.00", freight_total_foreign="300"),
                 row(sku_code="SMALL", qty=100, unit_cbm="0.02", unit_fob_foreign="10.00", freight_total_foreign="300")]
        out = cic.process_shipment("SHP-T-1", lines, rules(), dry_run=True)
        by = {l["sku_code"]: l for l in out["lines"]}
        # CBM totals are 1.0 and 2.0 -> freight split 100 : 200 USD -> 8000 and 16000 INR at FX 80.
        self.assertEqual(D(by["BIG"]["freight_inr"]), D("8000.00"))
        self.assertEqual(D(by["SMALL"]["freight_inr"]), D("16000.00"))
        self.assertTrue(out["reconciliation"]["ok"])

    def test_insurance_follows_fob_value(self):
        lines = [row(sku_code="A", qty=100, unit_fob_foreign="1.00", insurance_total_foreign="10"),
                 row(sku_code="B", qty=100, unit_fob_foreign="3.00", insurance_total_foreign="10")]
        out = cic.process_shipment("SHP-T-1", lines, rules(), dry_run=True)
        by = {l["sku_code"]: l for l in out["lines"]}
        # FOB 100 : 300 -> insurance 2.5 : 7.5 USD -> 200 : 600 INR
        self.assertEqual(D(by["A"]["insurance_inr"]), D("200.00"))
        self.assertEqual(D(by["B"]["insurance_inr"]), D("600.00"))


class DutyTests(unittest.TestCase):
    def test_bcd_and_sws_are_cogs_igst_is_itc_only(self):
        # One line: 100 x 1.00 USD at 80 INR = 8000 AV; BCD 10% = 800; SWS 10% of BCD = 80;
        # IGST 18% on (8000 + 800 + 80) = 1598.40 (ITC, excluded from COGS).
        out = cic.process_shipment("SHP-T-1", [row()], rules(), dry_run=True)
        line = out["lines"][0]
        self.assertEqual(D(line["assessable_value_inr"]), D("8000.00"))
        self.assertEqual(D(line["bcd_inr"]), D("800.00"))
        self.assertEqual(D(line["sws_inr"]), D("80.00"))
        self.assertEqual(D(line["customs_igst_itc_inr"]), D("1598.40"))
        self.assertEqual(D(line["true_landed_line_inr"]), D("8880.00"))
        self.assertEqual(D(line["unit_true_landed_cost_inr"]), D("88.80"))
        self.assertIn("IGST", line["cogs_excludes"])

    def test_cif_includes_freight_and_insurance_before_duty(self):
        lines = [row(freight_total_foreign="100", insurance_total_foreign="10")]
        out = cic.process_shipment("SHP-T-1", lines, rules(), dry_run=True)
        line = out["lines"][0]
        # FOB 100 USD + freight 100 USD + insurance 10 USD = 210 USD at 80 INR = 16800 CIF; BCD 10% = 1680
        self.assertEqual(D(line["cif_inr"]), D("16800.00"))
        self.assertEqual(D(line["bcd_inr"]), D("1680.00"))

    def test_cha_is_added_to_true_landed_not_to_duty_base(self):
        lines = [row(cha_and_local_inr="500")]
        out = cic.process_shipment("SHP-T-1", lines, rules(), dry_run=True)
        line = out["lines"][0]
        self.assertEqual(D(line["assessable_value_inr"]), D("8000.00"))
        self.assertEqual(D(line["true_landed_line_inr"]), D("9380.00"))


class ComplianceTests(unittest.TestCase):
    def test_watchlist_flags_match_product_text(self):
        flags = cic.match_watchlists("Bluetooth Earbuds TWS 8518", rules())
        self.assertIn("WPC", [f["regime"] for f in flags])

    def test_plain_product_has_no_flags(self):
        self.assertEqual(cic.match_watchlists("Stainless Steel Lunch Box 7323", rules()), [])

    def test_lmpc_label_incomplete_with_placeholder_importer(self):
        r = rules(importer={"name": "[REPLACE_COMPANY_LEGAL_NAME]", "address": "Chennai", "customer_care": "x@y.test"})
        out = cic.process_shipment("SHP-T-1", [row(product_name="Garam Masala 100g Pack", hsn_code="0910")], r, dry_run=True)
        label = out["compliance"][0]["lmpc_label"]
        self.assertIsNotNone(label)
        self.assertEqual(label["status"], "INCOMPLETE")
        self.assertIn("importer_name", label["missing_fields"])

    def test_consumer_retail_sku_gets_lmpc_by_default(self):
        out = cic.process_shipment("SHP-T-1", [row(product_name="Plain Item")], rules(), dry_run=True)
        self.assertEqual(out["compliance"][0]["status"], "REVIEW")
        self.assertIn("LMPC", [t["regime"] for t in out["compliance"][0]["triggers"]])
        self.assertIsNotNone(out["compliance"][0]["lmpc_label"])

    def test_bulk_b2b_sku_is_exempt_from_default_lmpc(self):
        out = cic.process_shipment("SHP-T-1", [row(product_name="Plain Item", is_bulk_b2b="yes")], rules(), dry_run=True)
        self.assertEqual(out["compliance"][0]["status"], "CLEAR")
        self.assertIsNone(out["compliance"][0]["lmpc_label"])

    def test_whole_word_matching_avoids_substring_false_positives(self):
        self.assertEqual(cic.match_watchlists("Shipping Carton Steam Cleaner", rules()), [])
        self.assertEqual(cic.match_watchlists("Carpet Cleaner Environment", rules()), [])

    def test_g_pack_still_matches_after_digit(self):
        self.assertIn("LMPC", [f["regime"] for f in cic.match_watchlists("Garam Masala 100g Pack", rules())])

    def test_kitchen_organizer_is_not_fssai_but_is_epr_and_bis_clean(self):
        flags = {f["regime"] for f in cic.match_watchlists("360 Rotating Kitchen Spice Organizer (PP/ABS)", rules())}
        self.assertNotIn("FSSAI", flags)
        self.assertIn("CPCB_EPR", flags)

    def test_real_masala_still_triggers_fssai(self):
        flags = {f["regime"] for f in cic.match_watchlists("Masala Tea 100g", rules())}
        self.assertIn("FSSAI", flags)

    def test_led_light_bar_triggers_bis(self):
        flags = {f["regime"] for f in cic.match_watchlists("Rechargeable Motion-Sensor LED Light Bar", rules())}
        self.assertIn("BIS", flags)

    def test_fx_buffer_override_changes_effective_rate(self):
        base = cic.process_shipment("SHP-T-1", [row()], rules(default_fx_buffer_pct=1.5), dry_run=True)
        exact = cic.process_shipment("SHP-T-1", [row()], rules(default_fx_buffer_pct=0), dry_run=True)
        self.assertEqual(base["fx_effective_inr"], "81.2000")
        self.assertEqual(exact["fx_effective_inr"], "80.0000")
        self.assertEqual(exact["fx_buffer_pct_used"], "0")

    def test_bis_action_present_for_kettle(self):
        out = cic.process_shipment("SHP-T-1", [row(product_name="Electric Kettle")], rules(), dry_run=True)
        self.assertTrue(any("BIS" in a for a in out["compliance"][0]["required_actions"]))


class GuardTests(unittest.TestCase):
    def test_ca_unverified_rules_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "r.json"
            p.write_text(__import__("json").dumps(rules(ca_verified=False)), encoding="utf-8")
            _, warnings = cic.load_rules(p)
        self.assertTrue(any("CA-UNVERIFIED" in w for w in warnings))

    def test_real_rules_file_is_ca_unverified(self):
        _, warnings = cic.load_rules(RULES_PATH)
        self.assertTrue(any("CA-UNVERIFIED" in w for w in warnings))

    def test_refuses_non_fob_exw_incoterm(self):
        with self.assertRaises(cic.ImportError_):
            cic.process_shipment("SHP-T-1", [row(incoterm="DDP")], rules(), dry_run=True)

    def test_refuses_unsupported_currency(self):
        with self.assertRaises(cic.ImportError_):
            cic.process_shipment("SHP-T-1", [row(currency="EUR")], rules(), dry_run=True)

    def test_exw_adds_shipment_warning(self):
        out = cic.process_shipment("SHP-T-1", [row(incoterm="EXW")], rules(), dry_run=True)
        self.assertTrue(any("EXW" in w for w in out["warnings"]))

    def test_output_is_pending_and_unapproved(self):
        out = cic.process_shipment("SHP-T-1", [row()], rules(), dry_run=True)
        self.assertEqual(out["status"], "PENDING")
        self.assertIsNone(out["approved_by"])
        self.assertEqual(out["bill_of_entry"]["status"], "PENDING_CHA_FILING")

    def test_fixture_end_to_end_writes_pending_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            result = cic.run_manifests([FIXTURE], rules(), staging, dry_run=True)
            self.assertEqual(result["status"], "PENDING")
            out_file = staging / "import_costing_SHP-CN-0001.json"
            self.assertTrue(out_file.exists())
            data = __import__("json").loads(out_file.read_text(encoding="utf-8"))
            self.assertTrue(data["reconciliation"]["ok"])
            self.assertEqual(len(data["lines"]), 4)

    def test_fixture_totals_reconcile_to_manifest(self):
        with FIXTURE.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        out = cic.process_shipment("SHP-CN-0001", rows, rules(), dry_run=True)
        self.assertEqual(D(out["reconciliation"]["freight_diff_inr"]), D("0"))
        self.assertEqual(D(out["reconciliation"]["cha_diff_inr"]), D("0"))


if __name__ == "__main__":
    unittest.main()
