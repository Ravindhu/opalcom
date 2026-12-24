"""GSTR-2B official-layout adapter, registration-date source, and ERPNext / India Compliance adapter (dry-run)."""
import contextlib
import copy
import io
import json
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import erp_gst_adapter as erp  # noqa: E402
import gst_filing_prep as g  # noqa: E402
import parse_gstr2b as p2b  # noqa: E402

RULES = g.load_rules()
PERIOD = "2026-12"
OFFICIAL = g.FIXTURE_DIR / "gstr2b_official_2026-12.json"


def _official():
    return json.loads(OFFICIAL.read_text(encoding="utf-8"))


def _books(**kw):
    base = {"invoice_no": "X", "invoice_date": "2026-12-01", "supplier_gstin": "29FFFFF0000F1Z9", "category": "packaging",
            "taxable_value": Decimal("0"), "cgst": Decimal("0"), "sgst": Decimal("0"), "igst": Decimal("0")}
    base.update(kw)
    return base


def _to_num(rows):
    return [{**r, **{k: g.num(r[k]) for k in ("cgst", "sgst", "igst")}} for r in rows]


class GstR2bOfficialParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parsed = p2b.parse_official(_official())

    def test_b2b_invoices_are_summed_over_items(self):
        sup = {r["inum"]: r for r in self.parsed["b2b"]}
        self.assertEqual(sup["SUP-1001"]["igst"], "1800.00")
        self.assertEqual((sup["PKG-220"]["cgst"], sup["PKG-220"]["sgst"]), ("450.00", "440.00"))
        self.assertEqual(sup["PKG-220"]["taxable"], "5000.00")

    def test_credit_note_is_negative_and_debit_note_is_positive(self):
        sup = {r["inum"]: r for r in self.parsed["b2b"]}
        self.assertEqual(sup["CN-CHA-9"]["igst"], "-180.00")
        self.assertEqual(sup["CN-CHA-9"]["section"], "cdnr")
        self.assertEqual(sup["DN-SUP-7"]["igst"], "90.00")

    def test_negative_zero_is_normalised(self):
        self.assertEqual(sup_of(self.parsed, "CN-CHA-9")["cgst"], "0.00")

    def test_bill_of_entry_imports_and_impgsez_are_parsed(self):
        boes = {r["boe_no"]: r for r in self.parsed["imports"]}
        self.assertEqual(boes["BOE-9001"]["igst"], "5400.00")
        self.assertEqual(boes["BOE-9001"]["section"], "impg")
        self.assertEqual(boes["BOE-9100"]["section"], "impgsez")

    def test_amended_bill_of_entry_is_skipped_not_matched(self):
        self.assertEqual(len([b for b in self.parsed["imports"] if b["boe_no"] == "BOE-9001"]), 1)
        self.assertEqual(self.parsed["skipped"][0]["boe_no"], "BOE-9001")
        self.assertIn("amended", self.parsed["skipped"][0]["reason"])

    def test_unknown_note_type_is_refused(self):
        doc = _official()
        doc["data"]["docdata"]["cdnr"][0]["nt"][0]["ntty"] = "X"
        with self.assertRaises(p2b.Gstr2bError):
            p2b.parse_official(doc)

    def test_missing_docdata_is_refused(self):
        with self.assertRaises(p2b.Gstr2bError):
            p2b.parse_official({"gstin": "33AAAAA0000A1Z5"})

    def test_non_numeric_amount_is_refused(self):
        doc = _official()
        doc["data"]["docdata"]["impg"][0]["iamt"] = "abc"
        with self.assertRaises(p2b.Gstr2bError):
            p2b.parse_official(doc)

    def test_books_credit_note_nets_against_2b_credit_note(self):
        books = [_books(invoice_no="CN-CHA-9", supplier_gstin="33IIIII0000I1Z3", category="courier_cha",
                        igst=Decimal("-180.00"))]
        res = g.build_itc_recon(books, self.parsed, [], RULES)
        row = res["rows"][0]
        self.assertEqual(row["status"], "MATCHED_ELIGIBLE")
        self.assertEqual(row["eligible_igst"], Decimal("-180.00"))
        self.assertEqual(row["recon_class"], "matched")

    def test_recon_classes_cover_all_four_outcomes(self):
        books = [
            _books(invoice_no="SUP-1001", igst=Decimal("1800.00")),
            _books(invoice_no="PKG-220", supplier_gstin="27GGGGG0000G1Z1", cgst=Decimal("450.00"), sgst=Decimal("450.00")),
            _books(invoice_no="NOT-IN-2B", supplier_gstin="27HHHHH0000H1Z2", igst=Decimal("100.00")),
            _books(invoice_no="CAR-9", supplier_gstin="33JJJJJ0000J1Z4", category="motor_vehicle", igst=Decimal("500.00")),
        ]
        res = g.build_itc_recon(books, self.parsed, [], RULES)
        classes = {r["reference"]: r["recon_class"] for r in res["rows"]}
        self.assertEqual(classes, {"SUP-1001": "matched", "PKG-220": "mismatch_over_1",
                                   "NOT-IN-2B": "missing_from_2b", "CAR-9": "blocked_17_5"})

    def test_variance_of_exactly_one_rupee_is_matched(self):
        books = [_books(invoice_no="SUP-1001", igst=Decimal("1801.00"))]
        self.assertEqual(g.build_itc_recon(books, self.parsed, [], RULES)["rows"][0]["recon_class"], "matched")

    def test_bill_of_entry_matches_import_section(self):
        boes = [{"shipment_id": "SHP-1", "boe_number": "BOE-9001", "igst_itc": Decimal("5400.00")}]
        row = g.build_itc_recon([], self.parsed, boes, RULES)["rows"][0]
        self.assertEqual((row["status"], row["recon_class"]), ("MATCHED_ELIGIBLE", "matched"))

    def test_official_layout_run_gives_the_same_packet_payable(self):
        with tempfile.TemporaryDirectory() as t:
            src = Path(t) / "in"
            shutil.copytree(g.FIXTURE_DIR, src)
            (src / f"gstr2b_{PERIOD}.json").write_text(OFFICIAL.read_text(encoding="utf-8"), encoding="utf-8")
            res = g.run_period(PERIOD, input_dir=src, import_dir=src, snapshot_dir=Path(t) / "none",
                               output_dir=Path(t) / "out", rules=RULES)
        self.assertEqual(res["gstr3b"]["table_6_1"]["total_pmt06_payable_inr"], Decimal("82386.71"))
        self.assertEqual(res["manifest"]["gstr2b_format"], "GSTN_OFFLINE_JSON_UNVERIFIED")


def sup_of(parsed, inum):
    return next(r for r in parsed["b2b"] if r["inum"] == inum)


class RegistrationSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _profile(self, data):
        path = self.dir / "company_profile.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_fixture_source_uses_rules_date(self):
        value, source = g.resolve_registration(RULES, source="fixture", profile_path=self.dir / "absent.json")
        self.assertEqual(value, "2026-12-07")
        self.assertIn("fixture source requested", source)

    def test_profile_date_is_used_when_present(self):
        path = self._profile({"gstin": "33AAAAA0000A1Z5", "gst_registration_date": "2026-12-05"})
        value, source = g.resolve_registration(RULES, source="profile", profile_path=path)
        self.assertEqual((value, source), ("2026-12-05", "data/company_profile.json"))

    def test_profile_without_a_valid_date_is_refused(self):
        for bad in ({}, {"gst_registration_date": ""}, {"gst_registration_date": "07/12/2026"}):
            path = self._profile(bad)
            with self.assertRaises(g.GstError):
                g.resolve_registration(RULES, source="profile", profile_path=path)

    def test_missing_profile_is_refused_under_profile_source(self):
        with self.assertRaises(g.GstError):
            g.resolve_registration(RULES, source="profile", profile_path=self.dir / "absent.json")

    def test_fixture_source_is_the_explicit_fallback_when_profile_is_absent(self):
        value, source = g.resolve_registration(RULES, source="fixture", profile_path=self.dir / "absent.json")
        self.assertEqual(value, "2026-12-07")
        self.assertIn("fixture", source)

    def test_cli_refuses_a_missing_profile_without_fixture_flag(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(g.GstError):
            g.run(["--period", PERIOD, "--dry-run", "--output-dir", str(self.dir / "cli2")])

    def test_profile_date_drives_rcm_blocking_and_is_recorded(self):
        path = self._profile({"gst_registration_date": "2026-12-05"})  # FSI-1001 (5 Dec) no longer pre-registration
        with tempfile.TemporaryDirectory() as t:
            res = g.run_period(PERIOD, input_dir=g.FIXTURE_DIR, import_dir=g.FIXTURE_DIR, snapshot_dir=Path(t) / "none",
                               output_dir=Path(t) / "out", rules=RULES, registration_source="profile", profile_path=path)
            text = (Path(t) / "out" / "filing-figures.md").read_text(encoding="utf-8")
        self.assertEqual(res["manifest"]["registration_date"], "2026-12-05")
        self.assertEqual(res["gstr3b"]["table_4"]["blocked_pre_registration_igst"], Decimal("0"))
        self.assertIn("Registration date used for RCM blocking: 2026-12-05 (source: data/company_profile.json)", text)

    def test_cli_accepts_fixture_registration_source(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = g.run(["--period", PERIOD, "--dry-run", "--registration-source", "fixture",
                          "--output-dir", str(self.dir / "cli")])
        self.assertEqual(code, 0)
        manifest = json.loads((self.dir / "cli" / "packet_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["registration_date_source"].split(" ")[0], "FIXTURE")


class ErpAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sales = [erp.adapt_sales_invoice(r, RULES)
                     for r in json.loads((erp.FIXTURE_DIR / "sales_invoices.json").read_text(encoding="utf-8"))]
        cls.by = {s["invoice_no"]: s for s in cls.sales}

    def test_place_of_supply_code_and_name_are_parsed(self):
        self.assertEqual(erp.parse_place("33-Tamil Nadu", RULES["state_codes"]), ("33", []))

    def test_place_code_name_disagreement_is_a_warning(self):
        code, warnings = erp.parse_place("27-Karnataka", RULES["state_codes"])
        self.assertEqual(code, "27")
        self.assertTrue(any(w.startswith("PLACE_NAME_CODE_MISMATCH") for w in warnings))

    def test_unknown_state_name_is_a_warning(self):
        _, warnings = erp.parse_place("99-Atlantis", RULES["state_codes"])
        self.assertTrue(any(w.startswith("PLACE_NAME_UNKNOWN") for w in warnings))

    def test_malformed_place_is_refused(self):
        with self.assertRaises(erp.AdapterError):
            erp.parse_place("Karnataka", RULES["state_codes"])

    def test_unknown_tax_head_is_refused(self):
        with self.assertRaises(erp.AdapterError):
            erp.tax_heads([{"account_head": "CESS - OPL", "tax_amount": "1.00"}])

    def test_gstin_state_mismatch_is_flagged_on_sale(self):
        self.assertIn("GSTIN_STATE_MISMATCH", " ".join(w for w in self.by["SINV-0003"]["warnings"]))

    def test_credit_note_is_negative_with_original_link(self):
        cn = self.by["SINV-0004"]
        self.assertEqual((cn["is_credit_note"], cn["original_invoice_no"]), ("yes", "SINV-0001"))
        self.assertEqual(cn["igst"], Decimal("-180.00"))
        self.assertEqual(cn["taxable_value"], Decimal("-1000.00"))

    def test_intrastate_sale_maps_cgst_and_sgst(self):
        s = self.by["SINV-0002"]
        self.assertEqual((s["cgst"], s["sgst"], s["igst"]), (Decimal("90.00"), Decimal("90.00"), Decimal("0.00")))

    def test_channel_mapping_for_overseas_and_marketplace(self):
        rec = dict(json.loads((erp.FIXTURE_DIR / "sales_invoices.json").read_text(encoding="utf-8"))[0])
        rec["gst_category"] = "Overseas"
        self.assertEqual(erp.adapt_sales_invoice(rec, RULES)["channel"], "export")
        rec = dict(rec, gst_category="Registered Regular", ecommerce_gstin="33KKKKK0000K1Z5")
        self.assertEqual(erp.adapt_sales_invoice(rec, RULES)["channel"], "marketplace_erp")

    def test_outward_reverse_charge_is_a_warning(self):
        rec = dict(json.loads((erp.FIXTURE_DIR / "sales_invoices.json").read_text(encoding="utf-8"))[0], is_reverse_charge=1)
        self.assertTrue(any("REVERSE_CHARGE_ON_SALE" in w for w in erp.adapt_sales_invoice(rec, RULES)["warnings"]))

    def test_mapped_sales_pass_the_gst_normaliser_and_splitter(self):
        rows = [{k: v for k, v in s.items() if k != "warnings"} for s in self.sales]
        normalised = [g.normalise_sale({k: str(v) for k, v in r.items()}) for r in rows]
        valid, exc = g.split_sales(normalised, RULES)
        self.assertIsInstance(valid, list)

    def test_purchase_ineligibility_maps_to_blocked_category(self):
        recs = json.loads((erp.FIXTURE_DIR / "purchase_invoices.json").read_text(encoding="utf-8"))
        pur = [erp.adapt_purchase_invoice(r) for r in recs]
        car = next(p for p in pur if p["invoice_no"] == "PINV-0002")
        self.assertEqual(car["category"], "section_17_5_ineligible")
        books = [{**p, "invoice_date": p["invoice_date"]} for p in pur]
        books = [{**b, "cgst": Decimal(b["cgst"]), "sgst": Decimal(b["sgst"]), "igst": Decimal(b["igst"]),
                  "taxable_value": Decimal(b["taxable_value"])} for b in books]
        res = g.build_itc_recon(books, {"b2b": [], "imports": []}, [], RULES)
        blocked = [r for r in res["rows"] if r["reference"] == "PINV-0002"][0]
        self.assertEqual(blocked["recon_class"], "blocked_17_5")

    def test_unknown_ineligibility_reason_is_refused(self):
        with self.assertRaises(erp.AdapterError):
            erp.adapt_purchase_invoice({"name": "P", "posting_date": "2026-12-01", "supplier_gstin": "29FFFFF0000F1Z9",
                                        "ineligibility_reason": "Something Else", "items": [], "taxes": []})

    def test_reverse_charge_purchase_flag_is_carried(self):
        rec = {"name": "P9", "posting_date": "2026-12-01", "supplier_gstin": "29FFFFF0000F1Z9", "is_reverse_charge": 1,
               "items": [{"item_group": "Software", "base_net_amount": "100.00"}], "taxes": []}
        self.assertTrue(erp.adapt_purchase_invoice(rec)["reverse_charge"])

    def test_payment_entry_and_bill_of_entry_mapping(self):
        pe = erp.adapt_payment_entry(json.loads((erp.FIXTURE_DIR / "payment_entries.json").read_text(encoding="utf-8"))[0])
        self.assertEqual((pe["utr"], pe["credit_inr"]), ("FAKEUTR000000011", Decimal("4001.29")))
        boe = erp.adapt_bill_of_entry(json.loads((erp.FIXTURE_DIR / "bills_of_entry.json").read_text(encoding="utf-8"))[0])
        self.assertEqual((boe["boe_number"], boe["igst_itc"]), ("BOE-9001", Decimal("5400.00")))

    def test_dry_run_writes_mapped_files_and_summary(self):
        with tempfile.TemporaryDirectory() as t:
            summary = erp.run_dry(erp.FIXTURE_DIR, Path(t), RULES)
            self.assertTrue((Path(t) / "erp_sales_mapped.csv").exists())
            self.assertTrue((Path(t) / "erp_adapter_summary.json").exists())
        self.assertIs(summary["ca_verified"], False)
        self.assertIs(summary["schema_verified"], False)
        self.assertEqual((summary["sales"], summary["purchases"], summary["boes"]), (4, 2, 1))

    def test_schema_is_unverified_and_live_is_refused(self):
        self.assertIs(erp.SCHEMA_VERIFIED, False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = erp.run(["--live"])
        self.assertEqual(code, erp.EXIT_REFUSED)
        self.assertIn("UNVERIFIED", out.getvalue())

    def test_dry_run_exits_zero(self):
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(erp.run(["--dry-run", "--output-dir", t]), 0)


if __name__ == "__main__":
    unittest.main()
