"""Closures for the Razorpay export, NDR/RTO approval routing, the 48-hour digest trigger and the TDS/MSME views.

Everything runs in temporary folders. No test calls a live service. Fixtures are fake (FAKE IDs, fake UTRs, signed with
the fixture secret). The real staging queue, the real safe-pause state and the real audit log are never touched.
"""
import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import approval_store as ast_  # noqa: E402
import msme_aging_tracker as msme  # noqa: E402
import razorpay_webhook_receiver as rzp  # noqa: E402
import rto_claims_prep as rto  # noqa: E402
import safe_pause as sp  # noqa: E402
import tds_compliance_packet as tds  # noqa: E402
import tds_msme_guard as tg  # noqa: E402
import whatsapp_support_engine as wa  # noqa: E402
from common import IST  # noqa: E402


def quiet(fn, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*args, **kwargs)
    return code, buf.getvalue()


class RazorpayExportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.staging = self.root / "staging"
        self.export = self.root / "recon_input"
        self.receipts = self.root / "receipts.json"
        self.audit = self.root / "audit.jsonl"
        self.deliveries = json.loads(rzp.FIXTURE.read_text(encoding="utf-8"))["deliveries"]

    def tearDown(self):
        self._tmp.cleanup()

    def deliver_all(self):
        """Stage each fixture delivery as a PENDING proposal. Returns [(delivery index, proposal file name or None)]."""
        out = []
        for index, delivery in enumerate(self.deliveries, start=1):
            body = str(delivery["body"]).encode("utf-8")
            code, result = rzp.handle_delivery(body, delivery.get("signature"), rzp.FIXTURE_SECRET, self.staging)
            out.append((index, result.get("proposal")))
        return out

    def approve(self, name):
        ast_.decide(self.staging / name, "APPROVED", actor_id="test-promoter", audit_path=self.audit)

    def reject(self, name):
        ast_.decide(self.staging / name, "REJECTED", actor_id="test-promoter", audit_path=self.audit)

    def read_csv(self, name):
        with (self.export / name).open(newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    def run_export(self, period):
        return rzp.export_approved(self.staging, self.export, period, self.receipts, audit_path=self.audit)

    def first_approved_payload(self):
        for path in sorted(self.staging.glob("*.json")):
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("action_type") == rzp.ACTION_TYPE and record.get("status") == "APPROVED":
                return record["payload"]
        raise AssertionError("no approved proposal staged")

    def test_only_approved_records_are_exported(self):
        staged = [name for _, name in self.deliver_all() if name]
        self.assertGreaterEqual(len(staged), 2, "fixture must stage at least two proposals")
        self.approve(staged[0])
        self.reject(staged[1])
        payload = json.loads((self.staging / staged[0]).read_text(encoding="utf-8"))["payload"]
        expected_pay = {p["payment_id"] for p in payload["payments"]}
        expected_set = {s["settlement_id"] for s in payload["settlements"]}
        period = (payload["payments"][0]["captured_at"] if payload["payments"] else payload["settlements"][0]["settled_on"])[:7]

        result = self.run_export(period)

        self.assertEqual(result["status"], "EXPORTED")
        self.assertEqual(result["skipped_not_approved"], len(staged) - 1)
        exported_pay = {r["payment_id"] for r in self.read_csv(f"razorpay_payments_{period}.csv")}
        exported_set = {r["settlement_id"] for r in self.read_csv(f"razorpay_settlements_{period}.csv")}
        self.assertEqual(exported_pay, expected_pay)
        self.assertEqual(exported_set, expected_set)

    def test_export_headers_match_reconciler_inputs(self):
        staged = [name for _, name in self.deliver_all() if name]
        self.approve(staged[0])
        payload = json.loads((self.staging / staged[0]).read_text(encoding="utf-8"))["payload"]
        period = (payload["payments"][0]["captured_at"] if payload["payments"] else payload["settlements"][0]["settled_on"])[:7]
        self.run_export(period)
        pay_header = (self.export / f"razorpay_payments_{period}.csv").read_text(encoding="utf-8").splitlines()[0].split(",")
        set_header = (self.export / f"razorpay_settlements_{period}.csv").read_text(encoding="utf-8").splitlines()[0].split(",")
        self.assertEqual(pay_header, rzp.PAYMENT_COLUMNS)
        self.assertEqual(set_header, rzp.SETTLEMENT_COLUMNS)
        # The reconciler reads these same headers from its own fixtures (scripts/tests/fixtures/recon).
        recon = SCRIPTS / "tests" / "fixtures" / "recon"
        self.assertEqual(pay_header, (recon / f"razorpay_payments_{period}.csv").read_text(encoding="utf-8").splitlines()[0].split(","))
        self.assertEqual(set_header, (recon / f"razorpay_settlements_{period}.csv").read_text(encoding="utf-8").splitlines()[0].split(","))

    def test_rerun_exports_nothing_new_and_leaves_files_unchanged(self):
        staged = [name for _, name in self.deliver_all() if name]
        self.approve(staged[0])
        payload = json.loads((self.staging / staged[0]).read_text(encoding="utf-8"))["payload"]
        period = (payload["payments"][0]["captured_at"] if payload["payments"] else payload["settlements"][0]["settled_on"])[:7]
        first = self.run_export(period)
        before = {p.name: p.read_bytes() for p in self.export.glob("*.csv")}
        second = self.run_export(period)
        self.assertEqual(first["status"], "EXPORTED")
        self.assertEqual(second["status"], "NOTHING_NEW")
        self.assertEqual(second["added_payments"] + second["added_settlements"], 0)
        after = {p.name: p.read_bytes() for p in self.export.glob("*.csv")}
        self.assertEqual(before, after)

    def test_same_payment_in_two_approved_files_is_exported_once(self):
        staged = [name for _, name in self.deliver_all() if name]
        self.approve(staged[0])
        payload = json.loads((self.staging / staged[0]).read_text(encoding="utf-8"))["payload"]
        if not payload["payments"] and not payload["settlements"]:
            self.skipTest("first fixture proposal carries no rows")
        period = (payload["payments"][0]["captured_at"] if payload["payments"] else payload["settlements"][0]["settled_on"])[:7]
        # A second approved file that repeats the same rows (a re-upload that bypassed delivery dedupe).
        dup = ast_.stage_pending(self.staging, "dup_payment_copy.json", rzp.ACTION_TYPE, payload)
        self.approve(dup.name)
        result = self.run_export(period)
        self.assertGreater(result["skipped_duplicate"], 0)
        ids = [r["payment_id"] for r in self.read_csv(f"razorpay_payments_{period}.csv")]
        self.assertEqual(len(ids), len(set(ids)))
        sids = [r["settlement_id"] for r in self.read_csv(f"razorpay_settlements_{period}.csv")]
        self.assertEqual(len(sids), len(set(sids)))

    def test_rows_outside_the_period_are_not_exported(self):
        staged = [name for _, name in self.deliver_all() if name]
        self.approve(staged[0])
        result = self.run_export("2001-01")
        self.assertEqual(result["status"], "NOTHING_NEW")
        self.assertGreater(result["skipped_out_of_period"], 0)
        self.assertEqual(self.read_csv("razorpay_payments_2001-01.csv"), [])

    def test_invalid_period_is_refused(self):
        with self.assertRaises(ValueError):
            rzp.export_approved(self.staging, self.export, "2026/12", self.receipts, audit_path=self.audit)

    def test_export_never_writes_an_approval_status(self):
        staged = [name for _, name in self.deliver_all() if name]
        self.approve(staged[0])
        self.run_export("2026-12")
        for path in self.staging.glob("*.json"):
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn(record["status"], ("PENDING", "APPROVED", "REJECTED"))
        # The export reads approvals; it must not create or promote any of them.
        self.assertEqual(json.loads((self.staging / staged[0]).read_text(encoding="utf-8"))["status"], "APPROVED")


class ShippingStagingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.staging = self.root / "staging"

    def tearDown(self):
        self._tmp.cleanup()

    def staged(self, action):
        if not self.staging.exists():
            return []
        out = []
        for path in self.staging.glob("*.json"):
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("action_type") == action:
                out.append(record)
        return out

    def test_whatsapp_stages_pending_drafts_when_asked(self):
        code, out = quiet(wa.run, ["--dry-run", "--as-of", "2026-12-25", "--out-root", str(self.root / "wa"),
                                   "--staging-dir", str(self.staging)])
        self.assertEqual(code, 0)
        records = self.staged("WHATSAPP_NDR_DRAFTS")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "PENDING")
        self.assertEqual(records[0]["payload"]["status"], "PENDING")
        self.assertEqual(len(records[0]["payload"]["outbound_templates"]), len(json.loads(wa.FIXTURE_DIR.joinpath("events.json").read_text(encoding="utf-8"))))

    def test_whatsapp_without_staging_dir_stages_nothing(self):
        quiet(wa.run, ["--dry-run", "--as-of", "2026-12-25", "--out-root", str(self.root / "wa")])
        self.assertFalse(self.staging.exists())

    def test_rto_stages_pending_claims_when_claims_are_drafted(self):
        code, out = quiet(rto.run, ["--dry-run", "--as-of", "2026-12-25", "--input-dir", str(rto.FIXTURE_DIR),
                                    "--out-root", str(self.root / "rto"), "--staging-dir", str(self.staging)])
        self.assertEqual(code, 0)
        packet = json.loads(next((self.root / "rto").glob("rto_claims_*.json")).read_text(encoding="utf-8"))
        records = self.staged("RTO_CLAIM_DRAFTS")
        # The fixture carries claimable returns, so this must draft claims and stage exactly one PENDING record.
        self.assertGreater(packet["claims_drafted"], 0)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "PENDING")
        self.assertEqual(len(records[0]["payload"]["claims"]), packet["claims_drafted"])
        self.assertEqual(code, 0)

    def test_staged_records_never_arrive_approved(self):
        quiet(wa.run, ["--dry-run", "--as-of", "2026-12-25", "--out-root", str(self.root / "wa"),
                       "--staging-dir", str(self.staging)])
        for record in self.staged("WHATSAPP_NDR_DRAFTS"):
            self.assertNotEqual(record["status"], "APPROVED")


class DigestTriggerTests(unittest.TestCase):
    NOW = datetime(2026, 12, 26, 9, 0, tzinfo=IST)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "safe_pause_state.json"
        self.audit = self.root / "audit.jsonl"
        self.owner_on = self.root / "owner_on.json"
        self.owner_off = self.root / "owner_off.json"
        self.owner_on.write_text(json.dumps({"confirmations": {"D10_48h_digest_trigger": {"value": True}}}), encoding="utf-8")
        self.owner_off.write_text(json.dumps({"confirmations": {"D10_48h_digest_trigger": {"value": False}}}), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def acknowledge_hours_ago(self, hours):
        sp.acknowledge("test-promoter", self.state, now=self.NOW - timedelta(hours=hours), audit_path=self.audit)

    def test_fires_when_digest_is_overdue(self):
        self.acknowledge_hours_ago(49)
        result = sp.evaluate({}, self.state, now=self.NOW, audit_path=self.audit, owner_path=self.owner_on)
        self.assertTrue(result["paused"])
        self.assertIn(sp.TRIGGER_UNACK, result["fired"])
        with self.assertRaises(sp.SafePauseActive):
            sp.check(self.state)

    def test_does_not_fire_inside_48_hours(self):
        self.acknowledge_hours_ago(47)
        result = sp.evaluate({}, self.state, now=self.NOW, audit_path=self.audit, owner_path=self.owner_on)
        self.assertFalse(result["paused"])
        self.assertNotIn(sp.TRIGGER_UNACK, result["fired"])

    def test_owner_turning_the_rule_off_stops_the_trigger(self):
        self.acknowledge_hours_ago(72)
        result = sp.evaluate({}, self.state, now=self.NOW, audit_path=self.audit, owner_path=self.owner_off)
        self.assertNotIn(sp.TRIGGER_UNACK, result["fired"])
        self.assertFalse(result["paused"])

    def test_missing_owner_file_keeps_the_rule_on(self):
        self.assertTrue(sp.digest_trigger_enabled(self.root / "absent.json"))
        self.assertFalse(sp.digest_trigger_enabled(self.owner_off))
        self.assertTrue(sp.digest_trigger_enabled(self.owner_on))

    def test_no_acknowledgement_on_record_does_not_fire(self):
        result = sp.evaluate({}, self.state, now=self.NOW, audit_path=self.audit, owner_path=self.owner_on)
        self.assertNotIn(sp.TRIGGER_UNACK, result["fired"])

    def test_acknowledging_resets_the_clock_and_does_not_refire(self):
        self.acknowledge_hours_ago(49)
        sp.evaluate({}, self.state, now=self.NOW, audit_path=self.audit, owner_path=self.owner_on)
        # The promoter acknowledges now. The overdue trigger must not fire again on the next cycle.
        sp.acknowledge("test-promoter", self.state, now=self.NOW + timedelta(hours=1), audit_path=self.audit)
        later = sp.evaluate({}, self.state, now=self.NOW + timedelta(hours=2), audit_path=self.audit, owner_path=self.owner_on)
        self.assertNotIn(sp.TRIGGER_UNACK, later["fired"])

    def test_pause_stays_until_a_promoter_resume(self):
        self.acknowledge_hours_ago(49)
        sp.evaluate({}, self.state, now=self.NOW, audit_path=self.audit, owner_path=self.owner_on)
        sp.acknowledge("test-promoter", self.state, now=self.NOW + timedelta(hours=1), audit_path=self.audit)
        self.assertTrue(sp.status(self.state)["paused"])
        sp.resume("test-promoter", "digest acknowledged, pause reviewed", self.state, audit_path=self.audit)
        self.assertFalse(sp.status(self.state)["paused"])


class MsmeTdsViewTests(unittest.TestCase):
    RULES = json.loads(tg.DEFAULT_RULES.read_text(encoding="utf-8"))
    AS_OF = date(2026, 12, 25)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def row(self, **kw):
        base = {"invoice_no": "FAKE-INV-001", "supplier": "FAKE SUPPLIER", "msme_type": "Non-MSME",
                "invoice_date": "2026-12-01", "acceptance_date": "", "written_agreement": "NO",
                "taxable_amount": "100000.00", "gross_amount": "100000.00", "tds_section": "NONE",
                "payee_type": "OTHER", "paid_date": ""}
        base.update(kw)
        return base

    def test_guard_accrues_only_on_unpaid_coded_invoices(self):
        rows = [
            self.row(invoice_no="FAKE-INV-PROF", tds_section="194J_PROF"),
            self.row(invoice_no="FAKE-INV-NONE", gross_amount="5000.00", taxable_amount="5000.00"),
            self.row(invoice_no="FAKE-INV-PAID", tds_section="194J_PROF", paid_date="2026-12-10"),
        ]
        result = tg.analyse(rows, self.AS_OF, self.RULES)
        self.assertEqual(set(result["accrued_by_section"]), {"194J_PROF"})
        self.assertEqual(Decimal(result["accrued_by_section"]["194J_PROF"]), Decimal(result["accrued_tds_estimate"]))
        self.assertEqual(result["unpaid_section_none_gross_inr"], "5000.00")
        self.assertIn("PAID", result["accrued_view"])
        self.assertIn("NONE", result["accrued_view"])

    def test_tracker_digest_carries_the_guard_tds_view_with_its_label(self):
        guard = tg.analyse([self.row(tds_section="194J_PROF")], self.AS_OF, self.RULES)
        rows = msme.read_csv(msme.FIXTURE_DIR / "msme_unpaid_2026-12.csv")
        out = self.root / "out"
        digest = msme.run_tracker(rows, date(2026, 12, 24), json.loads(msme.RULES_PATH.read_text(encoding="utf-8")), out,
                                  guard_payload=guard)
        view = digest["tds_accrual_view"]
        self.assertEqual(view["accrued_tds_estimate"], guard["accrued_tds_estimate"])
        self.assertIn("UNPAID", view["label"])
        self.assertEqual(view["accrued_by_section"], guard["accrued_by_section"])

    def test_tracker_without_guard_has_no_tds_view(self):
        digest = msme.run_tracker(msme.read_csv(msme.FIXTURE_DIR / "msme_unpaid_2026-12.csv"), date(2026, 12, 24),
                                  json.loads(msme.RULES_PATH.read_text(encoding="utf-8")), self.root / "out")
        self.assertNotIn("tds_accrual_view", digest)

    def test_packet_states_that_the_two_tds_views_do_not_add(self):
        out = self.root / "out"
        tds.run_period("2026-12", input_dir=tds.FIXTURE_DIR, output_dir=out, rules=tds.load_rules())
        text = (out / "tds-summary.md").read_text(encoding="utf-8")
        self.assertIn("Two TDS views", text)
        self.assertIn("do not add", text)
        self.assertIn("194J_PROF", text)
        self.assertIn("194J_FTS", text)
        self.assertIn("O2", text)
        self.assertIn("ca_verified:** `false`", text)


if __name__ == "__main__":
    unittest.main()
