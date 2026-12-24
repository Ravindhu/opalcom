"""GST filing packet: GSTR-1 tables and TCS, GSTR-1A deltas, GSTR-2B + BoE ITC matching, GSTR-3B payable, D9 enforcement."""
import copy
import csv
import itertools
import json
import shutil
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
        stmt = [{"supplier_gstin": "33AAAAA0000A1Z5", "channel": "marketplace_flipkart",
                 "igst_tcs_inr": "70.00", "cgst_tcs_inr": "0", "sgst_tcs_inr": "0"}]
        tcs = g.build_tcs(self.valid, stmt, RULES)
        flk = [r for r in tcs["rows"] if r["channel"] == "marketplace_flipkart"][0]
        self.assertEqual((flk["expected_igst_inr"], flk["variance_igst_inr"], flk["status"]), (Decimal("75.00"), Decimal("-5.00"), "REVIEW"))
        self.assertFalse(flk["credit_accepted"])

    def test_sale_exceptions_for_tax_split_and_port(self):
        self.assertIn("IGST", g.sale_exception(sale(place_of_supply="33", igst="18.00", cgst="0", sgst="0"), RULES))
        self.assertIn("CGST", g.sale_exception(sale(place_of_supply="27", cgst="9", sgst="9", igst="0"), RULES))
        self.assertIn("port", g.sale_exception(sale(channel="export", place_of_supply="96", gst_mode="WITH_IGST", igst="10",
                                                    shipping_bill_no="1", shipping_bill_date="2026-12-01", port_code="XXXX"), RULES))
        self.assertIsNone(g.sale_exception(sale(buyer_gstin="29BBBBB1111B1Z6", is_credit_note="yes",
                                                place_of_supply="29", igst="18", cgst="0", sgst="0"), RULES))  # routes to 9B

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
        self.assertEqual(s2["remaining_credit"]["igst"], Decimal("30"))

    def test_sgst_credit_cannot_pay_cgst(self):
        s = g.settle({"igst": Decimal("0"), "cgst": Decimal("50"), "sgst": Decimal("0")},
                     {"igst": Decimal("0"), "cgst": Decimal("0"), "sgst": Decimal("80")})
        self.assertEqual(s["remaining_liability"]["cgst"], Decimal("50"))

    def test_full_fixture_payable_matches_hand_calculation(self):
        with tempfile.TemporaryDirectory() as t:
            res = g.run_period(PERIOD, input_dir=g.FIXTURE_DIR, import_dir=g.FIXTURE_DIR, snapshot_dir=Path(t) / "none",
                               output_dir=Path(t) / "packet", rules=RULES)
        b = res["gstr3b"]["table_6_1"]
        self.assertEqual(str(b["per_head"]["IGST"]["liability"]), "90942.71")  # 78342.71 sales + 12600.00 RCM
        self.assertEqual(str(b["per_head"]["IGST"]["itc_used"]), "17201.00")  # 8201.00 2B + 9000.00 RCM (ADS-0042)
        self.assertEqual(str(b["per_head"]["IGST"]["cash_ledger_used"]), "255.00")  # TCS IGST credits from the statement
        self.assertEqual(str(b["per_head"]["IGST"]["payable_cash"]), "73486.71")
        self.assertEqual(str(b["per_head"]["CGST"]["cash_ledger_used"]), "50.00")   # TCS CGST credit from the statement
        self.assertEqual(str(b["per_head"]["CGST"]["payable_cash"]), "4450.00")
        self.assertEqual(str(b["per_head"]["SGST"]["cash_ledger_used"]), "50.00")
        self.assertEqual(str(b["per_head"]["SGST"]["payable_cash"]), "4450.00")
        self.assertEqual(str(b["total_pmt06_payable_inr"]), "82386.71")  # 78786.71 + 3600.00 blocked RCM (FSI-1001)
        self.assertFalse(any("held for review" in n for n in res["gstr3b"]["notes"]))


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


def _zero_itc() -> dict:
    z = {h: Decimal("0") for h in ("igst", "cgst", "sgst")}
    return {"eligible_itc_inr": z, "blocked_17_5_inr": Decimal("0"), "held_tax_inr": Decimal("0")}


def _fixture_run() -> dict:
    with tempfile.TemporaryDirectory() as t:
        return g.run_period(PERIOD, input_dir=g.FIXTURE_DIR, import_dir=g.FIXTURE_DIR, snapshot_dir=Path(t) / "none",
                            output_dir=Path(t) / "packet", rules=RULES)


ZERO3 = {"igst": "0.00", "cgst": "0.00", "sgst": "0.00"}


class OffsetOrderTests(unittest.TestCase):
    def _liab(self, **kw):
        return {h: Decimal(str(kw.get(h, "0"))) for h in ("igst", "cgst", "sgst")}

    def test_igst_credit_exhausts_igst_liability_first(self):
        s = g.settle(self._liab(igst="100"), {"igst": Decimal("60"), "cgst": Decimal("50"), "sgst": Decimal("0")})
        self.assertEqual(s["trail"][0], {"liability": "igst", "credit": "igst", "amount": "60.00"})
        self.assertEqual(s["trail"][1], {"liability": "igst", "credit": "cgst", "amount": "40.00"})
        self.assertEqual(s["remaining_liability"]["igst"], Decimal("0"))
        self.assertEqual(s["remaining_credit"]["cgst"], Decimal("10"))

    def test_igst_credit_used_on_cgst_before_cgst_credit(self):
        s = g.settle(self._liab(cgst="50"), {"igst": Decimal("30"), "cgst": Decimal("40"), "sgst": Decimal("0")})
        self.assertEqual(s["trail"][0]["credit"], "igst")
        self.assertEqual(s["remaining_liability"]["cgst"], Decimal("0"))
        self.assertEqual(s["remaining_credit"]["igst"], Decimal("0"))
        self.assertEqual(s["remaining_credit"]["cgst"], Decimal("20"))

    def test_igst_credit_on_cgst_liability_leaves_cgst_credit_for_later(self):
        s = g.settle(self._liab(cgst="50"), {"igst": Decimal("100"), "cgst": Decimal("20"), "sgst": Decimal("0")})
        # IGST credit is applied to CGST liability before the CGST credit (Rule 88A order)
        self.assertEqual(s["trail"][0], {"liability": "cgst", "credit": "igst", "amount": "50.00"})
        self.assertEqual(s["remaining_liability"]["cgst"], Decimal("0"))
        self.assertEqual(s["remaining_credit"]["igst"], Decimal("50"))
        self.assertEqual(s["remaining_credit"]["cgst"], Decimal("20"))

    def test_sgst_credit_on_sgst_liability_with_igst_fallback(self):
        s = g.settle(self._liab(sgst="50"), {"igst": Decimal("0"), "cgst": Decimal("0"), "sgst": Decimal("20")})
        self.assertEqual(s["remaining_liability"]["sgst"], Decimal("30"))
        self.assertEqual(s["remaining_credit"]["sgst"], Decimal("0"))

    def test_igst_fallback_pays_sgst_when_no_igst_liability(self):
        s = g.settle(self._liab(sgst="50"), {"igst": Decimal("100"), "cgst": Decimal("0"), "sgst": Decimal("0")})
        self.assertEqual(s["remaining_liability"]["sgst"], Decimal("0"))
        self.assertEqual(s["remaining_credit"]["igst"], Decimal("50"))

    def test_igst_credit_remaining_is_zero_while_cgst_or_sgst_liability_remains(self):
        s = g.settle(self._liab(cgst="500"), {"igst": Decimal("100"), "cgst": Decimal("0"), "sgst": Decimal("0")})
        self.assertEqual(s["remaining_liability"]["cgst"], Decimal("400"))
        self.assertEqual(s["remaining_credit"]["igst"], Decimal("0"))

    def test_cgst_credit_never_pays_sgst_liability(self):
        s = g.settle(self._liab(sgst="50"), {"igst": Decimal("0"), "cgst": Decimal("80"), "sgst": Decimal("0")})
        self.assertEqual(s["remaining_liability"]["sgst"], Decimal("50"))
        self.assertEqual(s["remaining_credit"]["cgst"], Decimal("80"))

    def test_sgst_credit_never_pays_cgst_liability(self):
        s = g.settle(self._liab(cgst="50"), {"igst": Decimal("0"), "cgst": Decimal("0"), "sgst": Decimal("80")})
        self.assertEqual(s["remaining_liability"]["cgst"], Decimal("50"))
        self.assertEqual(s["remaining_credit"]["sgst"], Decimal("80"))

    def test_no_trail_ever_pairs_cgst_and_sgst(self):
        values = ("0", "10", "50")
        for combo in itertools.product(values, repeat=6):
            liab = self._liab(igst=combo[0], cgst=combo[1], sgst=combo[2])
            cred = {"igst": Decimal(combo[3]), "cgst": Decimal(combo[4]), "sgst": Decimal(combo[5])}
            s = g.settle(liab, cred)
            for step in s["trail"]:
                self.assertFalse({step["liability"], step["credit"]} == {"cgst", "sgst"}, step)
                self.assertGreater(Decimal(step["amount"]), 0)


class TcsHeadTests(unittest.TestCase):
    def test_igst_only_flipkart_credits_igst_head(self):
        valid = [sale(channel="marketplace_flipkart", invoice_no="F-1", place_of_supply="29", taxable_value="15000.00",
                      igst="2700.00", cgst="0", sgst="0", invoice_value="17700.00")]
        stmt = [{"supplier_gstin": "33AAAAA0000A1Z5", "channel": "marketplace_flipkart",
                 "igst_tcs_inr": "75.00", "cgst_tcs_inr": "0", "sgst_tcs_inr": "0"}]
        tcs = g.build_tcs(valid, stmt, RULES)
        self.assertEqual(tcs["accepted_credits_by_head"], {"igst": Decimal("75.00"), "cgst": Decimal("0.00"), "sgst": Decimal("0.00")})

    def test_intrastate_tcs_splits_into_cgst_and_sgst_with_rounding(self):
        valid = [sale(channel="marketplace_amazon", invoice_no="A-1", place_of_supply="33", taxable_value="1001.00",
                      igst="0", cgst="90.09", sgst="90.09", invoice_value="1182.18")]
        stmt = [{"supplier_gstin": "33AAAAA0000A1Z5", "channel": "marketplace_amazon",
                 "igst_tcs_inr": "0", "cgst_tcs_inr": "2.51", "sgst_tcs_inr": "2.50"}]
        tcs = g.build_tcs(valid, stmt, RULES)
        row = tcs["rows"][0]
        self.assertEqual((row["expected_cgst_inr"], row["expected_sgst_inr"]), (Decimal("2.51"), Decimal("2.50")))
        self.assertEqual(row["status"], "OK")
        self.assertEqual(tcs["accepted_credits_by_head"]["cgst"], Decimal("2.51"))
        self.assertEqual(tcs["accepted_credits_by_head"]["sgst"], Decimal("2.50"))
        self.assertEqual(tcs["accepted_credits_by_head"]["igst"], Decimal("0.00"))

    def test_fixture_mixed_credits_accepted_by_head_total_355(self):
        rows = [g.normalise_sale(r) for r in g.read_csv(g.FIXTURE_DIR / f"sales_invoices_{PERIOD}.csv")]
        valid, _ = g.split_sales(rows, RULES)
        stmt = g.read_csv(g.FIXTURE_DIR / f"tcs_statement_{PERIOD}.csv")
        tcs = g.build_tcs(valid, stmt, RULES)
        acc = tcs["accepted_credits_by_head"]
        self.assertEqual((acc["igst"], acc["cgst"], acc["sgst"]), (Decimal("255.00"), Decimal("50.00"), Decimal("50.00")))
        self.assertEqual(sum(acc.values()), Decimal("355.00"))

    def test_review_row_is_not_credited_to_any_head(self):
        valid = [sale(channel="marketplace_flipkart", invoice_no="F-2", place_of_supply="29", taxable_value="15000.00",
                      igst="2700.00", cgst="0", sgst="0", invoice_value="17700.00")]
        stmt = [{"supplier_gstin": "33AAAAA0000A1Z5", "channel": "marketplace_flipkart",
                 "igst_tcs_inr": "70.00", "cgst_tcs_inr": "0", "sgst_tcs_inr": "0"}]
        tcs = g.build_tcs(valid, stmt, RULES)
        self.assertEqual(tcs["rows"][0]["status"], "REVIEW")
        self.assertEqual(tcs["accepted_credits_by_head"]["igst"], Decimal("0.00"))


class ExportPlacementTests(unittest.TestCase):
    def _export(self, mode, igst, invoice_no):
        return sale(channel="export", invoice_no=invoice_no, place_of_supply="99", gst_mode=mode, taxable_value="10000.00",
                    cgst="0", sgst="0", igst=igst, invoice_value="11800.00" if igst != "0" else "10000.00",
                    shipping_bill_no="SB-" + invoice_no, shipping_bill_date="2026-12-02", port_code="INMAA1")

    def test_wpay_and_wopay_aliases_normalise(self):
        self.assertEqual(sale(gst_mode="wpay")["gst_mode"], "WITH_IGST")
        self.assertEqual(sale(gst_mode="WOPAY")["gst_mode"], "LUT_ZERO_RATED")
        self.assertEqual(sale(gst_mode="LUT_ZERO_RATED")["gst_mode"], "LUT_ZERO_RATED")

    def test_wpay_and_wopay_both_route_to_table_6a(self):
        valid = [self._export("WPAY", "1800.00", "E-W1"), self._export("WOPAY", "0", "E-L1")]
        for r in valid:
            self.assertIsNone(g.sale_exception(r, RULES))
        g1 = g.build_gstr1(valid, [], RULES)
        self.assertEqual({r["invoice_no"] for r in g1["tables"]["6a_exports"]}, {"E-W1", "E-L1"})
        self.assertEqual(g1["totals"]["table6a_exports"]["taxable"], Decimal("20000.00"))

    def test_wpay_without_igst_is_an_exception(self):
        self.assertEqual(g.sale_exception(self._export("WPAY", "0", "E-X1"), RULES), "WPAY export carries no IGST")

    def test_wopay_with_igst_is_an_exception(self):
        self.assertEqual(g.sale_exception(self._export("WOPAY", "1800.00", "E-X2"), RULES),
                         "WOPAY (LUT zero-rated) export carries IGST")

    def test_fixture_run_splits_export_tax_into_3_1_b_and_matches_totals(self):
        t31 = _fixture_run()["gstr3b"]["table_3_1"]
        self.assertEqual(t31["b_zero_rated_exports_taxable"], Decimal("455360.00"))
        self.assertEqual(t31["b_tax"]["igst"], Decimal("14400.00"))
        self.assertEqual(t31["a_domestic_outward_taxable"], Decimal("405237.29"))
        self.assertEqual(t31["a_tax"]["igst"], Decimal("63942.71"))
        self.assertEqual(t31["a_tax"]["igst"] + t31["b_tax"]["igst"], Decimal("78342.71"))


class Table9BTests(unittest.TestCase):
    def test_b2b_credit_note_routes_to_9b_not_exception(self):
        cn = sale(invoice_no="CN-B2B", buyer_gstin="29BBBBB1111B1Z6", is_credit_note="yes", original_invoice_no="B-1",
                  place_of_supply="29", taxable_value="-1000.00", igst="-180.00", cgst="0", sgst="0", invoice_value="-1180.00")
        self.assertIsNone(g.sale_exception(cn, RULES))
        g1 = g.build_gstr1([cn], [], RULES)
        notes = g1["tables"]["9b_credit_debit_notes"]
        self.assertEqual([(n["scope"], n["note_type"]) for n in notes], [("b2b", "credit")])
        self.assertEqual(g1["totals"]["table9b_domestic"]["taxable"], Decimal("-1000.00"))

    def test_b2b_debit_note_is_recorded_as_debit(self):
        dn = sale(invoice_no="DN-B2B", buyer_gstin="29BBBBB1111B1Z6", note_type="debit", place_of_supply="29",
                  taxable_value="500.00", igst="90.00", cgst="0", sgst="0", invoice_value="590.00")
        self.assertEqual(dn["note"], "debit")
        g1 = g.build_gstr1([dn], [], RULES)
        self.assertEqual(g1["tables"]["9b_credit_debit_notes"][0]["note_type"], "debit")
        self.assertEqual(g1["tables"]["9b_credit_debit_notes"][0]["scope"], "b2b")

    def test_export_credit_note_routes_to_9b_export_scope(self):
        cn = sale(channel="export", invoice_no="CN-EXP", is_credit_note="yes", original_invoice_no="EXP-1",
                  gst_mode="WPAY", place_of_supply="99", taxable_value="-2000.00", igst="-360.00", cgst="0", sgst="0",
                  invoice_value="-2360.00")
        self.assertIsNone(g.sale_exception(cn, RULES))
        g1 = g.build_gstr1([cn], [], RULES)
        self.assertEqual(g1["tables"]["9b_credit_debit_notes"][0]["scope"], "export")
        self.assertEqual(g1["totals"]["table9b_export"]["igst"], Decimal("-360.00"))
        self.assertEqual(g1["totals"]["table9b_domestic"]["igst"], Decimal("0"))

    def test_b2cl_credit_note_routes_to_9b_b2cl_scope(self):
        orig = sale(invoice_no="B2CL-1", place_of_supply="29", taxable_value="250000.00", igst="45000.00", cgst="0", sgst="0",
                    invoice_value="300000.00")
        cn = sale(invoice_no="CN-B2CL", is_credit_note="yes", original_invoice_no="B2CL-1", place_of_supply="29",
                  taxable_value="-10000.00", igst="-1800.00", cgst="0", sgst="0", invoice_value="-11800.00")
        g1 = g.build_gstr1([orig, cn], [], RULES)
        notes = g1["tables"]["9b_credit_debit_notes"]
        self.assertEqual([(n["invoice_no"], n["scope"]) for n in notes], [("CN-B2CL", "b2cl")])
        self.assertEqual([r["invoice_no"] for r in g1["tables"]["5_b2c_large"]], ["B2CL-1"])

    def test_b2cs_credit_note_is_netted_in_table_7_not_9b(self):
        orig = sale(invoice_no="B2CS-1", place_of_supply="27", taxable_value="4000.00", igst="720.00", cgst="0", sgst="0",
                    invoice_value="4720.00")
        cn = sale(invoice_no="CN-B2CS", is_credit_note="yes", original_invoice_no="B2CS-1", place_of_supply="27",
                  taxable_value="-600.00", igst="-108.00", cgst="0", sgst="0", invoice_value="-708.00")
        g1 = g.build_gstr1([orig, cn], [], RULES)
        self.assertEqual(g1["tables"]["9b_credit_debit_notes"], [])
        row = g1["tables"]["7_b2c_small"][0]
        self.assertEqual((row["place_of_supply"], row["taxable"], row["igst"]), ("27", Decimal("3400.00"), Decimal("612.00")))
        self.assertEqual((row["invoice_count"], row["credit_note_count"]), (1, 1))

    def test_b2c_note_with_unknown_original_is_excluded_for_ca(self):
        cn = sale(invoice_no="CN-ORPHAN", is_credit_note="yes", original_invoice_no="NOPE", place_of_supply="27",
                  taxable_value="-600.00", igst="-108.00", cgst="0", sgst="0", invoice_value="-708.00")
        exc = []
        g1 = g.build_gstr1([cn], exc, RULES)
        self.assertEqual(g1["tables"]["9b_credit_debit_notes"], [])
        self.assertTrue(any("CA to route" in e["reason"] for e in g1["exceptions_excluded"]))

    def test_9b_domestic_credit_reduces_table_3_1a_taxable_and_tax(self):
        cn = sale(invoice_no="CN-B2B", buyer_gstin="29BBBBB1111B1Z6", is_credit_note="yes", original_invoice_no="B-1",
                  place_of_supply="29", taxable_value="-1000.00", igst="-180.00", cgst="0", sgst="0", invoice_value="-1180.00")
        g1 = g.build_gstr1([cn], [], RULES)
        deltas = {"tax_delta_inr": dict(ZERO3), "tax_delta_by_scope": {"domestic": dict(ZERO3), "export": dict(ZERO3)}}
        tcs = {"rows": [], "accepted_credits_by_head": {h: Decimal("0") for h in ("igst", "cgst", "sgst")}}
        b = g.build_gstr3b(g1, deltas, _zero_itc(), {}, tcs)
        self.assertEqual(b["table_3_1"]["a_domestic_outward_taxable"], Decimal("-1000.00"))
        self.assertEqual(b["table_3_1"]["a_tax"]["igst"], Decimal("-180.00"))


class Gstr1aScopeTests(unittest.TestCase):
    def _rows_and_snapshot(self):
        rows = [g.normalise_sale(r) for r in g.read_csv(g.FIXTURE_DIR / f"sales_invoices_{PERIOD}.csv")]
        entries = [dict(g._invoice_view(r), invoice_no=r["invoice_no"], channel=r["channel"]) for r in rows]
        return rows, entries

    def test_export_change_is_scoped_to_export(self):
        rows, entries = self._rows_and_snapshot()
        cur = next(r for r in rows if r["invoice_no"] == "INV-EXP-IGST-01")
        next(e for e in entries if e["invoice_no"] == "INV-EXP-IGST-01")["igst"] = str(cur["igst"] - Decimal("800"))
        d = g.build_gstr1a(rows, {"invoices": entries})
        self.assertEqual(d["tax_delta_by_scope"]["export"]["igst"], "800.00")
        self.assertEqual(d["tax_delta_by_scope"]["domestic"]["igst"], "0.00")
        self.assertEqual(d["deltas"][0]["scope"], "export")

    def test_domestic_change_is_scoped_to_domestic(self):
        rows, entries = self._rows_and_snapshot()
        cur = next(r for r in rows if r["invoice_no"] == "INV-B2B-001")
        next(e for e in entries if e["invoice_no"] == "INV-B2B-001")["cgst"] = str(cur["cgst"] - Decimal("50"))
        d = g.build_gstr1a(rows, {"invoices": entries})
        self.assertEqual(d["tax_delta_by_scope"]["domestic"]["cgst"], "50.00")
        self.assertEqual(d["tax_delta_by_scope"]["export"]["cgst"], "0.00")
        self.assertTrue(all(x["scope"] == "domestic" for x in d["deltas"]))


class ForeignRcmTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = g.read_csv(g.FIXTURE_DIR / f"foreign_services_{PERIOD}.csv")
        cls.rcm = g.build_rcm(cls.rows, RULES)
        cls.by_inv = {r["invoice_no"]: r for r in cls.rcm["rows"]}

    def test_rcm_is_computed_on_base_inr_excluding_forex_markup(self):
        self.assertEqual(self.by_inv["FSI-1001"]["base_inr"], Decimal("20000.00"))
        self.assertEqual(self.by_inv["FSI-1001"]["rcm_igst_inr"], Decimal("3600.00"))  # 300.00 markup not taxed
        self.assertEqual(self.by_inv["ADS-0042"]["rcm_igst_inr"], Decimal("9000.00"))  # 750.00 markup not taxed
        self.assertEqual(self.by_inv["ADS-0042"]["forex_markup_excluded_inr"], Decimal("750.00"))

    def test_pre_registration_invoice_is_blocked_but_liability_stays(self):
        fsi = self.by_inv["FSI-1001"]  # dated 5 Dec, registration 7 Dec
        self.assertEqual(fsi["status"], "BLOCKED_PRE_REGISTRATION")
        self.assertEqual((fsi["eligible_igst_inr"], fsi["blocked_igst_inr"]), (Decimal("0"), Decimal("3600.00")))
        self.assertEqual(self.rcm["blocked_igst"], Decimal("3600.00"))

    def test_eligible_rcm_gives_liability_and_itc(self):
        ads = self.by_inv["ADS-0042"]
        self.assertEqual((ads["status"], ads["eligible_igst_inr"]), ("ELIGIBLE", Decimal("9000.00")))
        self.assertEqual(self.rcm["liability_igst"], Decimal("12600.00"))
        self.assertEqual(self.rcm["itc_igst"], Decimal("9000.00"))

    def test_registration_date_itself_is_eligible(self):
        rules = {**RULES, "gst_registration_date": "2026-12-05"}
        row = g.build_rcm([r for r in self.rows if r["invoice_no"] == "FSI-1001"], rules)["rows"][0]
        self.assertEqual(row["status"], "ELIGIBLE")  # strictly before registration is blocked

    def test_non_import_rows_are_excluded_not_taxed(self):
        local = [{**self.rows[0], "invoice_no": "LOC-1", "type": "local"}]
        res = g.build_rcm(local, RULES)
        self.assertEqual(res["rows"], [])
        self.assertEqual(res["liability_igst"], Decimal("0"))
        self.assertIn("not import", res["excluded"][0]["reason"])

    def test_without_foreign_file_payable_is_the_pre_rcm_figure(self):
        with tempfile.TemporaryDirectory() as t:
            src = Path(t) / "in"
            shutil.copytree(g.FIXTURE_DIR, src)
            (src / f"foreign_services_{PERIOD}.csv").unlink()
            res = g.run_period(PERIOD, input_dir=src, import_dir=src, snapshot_dir=Path(t) / "none",
                               output_dir=Path(t) / "packet", rules=RULES)
        self.assertEqual(res["gstr3b"]["table_6_1"]["total_pmt06_payable_inr"], Decimal("78786.71"))
        self.assertEqual(res["gstr3b"]["table_3_1"]["d_reverse_charge_igst"], Decimal("0.00"))

    def test_fixture_run_routes_rcm_to_3_1_d_and_4a2(self):
        b = _fixture_run()["gstr3b"]
        self.assertEqual(b["table_3_1"]["d_reverse_charge_igst"], Decimal("12600.00"))
        self.assertEqual(b["table_4"]["a2_import_of_services_igst"], Decimal("9000.00"))
        self.assertEqual(b["table_4"]["blocked_pre_registration_igst"], Decimal("3600.00"))
        self.assertEqual(b["table_6_1"]["per_head"]["IGST"]["liability"], Decimal("90942.71"))


class FilingFiguresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / "packet"
        cls.res = g.run_period(PERIOD, input_dir=g.FIXTURE_DIR, import_dir=g.FIXTURE_DIR,
                               snapshot_dir=Path(cls.tmp.name) / "none", output_dir=cls.out, rules=RULES)
        cls.text = (cls.out / "filing-figures.md").read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_written_with_draft_pending_header_first(self):
        self.assertEqual(self.text.splitlines()[0], "# DRAFT — PENDING CA REVIEW")
        self.assertIn("**ca_verified:** `false`", self.text)
        self.assertIn(g.CA_WARNING, self.text)

    def test_never_claims_ca_verified_true(self):
        self.assertNotIn("ca_verified:** `true`", self.text)
        self.assertNotIn('"ca_verified": true', self.text.lower())

    def test_payable_and_rcm_figures_match_the_json(self):
        pmt = self.res["gstr3b"]["table_6_1"]["total_pmt06_payable_inr"]
        self.assertIn(f"Net cash payable (PMT-06, INR): {pmt}", self.text)
        self.assertEqual(str(pmt), "82386.71")
        self.assertIn("(d) reverse charge IGST 12600.00", self.text)
        self.assertIn("blocked (pre-registration) 3600.00", self.text)

    def test_export_table_row_matches_the_json(self):
        t6a = self.res["gstr1"]["totals"]["table6a_exports"]
        self.assertIn(f"| 6A exports | {t6a['taxable']} | {t6a['igst']} |", self.text)

    def test_listed_in_manifest_and_contains_no_real_identifier_patterns(self):
        manifest = json.loads((self.out / "packet_manifest.json").read_text(encoding="utf-8"))
        self.assertIn("filing-figures.md", manifest["files"])
        self.assertNotRegex(self.text, r"\d{2}[A-Z]{5}\d{4}[A-Z]\dZ[A-Z0-9]")


if __name__ == "__main__":
    unittest.main()

