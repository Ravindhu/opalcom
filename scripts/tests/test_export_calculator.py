import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import export_calculator as ec  # noqa: E402

FIX = SCRIPTS / "tests" / "fixtures"
MANIFEST = FIX / "export_manifest_sample.csv"
RECEIVABLES = FIX / "export_receivables_sample.csv"
AS_OF = date(2026, 12, 21)
D = Decimal


def rules(**overrides):
    base = json.loads(ec.RULES_PATH.read_text(encoding="utf-8"))
    base.update(overrides)
    return base


def line(**kw):
    base = {
        "export_id": "EXP-T-1", "export_model": "B2B_CARGO", "buyer_or_destination_fc": "Test Buyer",
        "destination_country": "DE", "incoterm": "FOB", "gst_mode": "LUT_ZERO_RATED", "currency": "USD",
        "fx_rate_inr": "80", "freight_total_foreign": "0", "insurance_total_foreign": "0", "cha_and_port_inr": "0",
        "sku_code": "T-1", "product_name": "Plain Widget", "hsn_code": "8481", "qty": "100",
        "ex_factory_cost_inr": "100", "export_packaging_inr": "0", "unit_weight_kg": "0.5", "unit_cbm": "0.001",
        "target_unit_price_foreign": "10", "rodtep_pct": "", "dbk_pct": "", "domestic_itc_paid_inr": "500",
    }
    base.update({k: str(v) for k, v in kw.items()})
    return base


def rec(days_old: int, **kw):
    base = {
        "invoice_id": "INV-T", "export_model": "B2B_CARGO", "buyer": "Buyer", "destination_country": "DE",
        "currency": "EUR", "invoice_amount_foreign": "100", "realized_amount_foreign": "0",
        "shipment_date": (AS_OF - timedelta(days=days_old)).isoformat(), "ebrc_no": "EBRC-FAKE-1", "firc_no": "",
    }
    base.update({k: str(v) for k, v in kw.items()})
    return base


def fixture_exports():
    with MANIFEST.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    return ec.group(rows)


class ConfigTests(unittest.TestCase):
    def test_rules_are_ca_unverified(self):
        _, warnings = ec.load_rules(ec.RULES_PATH)
        self.assertTrue(any("CA-UNVERIFIED" in w for w in warnings))

    def test_lut_is_placeholder_and_incentives_default_to_zero(self):
        r = rules()
        self.assertEqual(r["lut"]["lut_arn"], "TODO_LUT_ARN")
        self.assertEqual(r["incentives"]["rodtep"]["default_pct"], 0.0)
        self.assertEqual(r["incentives"]["duty_drawback"]["default_pct"], 0.0)
        self.assertFalse(r["incentives"]["rodtep"]["ca_verified"])

    def test_margin_floors_match_spec(self):
        r = rules()
        self.assertEqual(r["margin_floor_pct"]["B2B_CARGO"], 25.0)
        self.assertEqual(r["margin_floor_pct"]["AMAZON_GLOBAL_FBA"], 25.0)
        self.assertEqual(r["margin_floor_pct"]["B2C_COURIER_CSBV"], 28.0)


class AllocationTests(unittest.TestCase):
    def test_every_fixture_export_reconciles(self):
        for eid, lines in fixture_exports().items():
            out = ec.process_export(eid, lines, rules(), D("1.0"))
            self.assertTrue(out["reconciliation"]["ok"], eid)
            self.assertEqual(out["status"], "PENDING")
            self.assertIsNone(out["approved_by"])

    def test_freight_by_cbm_and_insurance_by_value(self):
        lines = [
            line(sku_code="A", qty="100", unit_cbm="0.01", target_unit_price_foreign="10"),
            line(sku_code="B", qty="100", unit_cbm="0.02", target_unit_price_foreign="20"),
        ]
        for l in lines:
            l["freight_total_foreign"] = "300"
            l["insurance_total_foreign"] = "30"
        out = ec.process_export("EXP-T-1", lines, rules(), D("0"))
        by = {l["sku_code"]: l for l in out["lines"]}
        # CBM totals 1.0 : 2.0 -> freight 300 USD x 80 = 24000 INR split 8000 : 16000
        self.assertEqual(D(by["A"]["freight_alloc_inr"]), D("8000.00"))
        self.assertEqual(D(by["B"]["freight_alloc_inr"]), D("16000.00"))
        # Gross 80000 : 160000 -> insurance 30 x 80 = 2400 split 800 : 1600
        self.assertEqual(D(by["A"]["insurance_alloc_inr"]), D("800.00"))
        self.assertEqual(D(by["B"]["insurance_alloc_inr"]), D("1600.00"))
        self.assertEqual(out["allocation_basis"], "CBM")


class RefusalTests(unittest.TestCase):
    def test_refuses_invalid_model(self):
        with self.assertRaises(ec.ExportError):
            ec.process_export("EXP-T-1", [line(export_model="DOMESTIC")], rules(), D("1"))

    def test_refuses_invalid_incoterm(self):
        with self.assertRaises(ec.ExportError):
            ec.process_export("EXP-T-1", [line(incoterm="DAP")], rules(), D("1"))

    def test_refuses_invalid_gst_mode(self):
        with self.assertRaises(ec.ExportError):
            ec.process_export("EXP-T-1", [line(gst_mode="EXEMPT")], rules(), D("1"))

    def test_refuses_invalid_currency(self):
        with self.assertRaises(ec.ExportError):
            ec.process_export("EXP-T-1", [line(currency="JPY")], rules(), D("1"))

    def test_live_mode_refused_for_quote_and_fema(self):
        with tempfile.TemporaryDirectory() as tmp:
            for argv in (
                ["--mode", "quote", "--input", str(MANIFEST), "--staging-dir", tmp],
                ["--mode", "fema-audit", "--input", str(RECEIVABLES), "--staging-dir", tmp],
            ):
                with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                    code = ec.run(argv)
                self.assertEqual(code, ec.EXIT_REFUSED)
                self.assertIn("live mode is not built", out.getvalue())
            self.assertEqual(list(Path(tmp).glob("*.json")), [])


class GstTests(unittest.TestCase):
    def test_lut_tracks_rfd01_itc_refund_and_no_igst(self):
        out = ec.process_export("EXP-T-1", [line()], rules(), D("1"))
        gst = out["lines"][0]["gst"]
        self.assertEqual(gst["mode"], "LUT_ZERO_RATED")
        self.assertEqual(D(gst["rfd01_unutilised_itc_refund_inr"]), D("500.00"))
        self.assertEqual(D(gst["igst_refund_inr"]), D("0"))

    def test_with_igst_tracks_refundable_igst(self):
        out = ec.process_export("EXP-T-1", [line(gst_mode="WITH_IGST")], rules(), D("1"))
        gst = out["lines"][0]["gst"]
        # gross 100 x 10 x 80 = 80000; 18% = 14400
        self.assertEqual(D(gst["igst_refund_inr"]), D("14400.00"))
        self.assertEqual(D(gst["rfd01_unutilised_itc_refund_inr"]), D("0"))

    def test_todo_lut_arn_emits_prominent_warning(self):
        out = ec.process_export("EXP-T-1", [line()], rules(), D("1"))
        self.assertTrue(any(w.startswith("PROMINENT") for w in out["compliance_warnings"]))

    def test_entered_lut_arn_clears_warning(self):
        r = rules()
        r["lut"]["lut_arn"] = "AD330326000001X"
        out = ec.process_export("EXP-T-1", [line()], r, D("1"))
        self.assertFalse(any(w.startswith("PROMINENT") for w in out["compliance_warnings"]))

    def test_ddp_and_exw_emit_incoterm_warnings(self):
        ddp = ec.process_export("EXP-T-1", [line(incoterm="DDP")], rules(), D("1"))
        exw = ec.process_export("EXP-T-1", [line(incoterm="EXW")], rules(), D("1"))
        self.assertTrue(any("DDP" in w for w in ddp["warnings"]))
        self.assertTrue(any("EXW" in w for w in exw["warnings"]))


class MarginTests(unittest.TestCase):
    def test_haircut_reduces_net_realization(self):
        zero = ec.process_export("EXP-T-1", [line()], rules(), D("0"))
        one = ec.process_export("EXP-T-1", [line()], rules(), D("1"))
        self.assertEqual(D(zero["lines"][0]["net_realization_inr"]), D("80000.00"))
        self.assertEqual(D(one["lines"][0]["net_realization_inr"]), D("79200.00"))
        self.assertEqual(one["fx_haircut_pct_used"], "1")

    def test_threshold_pass_and_reject_at_floor(self):
        base = ec.process_export("EXP-T-1", [line()], rules(), D("0"))
        m = D(base["lines"][0]["margin_pct"])
        r_pass = rules()
        r_pass["margin_floor_pct"]["B2B_CARGO"] = float(m) - 0.5
        r_reject = rules()
        r_reject["margin_floor_pct"]["B2B_CARGO"] = float(m) + 0.5
        self.assertEqual(ec.process_export("EXP-T-1", [line()], r_pass, D("0"))["lines"][0]["margin_status"], "PASS")
        self.assertEqual(ec.process_export("EXP-T-1", [line()], r_reject, D("0"))["lines"][0]["margin_status"], "REJECTED_BELOW_FLOOR")

    def test_floor_is_keyed_by_export_model(self):
        r = rules()
        r["margin_floor_pct"]["B2B_CARGO"] = 99.0
        r["margin_floor_pct"]["B2C_COURIER_CSBV"] = 0.0
        b2b = ec.process_export("EXP-T-1", [line(export_model="B2B_CARGO")], r, D("0"))
        b2c = ec.process_export("EXP-T-1", [line(export_model="B2C_COURIER_CSBV", destination_country="AE")], r, D("0"))
        self.assertEqual(b2b["lines"][0]["margin_status"], "REJECTED_BELOW_FLOOR")
        self.assertEqual(b2c["lines"][0]["margin_status"], "PASS")

    def test_rejected_lines_are_excluded_from_payload(self):
        r = rules()
        r["margin_floor_pct"]["B2B_CARGO"] = 99.0
        out = ec.process_export("EXP-T-1", [line()], r, D("0"))
        self.assertEqual(out["erp_payload"]["items"], [])
        self.assertEqual(out["erp_payload"]["excluded_skus"], ["T-1"])
        self.assertEqual(out["margin_floor_breaches"], ["T-1"])

    def test_csbv_value_limit_warning(self):
        r = rules(courier_csbv_value_limit_inr=1000)
        out = ec.process_export("EXP-T-1", [line(export_model="B2C_COURIER_CSBV", destination_country="AE")], r, D("0"))
        self.assertTrue(any("CSB-V value limit exceeded" in w for w in out["compliance_warnings"]))


class PayloadAndComplianceTests(unittest.TestCase):
    def test_amazon_fba_is_stock_transfer_not_sale(self):
        out = ec.process_export("EXP-T-1", [line(export_model="AMAZON_GLOBAL_FBA", buyer_or_destination_fc="Amazon FBA - US", destination_country="US")], rules(), D("0"))
        self.assertEqual(out["erp_payload"]["doctype"], "Stock Entry")
        self.assertEqual(out["erp_payload"]["stock_entry_type"], "Material Transfer")
        self.assertEqual(out["erp_payload"]["to_warehouse"], "Amazon FBA - US")
        self.assertIn("not a sale", out["erp_payload"]["note"])

    def test_b2b_payload_is_sales_invoice_pending(self):
        out = ec.process_export("EXP-T-1", [line()], rules(), D("0"))
        self.assertEqual(out["erp_payload"]["doctype"], "Sales Invoice")
        self.assertEqual(out["erp_payload"]["status"], "PENDING")
        self.assertFalse(out["erp_payload"]["field_names_verified"])

    def test_scomet_hit_holds_sku(self):
        out = ec.process_export("EXP-T-1", [line(product_name="Camera Drone Kit", hsn_code="8806")], rules(), D("0"))
        self.assertEqual(out["lines"][0]["compliance_status"], "HOLD")
        self.assertEqual(out["hold_skus"], ["T-1"])
        self.assertEqual(out["erp_payload"]["items"], [])

    def test_bamboo_board_triggers_phyto_review(self):
        out = ec.process_export("EXP-T-1", [line(product_name="Bamboo Cutting Board Set", hsn_code="4419")], rules(), D("0"))
        self.assertEqual(out["lines"][0]["compliance_status"], "REVIEW")
        self.assertIn("PHYTO_FUMIGATION", [t["regime"] for t in out["lines"][0]["triggers"]])

    def test_fixture_margin_outcomes(self):
        exports = fixture_exports()
        outcomes = {}
        for eid, lines in exports.items():
            out = ec.process_export(eid, lines, rules(), D("1.0"))
            for l in out["lines"]:
                outcomes[l["sku_code"]] = l["margin_status"]
        self.assertEqual(outcomes["STN-01"], "PASS")
        self.assertEqual(outcomes["STN-02"], "REJECTED_BELOW_FLOOR")
        self.assertEqual(outcomes["AMZ-01"], "REJECTED_BELOW_FLOOR")
        self.assertEqual(outcomes["AMZ-02"], "PASS")
        self.assertEqual(outcomes["CRS-01"], "PASS")


class FemaTests(unittest.TestCase):
    def test_230_days_standard_warns_not_breach(self):
        r = ec.audit_receivables([rec(230)], rules(), AS_OF)["items"][0]
        self.assertIn("AGE_WARNING", r["flags"])
        self.assertNotIn("BREACH_REALIZATION_WINDOW", r["flags"])
        self.assertEqual(r["status"], "ACTION")

    def test_295_days_standard_breaches(self):
        r = ec.audit_receivables([rec(295)], rules(), AS_OF)["items"][0]
        self.assertIn("BREACH_REALIZATION_WINDOW", r["flags"])
        self.assertEqual(r["status"], "ESCALATE_CA")

    def test_270_days_is_still_within_window(self):
        r = ec.audit_receivables([rec(270)], rules(), AS_OF)["items"][0]
        self.assertNotIn("BREACH_REALIZATION_WINDOW", r["flags"])
        self.assertEqual(r["days_left"], 0)

    def test_fba_uses_450_day_window_and_390_warning(self):
        quiet = ec.audit_receivables([rec(230, export_model="AMAZON_GLOBAL_FBA")], rules(), AS_OF)["items"][0]
        self.assertEqual(quiet["window_limit_days"], 450)
        self.assertNotIn("AGE_WARNING", quiet["flags"])
        self.assertNotIn("BREACH_REALIZATION_WINDOW", quiet["flags"])
        warned = ec.audit_receivables([rec(390, export_model="AMAZON_GLOBAL_FBA")], rules(), AS_OF)["items"][0]
        self.assertIn("AGE_WARNING", warned["flags"])
        self.assertNotIn("BREACH_REALIZATION_WINDOW", warned["flags"])
        breach = ec.audit_receivables([rec(508, export_model="AMAZON_GLOBAL_FBA")], rules(), AS_OF)["items"][0]
        self.assertIn("BREACH_REALIZATION_WINDOW", breach["flags"])

    def test_standard_warning_fires_at_day_210(self):
        below = ec.audit_receivables([rec(209)], rules(), AS_OF)["items"][0]
        at = ec.audit_receivables([rec(210)], rules(), AS_OF)["items"][0]
        self.assertNotIn("AGE_WARNING", below["flags"])
        self.assertIn("AGE_WARNING", at["flags"])

    def test_core_margin_is_floor_basis_until_incentives_verified(self):
        r = rules()
        r["incentives"]["rodtep"]["default_pct"] = 10.0
        out = ec.process_export("EXP-T-1", [line()], r, D("0"))
        l = out["lines"][0]
        self.assertEqual(l["margin_basis"], "CORE_EXCLUDES_INCENTIVES")
        self.assertLess(D(l["core_margin_pct"]), D(l["total_margin_pct"]))
        self.assertEqual(D(l["margin_pct"]), D(l["core_margin_pct"]))

    def test_floor_stays_on_core_margin_even_when_incentives_verified(self):
        r = rules()
        r["incentives"]["rodtep"]["default_pct"] = 10.0
        r["incentives"]["rodtep"]["ca_verified"] = True
        r["incentives"]["duty_drawback"]["ca_verified"] = True
        out = ec.process_export("EXP-T-1", [line()], r, D("0"))
        l = out["lines"][0]
        self.assertEqual(l["margin_basis"], "CORE_EXCLUDES_INCENTIVES")
        self.assertEqual(D(l["margin_pct"]), D(l["core_margin_pct"]))
        self.assertLess(D(l["core_margin_pct"]), D(l["total_margin_pct"]))
        # RoDTEP 10% of gross 80000 = 8000 added to realization
        self.assertEqual(D(l["rodtep_inr"]), D("8000.00"))

    def test_incentive_upside_cannot_rescue_a_core_margin_breach(self):
        r = rules()
        r["incentives"]["rodtep"]["default_pct"] = 10.0
        r["incentives"]["rodtep"]["ca_verified"] = True
        r["incentives"]["duty_drawback"]["ca_verified"] = True
        base = ec.process_export("EXP-T-1", [line()], rules(), D("0"))
        core = D(base["lines"][0]["core_margin_pct"])
        r["margin_floor_pct"]["B2B_CARGO"] = float(core) + 0.5
        out = ec.process_export("EXP-T-1", [line()], r, D("0"))
        l = out["lines"][0]
        self.assertGreaterEqual(D(l["total_margin_pct"]), D(str(float(core) + 0.5)))
        self.assertEqual(l["margin_status"], "REJECTED_BELOW_FLOOR")

    def test_margin_pct_uses_net_realization_as_denominator(self):
        out = ec.process_export("EXP-T-1", [line()], rules(), D("1"))
        l = out["lines"][0]
        # net 79200, cost 10000 -> core margin 69200 -> 87.37%
        self.assertEqual(D(l["core_margin_inr"]), D("69200.00"))
        self.assertEqual(D(l["core_margin_pct"]), D("87.37"))

    def test_settled_items_are_skipped(self):
        audit = ec.audit_receivables([rec(120, invoice_amount_foreign="100", realized_amount_foreign="100")], rules(), AS_OF)
        self.assertEqual(audit["items"], [])
        self.assertEqual(audit["summary"]["settled_skipped"], 1)

    def test_missing_ebrc_and_firc_flags(self):
        r = ec.audit_receivables([rec(36, ebrc_no="", realized_amount_foreign="20", firc_no="")], rules(), AS_OF)["items"][0]
        self.assertIn("MISSING_EBRC", r["flags"])
        self.assertIn("MISSING_FIRC", r["flags"])

    def test_fixture_audit_breaches_and_settled(self):
        with RECEIVABLES.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        audit = ec.audit_receivables(rows, rules(), AS_OF)
        breaches = {i["invoice_id"] for i in audit["items"] if "BREACH_REALIZATION_WINDOW" in i["flags"]}
        self.assertEqual(breaches, {"INV-002", "INV-004"})
        self.assertEqual(audit["summary"]["settled_skipped"], 1)
        self.assertEqual(audit["summary"]["breaches"], 2)

    def test_invalid_export_model_refused(self):
        with self.assertRaises(ec.ExportError):
            ec.audit_receivables([rec(10, export_model="DOMESTIC")], rules(), AS_OF)


class CliTests(unittest.TestCase):
    def test_dry_run_quote_writes_pending_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                code = ec.run(["--mode", "quote", "--input", str(MANIFEST), "--dry-run", "--staging-dir", tmp])
            self.assertEqual(code, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(len(data["exports"]), 3)
            self.assertEqual({e["export_model"] for e in data["exports"]}, set(ec.MODELS))
            for eid in ("EXP-B2B-01", "EXP-AMZ-01", "EXP-C-01"):
                f = Path(tmp) / f"export_costing_{eid}.json"
                self.assertTrue(f.exists())
                self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["status"], "PENDING")

    def test_dry_run_fema_writes_pending_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                code = ec.run(["--mode", "fema-audit", "--input", str(RECEIVABLES), "--as-of", "2026-12-21", "--dry-run", "--staging-dir", tmp])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["summary"]["breaches"], 2)
            self.assertTrue((Path(tmp) / "fema_audit_2026-12-21.json").exists())

    def test_fx_haircut_override_out_of_range_refused(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = ec.run(["--mode", "quote", "--input", str(MANIFEST), "--dry-run", "--fx-haircut", "9"])
        self.assertEqual(code, ec.EXIT_REFUSED)


if __name__ == "__main__":
    unittest.main()
