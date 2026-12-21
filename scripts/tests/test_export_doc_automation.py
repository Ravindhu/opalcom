import contextlib
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import export_calculator as ec  # noqa: E402
import export_doc_automation as eda  # noqa: E402

FIX = SCRIPTS / "tests" / "fixtures"
MANIFEST = FIX / "export_manifest_sample.csv"
SB_SAMPLE = FIX / "shipping_bill_sample.txt"
EBRC_SAMPLE = FIX / "ebrc_sample.txt"
RFD_FIXTURE = FIX / "rfd01_export_ledger_sample.csv"
AS_OF_PERIOD = "202608"


def rules():
    loaded, _ = ec.load_rules(ec.RULES_PATH)
    return loaded


def costing_for(eid="EXP-B2B-01"):
    groups = ec.group(ec.read_rows(MANIFEST, ec.MANIFEST_COLUMNS))
    return ec.process_export(eid, groups[eid], rules(), Decimal("1.0"))


def run_quiet(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = eda.run(argv)
    return code, out.getvalue()


class ChaPacketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_packet_files_written(self):
        code, out = run_quiet(["--mode", "cha-packet", "--input", str(MANIFEST), "--export-id", "EXP-B2B-01",
                               "--staging-dir", str(self.staging), "--dry-run"])
        self.assertEqual(code, 0, out)
        packet = self.staging / "cha_packet_EXP-B2B-01"
        for name in ("commercial_invoice_EXP-B2B-01.json", "commercial_invoice_EXP-B2B-01.md",
                     "packing_list_EXP-B2B-01.csv", "cha_checklist_EXP-B2B-01.csv"):
            self.assertTrue((packet / name).exists(), name)

    def test_invoice_declarations_origin_and_pending(self):
        result = eda.build_cha_packet(costing_for(), rules(), self.staging / "p", dry_run=True)
        invoice = json.loads((self.staging / "p" / "commercial_invoice_EXP-B2B-01.json").read_text(encoding="utf-8"))
        self.assertEqual(invoice["country_of_origin"], "INDIA")
        self.assertEqual(invoice["status"], "PENDING")
        self.assertFalse(invoice["ca_verified"])
        self.assertTrue(any("Letter of Undertaking" in d for d in invoice["declarations"]))
        self.assertIn("Indian origin", invoice["declarations"][0])
        self.assertEqual(result["status"], "PENDING")

    def test_invoice_total_excludes_margin_failure(self):
        eda.build_cha_packet(costing_for(), rules(), self.staging / "p", dry_run=True)
        invoice = json.loads((self.staging / "p" / "commercial_invoice_EXP-B2B-01.json").read_text(encoding="utf-8"))
        self.assertEqual([ln["sku_code"] for ln in invoice["lines"]], ["STN-01"])
        self.assertEqual(invoice["total_value_foreign"], "2160.00")
        self.assertEqual(invoice["excluded"][0]["sku_code"], "STN-02")
        self.assertIn("margin below floor", invoice["excluded"][0]["reasons"])

    def test_lut_arn_placeholder_is_a_blocker(self):
        result = eda.build_cha_packet(costing_for(), rules(), self.staging / "p", dry_run=True)
        self.assertTrue(any("LUT ARN" in b for b in result["blockers"]))
        self.assertFalse(result["ready_to_send"])

    def test_hold_sku_excluded_and_blocked(self):
        costing = costing_for()
        # STN-01 passes the margin floor; put STN-02 (margin-passing in this scenario) on regulatory HOLD.
        costing["lines"][1]["margin_status"] = "PASS"
        costing["lines"][1]["compliance_status"] = "HOLD"
        result = eda.build_cha_packet(costing, rules(), self.staging / "p", dry_run=True)
        self.assertTrue(any("HOLD" in b for b in result["blockers"]))
        self.assertFalse(result["ready_to_send"])
        invoice = json.loads((self.staging / "p" / "commercial_invoice_EXP-B2B-01.json").read_text(encoding="utf-8"))
        self.assertEqual([ln["sku_code"] for ln in invoice["lines"]], ["STN-01"])
        held = [e for e in invoice["excluded"] if e["sku_code"] == "STN-02"][0]
        self.assertIn("regulatory HOLD", held["reasons"])

    def test_all_excluded_is_refused(self):
        costing = costing_for()
        costing["lines"][0]["compliance_status"] = "HOLD"
        with self.assertRaises(ec.ExportError):
            eda.build_cha_packet(costing, rules(), self.staging / "p", dry_run=True)

    def test_checklist_flags_excluded_lines(self):
        eda.build_cha_packet(costing_for(), rules(), self.staging / "p", dry_run=True)
        with (self.staging / "p" / "cha_checklist_EXP-B2B-01.csv").open(encoding="utf-8") as fh:
            rows = {r["sku_code"]: r for r in csv.DictReader(fh)}
        self.assertEqual(rows["STN-01"]["packet_included"], "YES")
        self.assertEqual(rows["STN-02"]["packet_included"], "NO")
        self.assertIn("margin below floor", rows["STN-02"]["exclusion_reason"])
        self.assertEqual(rows["STN-01"]["shipping_bill_no"], "PENDING_FILING")

    def test_packing_carton_math(self):
        lines = [{"sku_code": "X", "hsn_code": "1", "qty": 40, "unit_weight_kg": "1.0", "unit_cbm": "0.01"}]
        rows, warnings = eda.packing_rows(lines, {"carton_tare_kg": 0.5, "max_carton_gross_kg": 20.0})
        cartons = [r for r in rows if r["carton_no"] != "TOTAL"]
        self.assertEqual([r["qty"] for r in cartons], [19, 19, 2])
        self.assertEqual(cartons[0]["net_weight_kg"], "19.000")
        self.assertEqual(cartons[0]["gross_weight_kg"], "19.500")
        total = rows[-1]
        self.assertEqual(total["carton_no"], "TOTAL")
        self.assertEqual(total["qty"], 40)
        self.assertEqual(total["product_cbm_m3"], "0.4000")
        self.assertEqual(warnings, [])

    def test_oversize_unit_warns_and_packs_one_per_carton(self):
        lines = [{"sku_code": "BIG", "hsn_code": "1", "qty": 2, "unit_weight_kg": "25.0", "unit_cbm": "0.1"}]
        rows, warnings = eda.packing_rows(lines, {"carton_tare_kg": 0.5, "max_carton_gross_kg": 20.0})
        self.assertEqual([r["qty"] for r in rows if r["carton_no"] != "TOTAL"], [1, 1])
        self.assertTrue(any("BIG" in w for w in warnings))

    def test_costing_json_missing_keys_refused(self):
        path = self.staging / "costing.json"
        path.write_text(json.dumps({"export_id": "EXP-B2B-01", "lines": []}), encoding="utf-8")
        with self.assertRaises(ec.ExportError) as ctx:
            eda.load_costing(path, None, rules(), Decimal("1.0"))
        self.assertIn("re-run export_calculator.py --mode quote", str(ctx.exception))

    def test_costing_line_missing_keys_refused(self):
        costing = costing_for()
        del costing["lines"][0]["unit_weight_kg"]
        path = self.staging / "costing.json"
        path.write_text(json.dumps(costing, default=str), encoding="utf-8")
        with self.assertRaises(ec.ExportError):
            eda.load_costing(path, None, rules(), Decimal("1.0"))

    def test_multi_export_csv_needs_export_id(self):
        with self.assertRaises(ec.ExportError):
            eda.load_costing(MANIFEST, None, rules(), Decimal("1.0"))
        loaded = eda.load_costing(MANIFEST, "EXP-AMZ-01", rules(), Decimal("1.0"))
        self.assertEqual(loaded["export_id"], "EXP-AMZ-01")

    def test_cha_packet_refused_without_input(self):
        code, out = run_quiet(["--mode", "cha-packet", "--staging-dir", str(self.staging), "--dry-run"])
        self.assertEqual(code, eda.EXIT_REFUSED)
        self.assertEqual(json.loads(out)["status"], "REFUSED")


class ParseDocTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self.tmp.name)
        self.usage = self.staging / "usage_log.json"
        self.config = eda.FIXTURES.parent.parent / "config" / "ai_governor.json"
        self.pricing = eda.PRICING_PATH

    def tearDown(self):
        self.tmp.cleanup()

    def parse(self, path, **kw):
        args = dict(doc_type=None, doc_id=None, ai_fallback=False, dry_run=True, staging_dir=self.staging,
                    usage_path=self.usage, config_path=self.config, pricing_path=self.pricing, today=date(2026, 8, 20))
        args.update(kw)
        return eda.parse_document(path, args.pop("doc_type"), args.pop("doc_id"), args.pop("ai_fallback"),
                                  args.pop("dry_run"), args.pop("staging_dir"), args.pop("usage_path"),
                                  args.pop("config_path"), args.pop("pricing_path"), args.pop("today"))

    def test_shipping_bill_fields(self):
        result = self.parse(SB_SAMPLE)
        self.assertEqual(result["doc_type"], "shipping-bill")
        f = result["fields"]
        self.assertEqual(f["shipping_bill_no"], "4500123456")
        self.assertEqual(f["shipping_bill_date"], "2026-08-14")
        self.assertEqual(f["port_code"], "INMAA1")
        self.assertEqual(f["leo_date"], "2026-08-15")
        self.assertEqual(f["fob_value_inr"], "375360.00")
        self.assertEqual(f["fob_value_foreign"], "4080.00")
        self.assertEqual(f["currency"], "EUR")
        self.assertEqual(f["invoice_no"], "EXP-B2B-01")
        self.assertEqual(f["rodtep_amount_inr"], "0.00")
        self.assertEqual(f["dbk_amount_inr"], "0.00")
        self.assertEqual(result["extraction_status"], "OK")

    def test_ebrc_fields(self):
        result = self.parse(EBRC_SAMPLE)
        self.assertEqual(result["doc_type"], "ebrc")
        f = result["fields"]
        self.assertEqual(f["ebrc_no"], "EBRC-FAKE-0001")
        self.assertEqual(f["ebrc_date"], "2026-08-20")
        self.assertEqual(f["bank_name"], "Demo Bank (fake)")
        self.assertEqual(f["shipping_bill_no"], "4500123456")
        self.assertEqual(f["realized_amount_foreign"], "4080.00")
        self.assertEqual(f["realization_date"], "2026-09-25")
        self.assertEqual(f["currency"], "EUR")
        self.assertEqual(result["extraction_status"], "OK")

    def test_output_is_pending_with_unverified_erp_payload(self):
        result = self.parse(SB_SAMPLE, doc_id="SB-TEST")
        data = json.loads(Path(result["written_to"]).read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "PENDING")
        self.assertEqual(data["approval_status"], "PENDING")
        self.assertIsNone(data["approved_by"])
        self.assertFalse(data["erp_update_payload"]["field_names_verified"])
        self.assertEqual(data["erp_update_payload"]["status"], "PENDING")
        self.assertTrue(Path(result["written_to"]).name == "export_doc_parsed_SB-TEST.json")

    def test_missing_required_field_needs_review(self):
        text = SB_SAMPLE.read_text(encoding="utf-8").replace("Port Code:", "Port Note:")
        path = self.staging / "sb_no_port.txt"
        path.write_text(text, encoding="utf-8")
        result = self.parse(path)
        self.assertEqual(result["extraction_status"], "NEEDS_REVIEW")
        self.assertIn("port_code", result["missing_required"])

    def test_unsupported_currency_flagged(self):
        text = SB_SAMPLE.read_text(encoding="utf-8").replace("Currency: EUR", "Currency: JPY")
        path = self.staging / "sb_jpy.txt"
        path.write_text(text, encoding="utf-8")
        result = self.parse(path)
        self.assertTrue(any("unsupported currency" in i for i in result["issues"]))
        self.assertEqual(result["extraction_status"], "NEEDS_REVIEW")

    def test_date_normalisation_formats(self):
        self.assertEqual(eda.normalise("date", "14-Aug-2026")[0], "2026-08-14")
        self.assertEqual(eda.normalise("date", "14/08/2026")[0], "2026-08-14")
        self.assertEqual(eda.normalise("date", "2026-08-14")[0], "2026-08-14")
        self.assertEqual(eda.normalise("date", "14-08-2026")[0], "2026-08-14")
        self.assertEqual(eda.normalise("date", "14 Aug 2026")[0], "2026-08-14")
        self.assertIsNotNone(eda.normalise("date", "not a date")[1])

    def test_amount_strips_symbols(self):
        self.assertEqual(eda.normalise("amount", "INR 1,23,456.5")[0], "123456.50")

    def test_undetectable_type_refused(self):
        path = self.staging / "random.txt"
        path.write_text("Hello world, nothing relevant here.", encoding="utf-8")
        with self.assertRaises(ec.ExportError):
            eda.detect_doc_type(path.read_text(encoding="utf-8"))
        code, out = run_quiet(["--mode", "parse-doc", "--file", str(path), "--staging-dir", str(self.staging), "--dry-run"])
        self.assertEqual(code, eda.EXIT_REFUSED)

    def test_ai_fallback_skipped_in_dry_run(self):
        text = SB_SAMPLE.read_text(encoding="utf-8").replace("Port Code:", "Port Note:")
        path = self.staging / "sb_no_port.txt"
        path.write_text(text, encoding="utf-8")
        with mock.patch.object(eda, "call_haiku_extract") as call:
            result = self.parse(path, ai_fallback=True, dry_run=True)
        call.assert_not_called()
        self.assertIn("dry-run", result["ai_fallback"])
        self.assertEqual(result["extraction_status"], "NEEDS_REVIEW")

    def test_ai_refused_with_blank_key(self):
        text = SB_SAMPLE.read_text(encoding="utf-8").replace("Port Code:", "Port Note:")
        path = self.staging / "sb_no_port.txt"
        path.write_text(text, encoding="utf-8")
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}), mock.patch.object(eda, "call_haiku_extract") as call:
            with self.assertRaises(ec.ExportError):
                self.parse(path, ai_fallback=True, dry_run=False)
        call.assert_not_called()

    def test_ai_refused_with_placeholder_key(self):
        text = SB_SAMPLE.read_text(encoding="utf-8").replace("Port Code:", "Port Note:")
        path = self.staging / "sb_no_port.txt"
        path.write_text(text, encoding="utf-8")
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "CHANGE_ME_anthropic_key"}), \
                mock.patch.object(eda, "call_haiku_extract") as call:
            with self.assertRaises(ec.ExportError):
                self.parse(path, ai_fallback=True, dry_run=False)
        call.assert_not_called()

    def test_pdf_without_pypdf_refused_clearly(self):
        pdf = self.staging / "doc.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        with mock.patch.dict(sys.modules, {"pypdf": None}):
            with self.assertRaises(ec.ExportError) as ctx:
                eda.read_text(pdf)
        self.assertIn("pypdf is not installed", str(ctx.exception))

    def test_cli_parse_fixture_dry_run(self):
        code, out = run_quiet(["--mode", "parse-doc", "--file", str(EBRC_SAMPLE), "--staging-dir", str(self.staging), "--dry-run"])
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["doc_type"], "ebrc")


class Rfd01Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def draft(self, ledger=RFD_FIXTURE, period=AS_OF_PERIOD, parsed_dir=None):
        return eda.build_rfd01(ledger, parsed_dir, period, self.staging, dry_run=True)

    def statement_rows(self, period=AS_OF_PERIOD):
        with (self.staging / f"rfd01_statement3_{period}.csv").open(encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    def test_statement_header_exact(self):
        self.draft()
        with (self.staging / f"rfd01_statement3_{AS_OF_PERIOD}.csv").open(encoding="utf-8") as fh:
            header = fh.readline().strip()
        self.assertEqual(header, ",".join(eda.RFD_COLUMNS))
        self.assertEqual(header.split(",")[4], "Export Type")

    def test_default_fixture_in_dry_run(self):
        code, out = run_quiet(["--mode", "rfd01-draft", "--period", AS_OF_PERIOD, "--staging-dir", str(self.staging), "--dry-run"])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.statement_rows()), 3)

    def test_wopay_wpay_and_itc_rule(self):
        self.draft()
        rows = {r["Invoice No"]: r for r in self.statement_rows()}
        self.assertEqual(rows["EXP-B2B-01"]["Export Type"], "WOPAY")
        self.assertEqual(rows["EXP-B2B-01"]["Eligible Unutilized ITC INR"], "78000.00")
        self.assertEqual(rows["EXP-C-01"]["Export Type"], "WPAY")
        self.assertEqual(rows["EXP-C-01"]["Eligible Unutilized ITC INR"], "0.00")

    def test_realized_currency_format(self):
        self.draft()
        rows = {r["Invoice No"]: r for r in self.statement_rows()}
        self.assertEqual(rows["EXP-B2B-01"]["Realized Foreign Currency"], "EUR 4080.00")
        self.assertEqual(rows["EXP-AMZ-01"]["Realized Foreign Currency"], "USD 11460.00")

    def test_meta_is_ca_unverified_with_banner(self):
        self.draft()
        meta = json.loads((self.staging / f"rfd01_statement3_{AS_OF_PERIOD}.meta.json").read_text(encoding="utf-8"))
        self.assertFalse(meta["ca_verified"])
        self.assertEqual(meta["status"], "PENDING")
        self.assertTrue(meta["banner"].startswith("DRAFT FOR CA REVIEW (D9)"))
        self.assertEqual(meta["row_count"], 3)

    def test_table_6a_zero_rated_rows(self):
        self.draft()
        with (self.staging / f"gstr1_table6a_{AS_OF_PERIOD}.csv").open(encoding="utf-8") as fh:
            rows = {r["Invoice Number"]: r for r in csv.DictReader(fh)}
        self.assertEqual(rows["EXP-B2B-01"]["Rate"], "0")
        self.assertEqual(rows["EXP-B2B-01"]["Integrated Tax"], "0.00")
        self.assertEqual(rows["EXP-C-01"]["Integrated Tax"], "TO_CONFIRM")

    def test_period_exclusion(self):
        self.draft(period="202609")
        meta = json.loads((self.staging / "rfd01_statement3_202609.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["row_count"], 0)
        self.assertEqual(len(meta["excluded"]), 3)

    def test_invalid_period_refused(self):
        code, out = run_quiet(["--mode", "rfd01-draft", "--period", "202613", "--staging-dir", str(self.staging), "--dry-run"])
        self.assertEqual(code, eda.EXIT_REFUSED)
        self.assertIn("YYYYMM", json.loads(out)["reason"])

    def test_invalid_gstin_flagged(self):
        path = self.staging / "ledger.csv"
        text = RFD_FIXTURE.read_text(encoding="utf-8").replace("27AAAAA0000A1Z5", "BADGSTIN", 1)
        path.write_text(text, encoding="utf-8")
        result = self.draft(ledger=path)
        self.assertTrue(any("GSTIN" in i for i in result["issues"]))

    def test_parsed_dir_fills_blank_port(self):
        ledger = self.staging / "ledger.csv"
        ledger.write_text(RFD_FIXTURE.read_text(encoding="utf-8").replace("INMAA1,4500123456", ",4500123456", 1), encoding="utf-8")
        parsed = self.staging / "parsed"
        parsed.mkdir()
        (parsed / "export_doc_parsed_SB.json").write_text(json.dumps({
            "doc_type": "shipping-bill", "fields": {"shipping_bill_no": "4500123456", "port_code": "INMAA1",
                                                    "shipping_bill_date": "2026-08-14"}}), encoding="utf-8")
        self.draft(ledger=ledger, parsed_dir=parsed)
        rows = {r["Invoice No"]: r for r in self.statement_rows()}
        self.assertEqual(rows["EXP-B2B-01"]["Port Code"], "INMAA1")

    def test_parsed_dir_conflict_flagged(self):
        parsed = self.staging / "parsed"
        parsed.mkdir()
        (parsed / "export_doc_parsed_EB.json").write_text(json.dumps({
            "doc_type": "ebrc", "fields": {"ebrc_no": "EBRC-FAKE-0001", "ebrc_date": "2026-08-20",
                                           "realized_amount_foreign": "4000.00"}}), encoding="utf-8")
        result = self.draft(parsed_dir=parsed)
        self.assertTrue(any("realized amount differs" in i for i in result["issues"]))

    def test_wopay_without_shipping_bill_flagged(self):
        path = self.staging / "ledger.csv"
        text = RFD_FIXTURE.read_text(encoding="utf-8").replace("4500123456", "", 1)
        path.write_text(text, encoding="utf-8")
        result = self.draft(ledger=path)
        self.assertTrue(any("no shipping_bill_no" in i for i in result["issues"]))


class RegistrationTests(unittest.TestCase):
    def test_verifier_registers_document_check(self):
        source = (SCRIPTS / "verify_vps_dryrun.py").read_text(encoding="utf-8")
        self.assertIn("def check_export_documents", source)
        self.assertIn("check_export_documents()", source)


if __name__ == "__main__":
    unittest.main()
