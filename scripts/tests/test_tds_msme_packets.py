"""TDS compliance packet (194C/194H/194I/194J/194Q deductions, challan totals, 194O recon) and MSME 43B(h) aging tracker.
Dry-run only. All identifiers in fixtures are fake."""
import contextlib
import copy
import io
import json
import re
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import msme_aging_tracker as msme  # noqa: E402
import tds_compliance_packet as tds  # noqa: E402

RULES = tds.load_rules()
PERIOD = "2026-12"
FAKE_PAN = "ZZZZZ0000Z"


def pay(pid, date_, vendor, vtype, section, amount):
    return {"payment_id": pid, "payment_date": date_, "vendor_ref": vendor, "vendor_type": vtype,
            "section": section, "taxable_inr": str(amount)}


def ded(payments, prior=None, rules=None):
    return tds.compute_deductions(payments, [{"vendor_ref": v, "section": s, "ytd_before_period_inr": str(a)}
                                             for (v, s), a in (prior or {}).items()], rules or RULES, PERIOD)


def by_id(res):
    return {r["payment_id"]: r for r in res["rows"]}


class TdsRateTests(unittest.TestCase):
    def test_rates_match_the_configured_sections(self):
        s = RULES["sections"]
        self.assertEqual(s["194C"]["rates_pct"], {"INDIVIDUAL_HUF": "1", "OTHER": "2"})
        self.assertEqual(s["194H"]["rates_pct"], {"ALL": "2"})
        self.assertEqual(s["194I_LB"]["rates_pct"], {"ALL": "10"})
        self.assertEqual(s["194I_PM"]["rates_pct"], {"ALL": "2"})
        self.assertEqual(s["194J_PROF"]["rates_pct"], {"ALL": "10"})
        self.assertEqual(s["194J_FTS"]["rates_pct"], {"ALL": "2"})
        self.assertEqual(s["194Q"]["rates_pct"], {"ALL": "0.1"})

    def test_individual_huf_194c_rate_is_one_percent(self):
        res = ded([pay("X1", "2026-12-02", "V-I", "INDIVIDUAL_HUF", "194C", 40000)])
        self.assertEqual((res["rows"][0]["rate_pct"], res["rows"][0]["tds_inr"]), (Decimal("1"), Decimal("400.00")))

    def test_new_act_payment_codes_are_used(self):
        res = ded([pay("X2", "2026-12-02", "V-O", "OTHER", "194C", 40000)])
        self.assertEqual(res["rows"][0]["payment_code"], "1024")
        self.assertEqual(res["rows"][0]["new_section"], "393(1)[6(i)]")


class TdsThresholdTests(unittest.TestCase):
    def test_194c_single_payment_over_30k_is_deducted(self):
        r = by_id(ded([pay("A", "2026-12-02", "V-S", "OTHER", "194C", 31000)]))["A"]
        self.assertEqual((r["status"], r["tds_inr"]), ("DEDUCT", Decimal("620.00")))

    def test_194c_below_single_and_aggregate_is_not_deducted(self):
        r = by_id(ded([pay("B", "2026-12-02", "V-S", "OTHER", "194C", 25000)]))["B"]
        self.assertEqual((r["status"], r["tds_inr"]), ("BELOW_THRESHOLD", Decimal("0.00")))

    def test_194c_aggregate_crossing_catches_up_earlier_payments(self):
        p = [pay("P1", "2026-12-02", "V-A", "OTHER", "194C", 25000), pay("P2", "2026-12-03", "V-A", "OTHER", "194C", 80000)]
        res = by_id(ded(p))
        self.assertEqual(res["P1"]["tds_inr"], Decimal("500.00"))   # catch-up on the earlier payment
        self.assertEqual(res["P2"]["tds_inr"], Decimal("1600.00"))
        self.assertEqual(sum(r["tds_inr"] for r in res.values()), Decimal("2100.00"))

    def test_194c_aggregate_exactly_100k_is_not_crossed(self):
        # Each payment stays at or under the 30,000 single limb, so only the 1,00,000 aggregate can trigger.
        p = [pay(f"E{i}", f"2026-12-0{i}", "V-B", "OTHER", "194C", a) for i, a in enumerate([30000, 30000, 30000, 10000], 1)]
        self.assertEqual(sum(r["tds_inr"] for r in ded(p)["rows"]), Decimal("0.00"))

    def test_194i_monthly_threshold_strictly_over_50k_with_catch_up(self):
        under = [pay("M1", "2026-12-01", "V-L", "OTHER", "194I_LB", 25000), pay("M2", "2026-12-02", "V-L", "OTHER", "194I_LB", 25000)]
        self.assertEqual(sum(r["tds_inr"] for r in ded(under)["rows"]), Decimal("0.00"))  # exactly 50,000: not crossed
        over = [pay("M3", "2026-12-01", "V-L", "OTHER", "194I_LB", 40000), pay("M4", "2026-12-02", "V-L", "OTHER", "194I_LB", 20000)]
        res = by_id(ded(over))
        self.assertEqual((res["M3"]["tds_inr"], res["M4"]["tds_inr"]), (Decimal("4000.00"), Decimal("2000.00")))

    def test_194j_aggregate_50k_strict_and_fts_rate(self):
        at = [pay("J1", "2026-12-01", "V-T", "OTHER", "194J_FTS", 50000)]
        self.assertEqual(ded(at)["rows"][0]["tds_inr"], Decimal("0.00"))
        over = [pay("J2", "2026-12-01", "V-T", "OTHER", "194J_FTS", 30000), pay("J3", "2026-12-02", "V-T", "OTHER", "194J_FTS", 30000)]
        self.assertEqual(sum(r["tds_inr"] for r in ded(over)["rows"]), Decimal("1200.00"))

    def test_194j_prior_period_total_counts_toward_the_aggregate(self):
        res = ded([pay("J4", "2026-12-01", "V-P", "OTHER", "194J_PROF", 10000)], prior={("V-P", "194J_PROF"): 45000})
        self.assertEqual(res["rows"][0]["tds_inr"], Decimal("1000.00"))

    def test_194h_aggregate_20k_catches_up(self):
        res = by_id(ded([pay("H1", "2026-12-05", "V-AG", "OTHER", "194H", 15000), pay("H2", "2026-12-06", "V-AG", "OTHER", "194H", 30000)]))
        self.assertEqual((res["H1"]["tds_inr"], res["H2"]["tds_inr"]), (Decimal("300.00"), Decimal("600.00")))


class Tds194QTests(unittest.TestCase):
    def test_only_the_excess_above_50_lakh_is_deducted(self):
        r = by_id(ded([pay("Q1", "2026-12-13", "V-SUP", "OTHER", "194Q", 6000000)]))["Q1"]
        self.assertEqual((r["deductible_base_inr"], r["tds_inr"]), (Decimal("1000000.00"), Decimal("1000.00")))

    def test_prior_total_pushes_excess_into_a_later_payment(self):
        r = by_id(ded([pay("Q2", "2026-12-13", "V-SUP", "OTHER", "194Q", 200000)], prior={("V-SUP", "194Q"): 4900000}))["Q2"]
        self.assertEqual((r["deductible_base_inr"], r["tds_inr"]), (Decimal("100000.00"), Decimal("100.00")))

    def test_below_50_lakh_is_not_deducted(self):
        r = by_id(ded([pay("Q3", "2026-12-13", "V-SUP", "OTHER", "194Q", 4000000)]))["Q3"]
        self.assertEqual(r["tds_inr"], Decimal("0.00"))

    def test_buyer_turnover_flag_off_switches_194q_off(self):
        rules = copy.deepcopy(RULES)
        rules["buyer_turnover_gt_10cr_for_194q"] = False
        r = by_id(ded([pay("Q4", "2026-12-13", "V-SUP", "OTHER", "194Q", 6000000)], rules=rules))["Q4"]
        self.assertEqual((r["tds_inr"], r["status"]), (Decimal("0.00"), "NOT_APPLICABLE_194Q_FLAG_OFF"))


class TdsRoutingTests(unittest.TestCase):
    def test_non_deductible_section_is_marked_and_not_deducted(self):
        r = by_id(ded([pay("N1", "2026-12-14", "V-E", "OTHER", "NONE", 100000)]))["N1"]
        self.assertEqual((r["status"], r["tds_inr"]), ("NOT_DEDUCTIBLE_SECTION", Decimal("0")))

    def test_194o_is_a_credit_not_a_deduction_we_make(self):
        res = ded([pay("O1", "2026-12-14", "V-O", "OTHER", "194O", 100000)])
        self.assertEqual(res["rows"], [])
        self.assertTrue(any("not a deduction we make" in e["reason"] for e in res["exceptions"]))

    def test_payments_outside_the_period_are_ignored(self):
        res = ded([pay("OUT", "2026-11-30", "V-X", "OTHER", "194C", 900000)])
        self.assertEqual(res["rows"], [])


class ChallanAndReconTests(unittest.TestCase):
    def test_fixture_challan_totals_and_due_date(self):
        with tempfile.TemporaryDirectory() as t:
            res = tds.run_period(PERIOD, input_dir=tds.FIXTURE_DIR, output_dir=Path(t) / "p", rules=RULES)
        self.assertEqual(res["challan"]["total_tds_inr"], Decimal("18600.00"))
        self.assertEqual(res["challan"]["by_section"]["194C"]["tds_inr"], Decimal("2100.00"))
        self.assertEqual(res["challan"]["deposit_due_date"], "2027-01-07")

    def test_due_date_is_the_seventh_of_the_following_month(self):
        rows = [{"section": "194C", "new_section": "x", "payment_code": "1024", "vendor_ref": "V", "tds_inr": Decimal("10"),
                 "status": "DEDUCT"}]
        self.assertEqual(tds.challan_totals(rows, "2026-11", RULES)["deposit_due_date"], "2026-12-07")
        self.assertEqual(tds.challan_totals(rows, "2026-12", RULES)["deposit_due_date"], "2027-01-07")

    def test_194o_reconciliation_flags_variance_over_one_rupee(self):
        stmt = [{"operator": "Amazon", "statement_ref": "A", "gross_taxable_net_of_returns_inr": "450000.00",
                 "tds_194o_credited_inr": "450.00"},
                {"operator": "Meesho", "statement_ref": "M", "gross_taxable_net_of_returns_inr": "60000.00",
                 "tds_194o_credited_inr": "57.00"}]
        rows = {r["operator"]: r for r in tds.reconcile_194o(stmt, RULES)}
        self.assertEqual(rows["Amazon"]["status"], "OK")
        self.assertEqual((rows["Meesho"]["variance_inr"], rows["Meesho"]["status"]), (Decimal("-3.00"), "REVIEW"))

    def test_194o_variance_of_exactly_one_rupee_is_ok_and_just_over_is_review(self):
        base = {"operator": "X", "statement_ref": "S", "gross_taxable_net_of_returns_inr": "100000.00"}
        self.assertEqual(tds.reconcile_194o([{**base, "tds_194o_credited_inr": "101.00"}], RULES)[0]["status"], "OK")
        self.assertEqual(tds.reconcile_194o([{**base, "tds_194o_credited_inr": "101.01"}], RULES)[0]["status"], "REVIEW")

    def test_summary_is_marked_draft_with_warning_and_due_date(self):
        with tempfile.TemporaryDirectory() as t:
            tds.run_period(PERIOD, input_dir=tds.FIXTURE_DIR, output_dir=Path(t) / "p", rules=RULES)
            text = (Path(t) / "p" / "tds-summary.md").read_text(encoding="utf-8")
        self.assertEqual(text.splitlines()[0], "# DRAFT — PENDING CA REVIEW")
        self.assertIn(tds.CA_WARNING, text)
        self.assertIn("2027-01-07", text)
        self.assertIn("Deposit only after CA approval", text)

    def test_outputs_carry_no_pan_and_no_live_flags(self):
        with tempfile.TemporaryDirectory() as t:
            tds.run_period(PERIOD, input_dir=tds.FIXTURE_DIR, output_dir=Path(t) / "p", rules=RULES)
            for f in (Path(t) / "p").iterdir():
                self.assertNotIn(FAKE_PAN, f.read_text(encoding="utf-8"), f.name)
                self.assertNotIn('"ca_verified": true', f.read_text(encoding="utf-8").lower(), f.name)

    def test_rules_refuse_ca_verified_true(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "r.json"
            path.write_text(json.dumps({**RULES, "ca_verified": True}), encoding="utf-8")
            with self.assertRaises(tds.TdsError):
                tds.load_rules(path)

    def test_period_must_be_yyyy_mm(self):
        with self.assertRaises(tds.TdsError):
            with tempfile.TemporaryDirectory() as t:
                tds.run_period("2026/12", input_dir=tds.FIXTURE_DIR, output_dir=Path(t), rules=RULES)

    def test_cli_dry_run_exits_zero_and_live_exits_three(self):
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tds.run(["--period", PERIOD, "--dry-run", "--output-dir", t]), 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(tds.run(["--period", PERIOD, "--live"]), tds.EXIT_REFUSED)
        self.assertIn("REFUSED", out.getvalue())


MSME_RULES = msme.load_rules()


def row(**kw):
    base = {"invoice_no": "I", "supplier_ref": "S", "udyam_class": "Small", "invoice_date": "2026-12-01",
            "acceptance_date": "", "written_agreement": "NO", "amount_inr": "1000.00", "paid_date": ""}
    base.update(kw)
    return base


class MsmeAgingTests(unittest.TestCase):
    def test_15_day_limit_without_agreement(self):
        r = msme.classify(row(invoice_date="2026-12-01"), date(2026, 12, 16), MSME_RULES)
        self.assertEqual((r["limit_days"], r["days_outstanding"], r["days_remaining"], r["status"]), (15, 15, 0, "DUE_WITHIN_7"))
        self.assertEqual(msme.classify(row(invoice_date="2026-12-01"), date(2026, 12, 17), MSME_RULES)["status"], "BREACHED")

    def test_45_day_limit_with_written_agreement(self):
        r = row(invoice_date="2026-11-01", written_agreement="YES")
        self.assertEqual(msme.classify(r, date(2026, 12, 15), MSME_RULES)["status"], "DUE_WITHIN_7")  # 44 days, 1 left
        self.assertEqual(msme.classify(r, date(2026, 12, 17), MSME_RULES)["status"], "BREACHED")      # 46 days

    def test_due_within_15_band(self):
        r = msme.classify(row(invoice_date="2026-12-01"), date(2026, 12, 6), MSME_RULES)  # 5 days, 10 left
        self.assertEqual((r["days_remaining"], r["status"]), (10, "DUE_WITHIN_15"))
        self.assertTrue(r["alert"])

    def test_acceptance_date_overrides_invoice_date(self):
        r = msme.classify(row(invoice_date="2026-11-01", acceptance_date="2026-12-01"), date(2026, 12, 10), MSME_RULES)
        self.assertEqual((r["reference_date"], r["days_outstanding"]), ("2026-12-01", 9))

    def test_paid_on_time_and_paid_late(self):
        on_time = msme.classify(row(invoice_date="2026-11-01", paid_date="2026-11-16"), date(2026, 12, 24), MSME_RULES)
        self.assertEqual(on_time["status"], "PAID_ON_TIME")  # exactly 15 days: not late
        late = msme.classify(row(invoice_date="2026-11-01", paid_date="2026-11-17"), date(2026, 12, 24), MSME_RULES)
        self.assertEqual((late["status"], late["alert"]), ("PAID_LATE_43BH_RISK", True))

    def test_medium_is_flagged_for_ca_and_never_an_alert(self):
        r = msme.classify(row(udyam_class="Medium", invoice_date="2026-11-01", written_agreement="YES"),
                          date(2026, 12, 24), MSME_RULES)
        self.assertEqual((r["status"], r["alert"]), ("MEDIUM_CA_REVIEW", False))

    def test_other_class_is_ignored(self):
        self.assertEqual(msme.classify(row(udyam_class="Other"), date(2026, 12, 24), MSME_RULES)["status"], "NOT_MSME")

    def test_bad_date_is_refused(self):
        with self.assertRaises(msme.MsmeError):
            msme.classify(row(invoice_date="01/12/2026"), date(2026, 12, 24), MSME_RULES)

    def test_digest_lines_for_breach_due_and_late(self):
        rows = [msme.classify(row(invoice_no="B", invoice_date="2026-11-01"), date(2026, 12, 24), MSME_RULES),
                msme.classify(row(invoice_no="D", invoice_date="2026-12-10"), date(2026, 12, 24), MSME_RULES),
                msme.classify(row(invoice_no="L", invoice_date="2026-11-01", paid_date="2026-12-03"), date(2026, 12, 24), MSME_RULES)]
        lines = msme.digest_lines(rows)
        self.assertTrue(any(l.startswith("BREACHED") and "invoice B" in l for l in lines))
        self.assertTrue(any(l.startswith("DUE IN 1 DAY") and "invoice D" in l for l in lines))
        self.assertTrue(any(l.startswith("PAID LATE") and "invoice L" in l for l in lines))

    def test_fixture_run_counts_and_digest(self):
        with tempfile.TemporaryDirectory() as t:
            d = msme.run_tracker(msme.read_csv(msme.FIXTURE_DIR / "msme_unpaid_2026-12.csv"), date(2026, 12, 24), MSME_RULES, Path(t))
            self.assertTrue((Path(t) / "msme_aging_20261224.csv").exists())
        self.assertEqual(d["counts"]["BREACHED"], 2)
        self.assertEqual(d["counts"]["DUE_WITHIN_7"], 2)
        self.assertEqual(d["counts"]["PAID_LATE_43BH_RISK"], 1)
        self.assertEqual(d["medium_for_ca_review"], ["MD-006"])
        self.assertIs(d["ca_verified"], False)

    def test_rules_refuse_ca_verified_true(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "m.json"
            path.write_text(json.dumps({**MSME_RULES, "ca_verified": True}), encoding="utf-8")
            with self.assertRaises(msme.MsmeError):
                msme.load_rules(path)

    def test_cli_dry_run_exits_zero_and_live_exits_three(self):
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(msme.run(["--as-of", "2026-12-24", "--dry-run", "--output-dir", t]), 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(msme.run(["--as-of", "2026-12-24", "--live"]), msme.EXIT_REFUSED)
        self.assertIn("REFUSED", out.getvalue())

    def test_fixtures_contain_no_real_looking_pan(self):
        pan = re.compile(r"[A-Z]{5}[0-9]{4}[A-Z]")
        for f in list(msme.FIXTURE_DIR.iterdir()) + list(tds.FIXTURE_DIR.iterdir()):
            if f.is_file():
                for m in pan.findall(f.read_text(encoding="utf-8")):
                    self.assertEqual(m[:5], "ZZZZZ", f"{f.name}: {m}")


class GuardCrossCheckTests(unittest.TestCase):
    def _classified(self):
        return [msme.classify(r, date(2026, 12, 24), MSME_RULES) for r in msme.read_csv(msme.FIXTURE_DIR / "msme_unpaid_2026-12.csv")]

    def _guard(self):
        return msme.load_guard_payload(msme.FIXTURE_DIR / "guard_ap_batch_sample.json")

    def test_fixture_guard_proposal_agrees_on_every_unpaid_micro_small_invoice(self):
        cross = msme.guard_cross_check(self._classified(), self._guard())
        self.assertTrue(cross)
        self.assertEqual({c["result"] for c in cross}, {"AGREE"})
        self.assertNotIn("MD-006", [c["invoice_no"] for c in cross])  # Medium is CA-review only, not cross-checked

    def test_breach_flag_disagreement_is_a_mismatch(self):
        guard = self._guard()
        for i in guard["items"]:
            if i["invoice_no"] == "SM-003":
                i["legal_limit_exceeded"] = True  # guard says breached, tracker says due in 3 days
        cross = {c["invoice_no"]: c for c in msme.guard_cross_check(self._classified(), guard)}
        self.assertEqual(cross["SM-003"]["result"], "MISMATCH")

    def test_invoice_missing_from_guard_or_tracker_is_reported(self):
        guard = self._guard()
        guard["items"] = [i for i in guard["items"] if i["invoice_no"] != "MI-001"]
        guard["items"].append({"invoice_no": "ONLY-GUARD", "msme_type": "Small", "legal_limit_exceeded": False})
        cross = {c["invoice_no"]: c["result"] for c in msme.guard_cross_check(self._classified(), guard)}
        self.assertEqual(cross["MI-001"], "MISSING_IN_GUARD")
        self.assertEqual(cross["ONLY-GUARD"], "MISSING_IN_TRACKER")

    def test_paid_invoices_are_not_cross_checked(self):
        cross = msme.guard_cross_check(self._classified(), self._guard())
        self.assertNotIn("MI-007", [c["invoice_no"] for c in cross])  # paid on time
        self.assertNotIn("SM-008", [c["invoice_no"] for c in cross])  # paid late

    def test_run_tracker_records_disagreement_count(self):
        guard = self._guard()
        guard["items"][2]["legal_limit_exceeded"] = True
        with tempfile.TemporaryDirectory() as t:
            d = msme.run_tracker(msme.read_csv(msme.FIXTURE_DIR / "msme_unpaid_2026-12.csv"), date(2026, 12, 24), MSME_RULES,
                                 Path(t), guard_payload=guard)
        self.assertEqual(d["guard_disagreements"], 1)

    def test_cli_with_guard_proposal_exits_zero(self):
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
            code = msme.run(["--as-of", "2026-12-24", "--dry-run", "--output-dir", t,
                             "--guard-proposal", str(msme.FIXTURE_DIR / "guard_ap_batch_sample.json")])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
