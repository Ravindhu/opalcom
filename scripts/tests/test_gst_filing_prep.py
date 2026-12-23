"""GST filing packet: GSTR-1 tables and TCS, GSTR-1A deltas, GSTR-2B + BoE ITC matching, GSTR-3B payable, D9 enforcement."""
import copy
import csv
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gst_filing_prep as g  # noqa: E402

RULES = g.load_rules()
PERIOD = "2026-12"


def sale(**kw):
    base = {"invoice_no": "T-1", "invoice_date": "2026-12-01", "channel": "webshop", "supplier_gstin": "33AAAAA0000A1Z5",
            "place_of_supply": "33", "buyer_gstin": "", "hsn": "7323", "qty": "1", "taxable_value": "100.00",
            "gst_rate": "18", "cgst": "9.00", "sgst": "9.00", "igst": "0.00", "cess": "0.00", "is_credit_note": "no",
            "original_invoice_no": "", "gst_mode": "WITH_IGST", "shipping_bill_no": "", "shipping_bill_date": "",
            "port_code": "", "invoice_value": "118.00"}
    base.update({k: str(v) for k, v in kw.items()})
    return g.normalise_sale(base)


class Gstr1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rows = [g.normalise_sale(r) for r in g.read_csv(g.FIXTURE_DIR / f"sales_invoices_{PERIOD}.csv")]
        cls.valid, cls.exc = g.split_sales(rows, RULES)
        cls.g1 = g.build_gstr1(cls.valid, cls.exc, RULES)
        cls.tables = cls.g1["tables"]

    def test_b2b_table4(self):
        self.assertEqual([r["invoice_no"] for r in self.tables["4_b2b"]], ["INV-B2B-001", "INV-B2B-002"])
        t = self.g1["totals"]["table4_b2b"]
        self.assertEqual((t["taxable"], t["igst"], t["cgst"], t["sgst"]),
                         (Decimal("70000.00"), Decimal("9000.00"), Decimal("1800.00"), Decimal("1800.00")))

    def test_b2c_large_table5_is_strictly_over_threshold_and_interstate(self):
        self.assertEqual([r["invoice_no"] for r in self.tables["5_b2c_large"]], ["INV-B2CL-001"])
        self.assertEqual(self.g1["totals"]["table5_b2c_large"]["igst"], Decimal("45762.71"))

    def test_b2c_small_table7_nets_credit_note_by_state_and_rate(self):
        by_place = {r["place_of_supply"]: r for r in self.tables["7_b2c_small"]}
        self.assertEqual(by_place["27"]["taxable"], Decimal("36000.00"))  # 40000 - 4000
        self.assertEqual(by_place["27"]["igst"], Decimal("6480.00"))      # 7200 - 720
        self.assertEqual(by_place["27"]["credit_note_count"], 1)
        self.assertEqual(by_place["33"]["taxable"], Decimal("30000.00"))  # 20000 + 10000
        self.assertEqual(by_place["33"]["cgst"], Decimal("2700.00"))
        self.assertEqual(by_place["29"]["igst"], Decimal("2700.00"))

    def test_exports_table6a_only_valid_rows_and_missing_shipping_bill_excluded(self):
        self.assertEqual({r["invoice_no"] for r in self.tables["6a_exports"]}, {"INV-EXP-LUT-01", "INV-EXP-IGST-01"})
        self.assertEqual(self.g1["totals"]["table6a_exports"]["taxable"], Decimal("455360.00"))
        self.assertEqual([e["invoice_no"] for e in self.g1["exceptions_excluded"]], ["INV-EXP-LUT-02"])
        self.assertIn("shipping bill", self.g1["exceptions_excluded"][0]["reason"])

    def test_hsn_table12_totals_equal_liability_totals(self):
        hsn = {h["hsn"]: h for h in self.tables["12_hsn"]}
        self.assertEqual((hsn["7323"]["qty"], hsn["7323"]["taxable"]), (1396, Decimal("715597.29")))
        self.assertEqual((hsn["7615"]["qty"], hsn["7615"]["igst"]), (145, Decimal("17100.00")))
        igst = sum(h["igst"] for h in hsn.values())
        cgst = sum(h["cgst"] for h in hsn.values())
        self.assertEqual(igst, Decimal("78342.71"))
        self.assertEqual(cgst, Decimal("4500.00"))

    def test_tcs_matches_statement_for_marketplaces_only(self):
        stmt = g.read_csv(g.FIXTURE_DIR / f"tcs_statement_{PERIOD}.csv")
        tcs = g.build_tcs(self.valid, stmt, RULES)
        self.assertEqual(tcs["total_expected_inr"], Decimal("355.00"))
        self.assertEqual(tcs["total_per_statement_inr"], Decimal("355.00"))
        self.assertTrue(all(r["status"] == "OK" for r in tcs["rows"]))

    def test_tcs_variance_over_tolerance_is_flagged(self):
        stmt = [{"supplier_gstin": "33AAAAA0000A1Z5", "channel": "marketplace_flipkart", "tcs_amount": "70.00"}]
        tcs = g.build_tcs(self.valid, stmt, RULES)
        flk = [r for r in tcs["rows"] if r["channel"] == "marketplace_flipkart"][0]
        self.assertEqual((flk["tcs_expected_inr"], flk["variance_inr"], flk["status"]), (Decimal("75.00"), Decimal("-5.00"), "REVIEW"))

    def test_sale_exceptions_for_tax_split_and_port_and_b2b_credit_note(self):
        self.assertIn("IGST", g.sale_exception(sale(place_of_supply="33", igst="18.00", cgst="0", sgst="0"), RULES))
        self.assertIn("CGST", g.sale_exception(sale(place_of_supply="27", cgst="9", sgst="9", igst="0"), RULES))
        self.assertIn("port", g.sale_exception(sale(channel="export", place_of_supply="96", gst_mode="WITH_IGST", igst="10",
                                                    shipping_bill_no="1", shipping_bill_date="2026-12-01", port_code="XXXX"), RULES))
        self.assertIn("B2B credit note", g.sale_exception(sale(buyer_gstin="29BBBBB1111B1Z6", is_credit_note="yes",
                                                               place_of_supply="29", igst="18", cgst="0", sgst="0"), RULES))

    def test_b2c_large_threshold_is_strict(self):
        at = sale(place_of_supply="27", igst="18", cgst="0", sgst="0", taxable_value="100", invoice_value="250000.00", channel="webshop")
        over = sale(place_of_supply="27", igst="18", cgst="0", sgst="0", taxable_value="100", invoice_value="250000.01", channel="webshop")
        out = g.build_gstr1([at, over], [], RULES)
        self.assertEqual([r["invoice_no"] for r in out["tables"]["5_b2c_large"]], ["T-1"])
        self.assertEqual(len(out["tables"]["5_b2c_large"]), 1)


class Gstr1aTests(unittest.TestCase):
    def setUp(self):
        rows = [g.normalise_sale(r) for r in g.read_csv(g.FIXTURE_DIR / f"sales_invoices_{PERIOD}.csv")]
        self.rows = rows
        self.snapshot = {"period": PERIOD, "invoices": [
            {"invoice_no": r["invoice_no"], "buyer_gstin": r["buyer_gstin"], "taxable_value": str(r["taxable"]),
             "cgst": str(r["cgst"]), "sgst": str(r["sgst"]), "igst": str(r["igst"]),
             "shipping_bill_no": r["sb_no"], "is_credit_note": "yes" if r["is_cn"] else "no"} for r in rows]}

    def test_no_snapshot_means_not_required(self):
        out = g.build_gstr1a(self.rows, None)
        self.assertFalse(out["gstr1a_required"])
        self.assertEqual(out["deltas"], [])

    def test_identical_snapshot_gives_zero_deltas(self):
        out = g.build_gstr1a(self.rows, copy.deepcopy(self.snapshot))
        self.assertFalse(out["gstr1a_required"])
        self.assertEqual(out["reason"], "zero deltas")
        self.assertEqual(out["tax_delta_inr"], {"igst": "0.00", "cgst": "0.00", "sgst": "0.00"})

    def test_post_filing_amendments_are_isolated(self):
        snap = copy.deepcopy(self.snapshot)
        inv = {i["invoice_no"]: i for i in snap["invoices"]}
        snap["invoices"] = [i for i in snap["invoices"] if i["invoice_no"] not in ("INV-WEB-0002", "CN-AMZ-0001")]
        inv["INV-B2B-002"]["buyer_gstin"] = "33OLDGSTIN0000Z0"
        inv["INV-EXP-LUT-01"]["shipping_bill_no"] = ""
        inv["INV-FLK-0001"]["taxable_value"] = "14000.00"
        inv["INV-FLK-0001"]["igst"] = "2520.00"
        snap["invoices"].append({"invoice_no": "INV-OLD-9999", "buyer_gstin": "", "taxable_value": "1000.00", "cgst": "0",
                                 "sgst": "0", "igst": "180.00", "shipping_bill_no": "", "is_credit_note": "no"})
        out = g.build_gstr1a(self.rows, snap)
        kinds = sorted((d["invoice_no"], d["delta_type"]) for d in out["deltas"])
        self.assertTrue(out["gstr1a_required"])
        self.assertIn(("INV-WEB-0002", "MISSED_INVOICE"), kinds)
        self.assertIn(("CN-AMZ-0001", "LATE_CREDIT_NOTE"), kinds)
        self.assertIn(("INV-B2B-002", "REVISED_B2B_GSTIN"), kinds)
        self.assertIn(("INV-EXP-LUT-01", "SHIPPING_BILL_UPDATE"), kinds)
        self.assertIn(("INV-FLK-0001", "VALUE_CHANGE"), kinds)
        self.assertIn(("INV-OLD-9999", "REMOVED_FROM_LEDGER"), kinds)
        self.assertTrue(all(d["action"] == "CA_REVIEW" for d in out["deltas"]))
        # IGST: CN -720, Flipkart 2700 vs filed 2520 = +180, removed INV-OLD-9999 -180  => -720
        # CGST/SGST: missed WEB-0002 +900 each
        self.assertEqual(out["tax_delta_inr"], {"igst": "-720.00", "cgst": "900.00", "sgst": "900.00"})


class ItcTests(unittest.TestCase):
    def setUp(self):
        self.purchases = []
        for r in g.read_csv(g.FIXTURE_DIR / f"purchase_invoices_{PERIOD}.csv"):
            self.purchases.append({**r, "cgst": g.num(r["cgst"]), "sgst": g.num(r["sgst"]), "igst": g.num(r["igst"]),
                                   "taxable_value": g.num(r["taxable_value"])})
        self.twob = json.loads((g.FIXTURE_DIR / f"gstr2b_{PERIOD}.json").read_text(encoding="utf-8"))
        self.boes = [{"shipment_id": "SHP-CN-0001", "boe_number": "BOE-9001", "igst_itc": Decimal("5400.00")},
                     {"shipment_id": "SHP-CN-0002", "boe_number": "PENDING_CHA_FILING", "igst_itc": Decimal("2000.00")}]
        self.out = g.build_itc_recon(self.purchases, self.twob, self.boes, RULES)
        self.by_ref = {r["reference"]: r for r in self.out["rows"]}

    def test_each_line_gets_exactly_one_category(self):
        self.assertEqual(self.by_ref["SUP-1001"]["status"], "MATCHED_ELIGIBLE")
        self.assertEqual(self.by_ref["PKG-220"]["status"], "AMOUNT_MISMATCH")
        self.assertEqual(self.by_ref["PKG-221"]["status"], "MATCHED_ELIGIBLE")  # variance exactly 1.00 is not over tolerance
        self.assertEqual(self.by_ref["CHA-77"]["status"], "MISSING_IN_2B")
        self.assertEqual(self.by_ref["CAR-9"]["status"], "INELIGIBLE_17_5")
        self.assertEqual(self.by_ref["BOE-9001"]["status"], "MATCHED_ELIGIBLE")
        self.assertEqual(self.by_ref["PENDING_CHA_FILING"]["status"], "MISSING_IN_2B")
        self.assertEqual(len(self.out["rows"]), 7)

    def test_variance_is_recorded_and_eligible_comes_from_2b(self):
        self.assertEqual(self.by_ref["PKG-220"]["variance_inr"], Decimal("10.00"))
        self.assertEqual(self.by_ref["PKG-221"]["eligible_igst"], Decimal("1001.00"))

    def test_eligible_held_and_blocked_totals(self):
        self.assertEqual(self.out["eligible_itc_inr"]["igst"], Decimal("8201.00"))  # 1800 + 1001 + 5400
        self.assertEqual(self.out["eligible_itc_inr"]["cgst"], Decimal("0.00"))
        self.assertEqual(self.out["blocked_17_5_inr"], Decimal("144000.00"))
        self.assertEqual(self.out["held_tax_inr"], Decimal("3440.00"))  # 900 mismatch + 540 CHA + 2000 BoE pending

    def test_boe_mismatch_over_tolerance_is_flagged(self):
        boes = [{"shipment_id": "X", "boe_number": "BOE-9001", "igst_itc": Decimal("5410.00")}]
        out = g.build_itc_recon([], self.twob, boes, RULES)
        self.assertEqual(out["rows"][0]["status"], "AMOUNT_MISMATCH")
        self.assertEqual(out["eligible_itc_inr"]["igst"], Decimal("0.00"))


class Gstr3bTests(unittest.TestCase):
    def test_settle_same_head_then_cross_head(self):
        s = g.settle({"igst": Decimal("100"), "cgst": Decimal("0"), "sgst": Decimal("0")},
                     {"igst": Decimal("0"), "cgst": Decimal("60"), "sgst": Decimal("0")})
        self.assertEqual(s["remaining_liability"]["igst"], Decimal("40"))  # CGST credit may pay IGST
        s2 = g.settle({"igst": Decimal("0"), "cgst": Decimal("50"), "sgst": Decimal("0")},
                      {"igst": Decimal("80"), "cgst": Decimal("0"), "sgst": Decimal("0")})
        self.assertEqual(s2["remaining_liability"]["cgst"], Decimal("0"))  # IGST credit may pay CGST
        self.assertEqual(s2["remaining_itc"]["igst"], Decimal("30"))

    def test_sgst_credit_cannot_pay_cgst(self):
        s = g.settle({"igst": Decimal("0"), "cgst": Decimal("50"), "sgst": Decimal("0")},
                     {"igst": Decimal("0"), "cgst": Decimal("0"), "sgst": Decimal("80")})
        self.assertEqual(s["remaining_liability"]["cgst"], Decimal("50"))

    def test_full_fixture_payable_matches_hand_calculation(self):
        with tempfile.TemporaryDirectory() as t:
            res = g.run_period(PERIOD, input_dir=g.FIXTURE_DIR, import_dir=g.FIXTURE_DIR, snapshot_dir=Path(t) / "none",
                               output_dir=Path(t) / "packet", rules=RULES)
        b = res["gstr3b"]["table_6_1"]
        self.assertEqual(str(b["per_head"]["IGST"]["liability"]), "78342.71")
        self.assertEqual(str(b["per_head"]["IGST"]["itc_used"]), "8201.00")
        self.assertEqual(str(b["per_head"]["IGST"]["cash_ledger_used"]), "355.00")  # TCS claimed under IGST head
        self.assertEqual(str(b["per_head"]["IGST"]["payable_cash"]), "69786.71")
        self.assertEqual(str(b["per_head"]["CGST"]["payable_cash"]), "4500.00")
        self.assertEqual(str(b["total_pmt06_payable_inr"]), "78786.71")
        self.assertTrue(any("differs" in n or "TCS" in n for n in res["gstr3b"]["notes"]))


class D9AndPathTests(unittest.TestCase):
    def test_rules_refuse_ca_verified_true(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "rules.json"
            p.write_text(json.dumps({**RULES, "ca_verified": True}), encoding="utf-8")
            with self.assertRaises(g.GstError):
                g.load_rules(p)

    def test_writer_refuses_any_ca_verified_true(self):
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaises(g.GstError):
                g.write_json(Path(t) / "x.json", {"ca_verified": True})

    def test_packet_outputs_are_all_pending_and_unsigned(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t) / "packet"
            g.run_period(PERIOD, input_dir=g.FIXTURE_DIR, import_dir=g.FIXTURE_DIR, snapshot_dir=Path(t) / "none",
                         output_dir=out, rules=RULES)
            for name in ("gstr1_summary_202612.json", "gstr1a_amendments_202612.json", "gstr3b_draft_202612.json",
                         "packet_manifest.json"):
                doc = json.loads((out / name).read_text(encoding="utf-8"))
                self.assertIs(doc["ca_verified"], False, name)
                self.assertEqual(doc["status"], "PENDING_CA_REVIEW", name)
                self.assertEqual(doc["warning"], g.CA_WARNING, name)
            md = (out / "gstr3b_draft_202612.md").read_text(encoding="utf-8")
            self.assertIn("DRAFT FOR CA VERIFICATION ONLY (D9)", md)
            self.assertTrue((out / "gstr2b_itc_recon_202612.csv").exists())

    def test_period_must_be_yyyy_mm(self):
        for bad in ("2026-13", "2026/12", "26-12", ""):
            with self.assertRaises(g.GstError):
                g.validate_period(bad)
        self.assertEqual(g.validate_period("2026-12"), "2026-12")

    def test_live_is_refused_with_exit_3_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as t:
            code = g.run(["--period", PERIOD, "--live", "--output-dir", str(Path(t) / "packet")])
            self.assertEqual(code, g.EXIT_REFUSED)
            self.assertFalse((Path(t) / "packet").exists())

    def test_paths_are_repo_relative(self):
        self.assertEqual(g.REPO_ROOT, Path(__file__).resolve().parents[2])
        self.assertTrue(g.FIXTURE_DIR.is_relative_to(g.REPO_ROOT))
        self.assertTrue(g.RULES_PATH.is_relative_to(g.REPO_ROOT))


if __name__ == "__main__":
    unittest.main()
