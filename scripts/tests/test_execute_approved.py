"""execute_approved: dual-gate live protection, dry-run safety, idempotency and per-handler guards (fake ERP and Shiprocket)."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import approval_store as aps  # noqa: E402
import execute_approved as ea  # noqa: E402
from approval_store import APPROVED, decide, load_record, stage_pending  # noqa: E402


class FakeErp:
    def __init__(self, item_lock="0", lcv_exists=True, invoice_matches=None, item_exists=True):
        self.item_lock, self.lcv_exists, self.item_exists = item_lock, lcv_exists, item_exists
        self.invoice_matches = invoice_matches if invoice_matches is not None else [{"name": "SINV-0001"}]
        self.saves = []

    def get_doc(self, doctype, name):
        if doctype == "Item" and self.item_exists:
            return {"name": name, "custom_campaign_deal_lock": self.item_lock}
        return None

    def get_list(self, doctype, filters=None, fields=None, limit=100):
        return self.invoice_matches if doctype == "Sales Invoice" else []

    def doctype_exists(self, doctype):
        return self.lcv_exists if doctype == "Landed Cost Voucher" else True

    def save_doc(self, doctype, doc):
        self.saves.append((doctype, dict(doc)))
        return {"name": doc.get("name") or f"{doctype.upper()}-NEW", "docstatus": 0}


def by_file(out, name):
    return next(r for r in out["results"] if r["file"] == name)


def no_erp():
    raise AssertionError("ERP must not be touched in this scenario")


def ad_payload(proposed="879.00", lock="0", mrp="999.00", action="BUYBOX_NUDGE"):
    proposals = [{"action": action, "current": "899.00", "proposed": proposed if action == "BUYBOX_NUDGE" else None,
                  "reason": "x"}]
    if action != "BUYBOX_NUDGE":
        proposals = [{"action": action, "current": None, "proposed": None, "reason": "stock cover"}]
    return {"results": [{"sku_code": "KT-02", "channel_type": "MARKETPLACE", "status": "EVALUATED", "floor_pct": "25.0",
                         "ad_decision": "HOLD", "proposals": proposals,
                         "pricing": {"price_inc_gst": "899.00", "unit_variable_cost_inr": "400.00", "fee_pct": "20",
                                     "gst_pct": "18", "mrp_inr": mrp, "campaign_deal_lock": lock}}]}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.staging = self.tmp / "staging"
        self.staging.mkdir()
        self.audit = self.tmp / "audit.jsonl"
        self._audit_patch = mock.patch.object(aps, "AUDIT_PATH", self.audit)
        self._audit_patch.start()
        self.bookings = self.tmp / "bookings.json"
        self.details = self.tmp / "details"
        self.details.mkdir()

    def tearDown(self):
        self._audit_patch.stop()
        self._tmp.cleanup()

    def approved(self, filename, action_type, payload):
        path = stage_pending(self.staging, filename, action_type, payload)
        decide(path, APPROVED, actor_id="1", audit_path=self.audit)
        return path

    def run_all(self, live, erp=None, transport=None, env=None):
        return ea.execute_all(self.staging, live=live, env=env or {}, sr_transport=transport or (lambda *a: None),
                              sr_ids={"bluedart": 11}, bookings_path=self.bookings, details_dir=self.details,
                              price_list="Standard Selling", erp_factory=(lambda: erp) if erp else no_erp)

    def sha(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()


class DryRunTests(Base):
    def test_dry_run_plans_and_changes_nothing(self):
        path = self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload())
        before = self.sha(path)
        out = self.run_all(live=False)  # no_erp would fail the test if the ERP were called
        self.assertEqual(out["mode"], "dry-run")
        self.assertEqual(out["results"][0]["outcome"], "PLANNED")
        self.assertEqual(self.sha(path), before)
        self.assertIsNone(load_record(path).get("executed_at"))

    def test_pending_records_are_not_executed(self):
        stage_pending(self.staging, "ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload())
        out = self.run_all(live=True, erp=FakeErp())
        self.assertEqual(out["results"][0]["outcome"], "SKIPPED_NOT_APPROVED")


class LiveAdTests(Base):
    def test_live_sets_item_price_and_marks_executed_with_receipt(self):
        erp = FakeErp()
        path = self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload())
        out = self.run_all(live=True, erp=erp)
        rec = load_record(path)
        self.assertEqual(rec["status"], "EXECUTED")
        self.assertTrue(rec["executed_at"])
        item_price = [d for t, d in erp.saves if t == "Item Price"][0]
        self.assertEqual(item_price["price_list_rate"], "879.00")
        self.assertEqual(rec["execution"]["actions"][0]["name"], "ITEM PRICE-NEW")
        self.assertEqual(out["counts"], {"EXECUTED": 1})

    def test_second_live_run_never_repeats_execution(self):
        erp = FakeErp()
        self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload())
        self.run_all(live=True, erp=erp)
        saves_after_first = len(erp.saves)
        out = self.run_all(live=True, erp=erp)
        self.assertEqual(out["results"][0]["outcome"], "SKIPPED_ALREADY_EXECUTED")
        self.assertEqual(len(erp.saves), saves_after_first)

    def test_below_floor_refused_and_nothing_saved(self):
        erp = FakeErp()
        self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload(proposed="800.00"))
        out = self.run_all(live=True, erp=erp)
        self.assertEqual([d for t, d in erp.saves if t == "Item Price"], [])
        self.assertEqual(out["results"][0]["outcome"], "FAILED")
        self.assertIn("below the margin floor", out["results"][0]["actions"][0]["detail"])

    def test_above_mrp_refused(self):
        erp = FakeErp()
        self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload(proposed="1100.00", mrp="999.00"))
        out = self.run_all(live=True, erp=erp)
        self.assertIn("above MRP", out["results"][0]["actions"][0]["detail"])
        self.assertEqual([d for t, d in erp.saves if t == "Item Price"], [])

    def test_deal_lock_in_snapshot_refused(self):
        erp = FakeErp()
        self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload(lock="1"))
        out = self.run_all(live=True, erp=erp)
        self.assertIn("deal lock", out["results"][0]["actions"][0]["detail"])
        self.assertEqual([d for t, d in erp.saves if t == "Item Price"], [])

    def test_live_erp_deal_lock_refused_even_if_snapshot_is_clear(self):
        erp = FakeErp(item_lock="1")
        self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload())
        out = self.run_all(live=True, erp=erp)
        self.assertIn("live ERP deal lock", out["results"][0]["actions"][0]["detail"])
        self.assertEqual([d for t, d in erp.saves if t == "Item Price"], [])

    def test_manual_ad_actions_are_reported_not_automated(self):
        erp = FakeErp()
        self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload(action="PAUSE"))
        out = self.run_all(live=True, erp=erp)
        self.assertEqual(out["results"][0]["actions"][0]["outcome"], "MANUAL")
        self.assertEqual(out["results"][0]["outcome"], "EXECUTED")
        self.assertEqual(erp.saves, [])

    def test_feed_payload_is_logged_never_sent(self):
        self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload())
        self.run_all(live=True, erp=FakeErp())
        feed = json.loads((self.staging / "marketplace_feed_ad_margin_proposals_20261222.json").read_text(encoding="utf-8"))
        self.assertFalse(feed["sent"])
        self.assertEqual(feed["rows"][0]["price_inc_gst"], "879.00")


class ErpDraftTests(Base):
    def test_landed_cost_voucher_draft_created_when_doctype_exists(self):
        erp = FakeErp()
        path = self.staging / "import_costing_SHP-1.json"
        path.write_text(json.dumps({"status": "PENDING", "shipment_id": "SHP-1", "totals": {"true_landed_inr": "1000.00"}}), encoding="utf-8")
        decide(path, APPROVED, actor_id="1", audit_path=self.audit)
        out = self.run_all(live=True, erp=erp)
        lcv = [d for t, d in erp.saves if t == "Landed Cost Voucher"][0]
        self.assertIn("DRAFT", lcv["remarks"])
        self.assertIn("1000.00", lcv["remarks"])
        self.assertEqual(out["results"][0]["outcome"], "EXECUTED")

    def test_missing_doctype_fails_without_creating(self):
        erp = FakeErp(lcv_exists=False)
        path = self.staging / "import_costing_SHP-2.json"
        path.write_text(json.dumps({"status": "PENDING", "shipment_id": "SHP-2", "totals": {}}), encoding="utf-8")
        decide(path, APPROVED, actor_id="1", audit_path=self.audit)
        out = self.run_all(live=True, erp=erp)
        self.assertEqual(erp.saves, [])
        self.assertEqual(out["results"][0]["outcome"], "FAILED")

    def test_export_metadata_becomes_comment_and_never_edits_invoice(self):
        erp = FakeErp()
        path = self.staging / "export_doc_parsed_SB-1.json"
        path.write_text(json.dumps({"status": "PENDING", "erp_update_payload": {
            "doctype": "Sales Invoice", "match": {"custom_shipping_bill_no": "SB-1"},
            "values": {"custom_shipping_bill_no": "SB-1", "custom_port_code": "INMAA1"}}}), encoding="utf-8")
        decide(path, APPROVED, actor_id="1", audit_path=self.audit)
        self.run_all(live=True, erp=erp)
        kinds = [t for t, _ in erp.saves]
        self.assertEqual(kinds, ["Comment"])
        comment = erp.saves[0][1]
        self.assertEqual(comment["reference_name"], "SINV-0001")
        self.assertIn("not filed", comment["content"])

    def test_ambiguous_invoice_match_refused(self):
        erp = FakeErp(invoice_matches=[{"name": "A"}, {"name": "B"}])
        path = self.staging / "export_doc_parsed_SB-2.json"
        path.write_text(json.dumps({"status": "PENDING", "erp_update_payload": {
            "match": {"custom_shipping_bill_no": "SB-2"}, "values": {"custom_port_code": "INMAA1"}}}), encoding="utf-8")
        decide(path, APPROVED, actor_id="1", audit_path=self.audit)
        out = self.run_all(live=True, erp=erp)
        self.assertEqual(erp.saves, [])
        self.assertEqual(out["results"][0]["outcome"], "FAILED")


class QuoteBookingTests(Base):
    def setUpBooking(self, so="SO-2001", courier="bluedart"):
        stage_pending(self.staging, f"awb_booking_20261222_{so}.json", "shiprocket_awb_booking", {
            "so_no": so, "courier": courier, "firewall_decision": "CLEAR_FOR_AWB", "payment": "PREPAID"})
        (self.details / f"{so}.json").write_text(json.dumps({"order_id": so, "billing_customer_name": "FAKE TEST"}), encoding="utf-8")

    def quote(self, so="SO-2001", winner="bluedart"):
        path = self.staging / "courier_quotes_20261222.json"
        data = {"report_type": "courier_quote", "status": "PENDING", "approved_by": None,
                "input": {"so_no": so, "zone": "rest_of_india"}, "recommended": winner, "ranking": []}
        path.write_text(json.dumps(data), encoding="utf-8")
        decide(path, APPROVED, actor_id="1", audit_path=self.audit)
        return path

    def fake_transport(self, calls, timeout_on_order=False):
        def transport(method, url, body, token):
            calls.append((method, url.rsplit("/", 2)[-2:]))
            if url.endswith("/auth/login"):
                return {"token": "t-fake"}
            if url.endswith("/orders/create/adhoc"):
                if timeout_on_order:
                    raise TimeoutError
                return {"shipment_id": 5}
            if url.endswith("/courier/assign/awb"):
                return {"response": {"data": {"awb_code": "AWB123"}}}
            raise AssertionError(url)
        return transport

    def env(self):
        return {"SHIPROCKET_EMAIL": "fake.user@example.invalid", "SHIPROCKET_PASSWORD": "fake-pass-value"}

    def test_approved_quote_books_the_matching_courier(self):
        self.setUpBooking()
        path = self.quote()
        calls = []
        out = self.run_all(live=True, transport=self.fake_transport(calls), env=self.env())
        rec = load_record(path)
        self.assertEqual(rec["status"], "EXECUTED")
        self.assertEqual(rec["execution"]["actions"][0]["awb"], "AWB123")
        self.assertEqual(len(calls), 3)  # login, order, assign
        self.assertEqual(by_file(out, "courier_quotes_20261222.json")["outcome"], "EXECUTED")
        self.assertEqual(by_file(out, "awb_booking_20261222_SO-2001.json")["outcome"], "SKIPPED_NOT_APPROVED")

    def test_quote_is_not_booked_twice(self):
        self.setUpBooking()
        self.quote()
        calls = []
        self.run_all(live=True, transport=self.fake_transport(calls), env=self.env())
        n = len(calls)
        self.run_all(live=True, transport=self.fake_transport(calls), env=self.env())
        self.assertEqual(len(calls), n)

    def test_quote_without_so_no_refused(self):
        path = self.staging / "courier_quotes_20261222.json"
        path.write_text(json.dumps({"report_type": "courier_quote", "status": "PENDING", "input": {}, "recommended": "bluedart"}), encoding="utf-8")
        decide(path, APPROVED, actor_id="1", audit_path=self.audit)
        out = self.run_all(live=True, transport=self.fake_transport([]), env=self.env())
        self.assertEqual(out["results"][0]["outcome"], "FAILED")
        self.assertIn("so_no", out["results"][0]["actions"][0]["detail"])

    def test_no_matching_booking_for_winning_courier_refused(self):
        self.setUpBooking(courier="xpressbees")
        self.quote(winner="bluedart")
        out = self.run_all(live=True, transport=self.fake_transport([]), env=self.env())
        self.assertIn("no staged booking", by_file(out, "courier_quotes_20261222.json")["actions"][0]["detail"])

    def test_timeout_after_order_is_unknown_and_never_retried(self):
        self.setUpBooking()
        path = self.quote()
        self.run_all(live=True, transport=self.fake_transport([], timeout_on_order=True), env=self.env())
        self.assertEqual(load_record(path)["status"], "UNKNOWN")
        calls = []
        out = self.run_all(live=True, transport=self.fake_transport(calls), env=self.env())
        self.assertEqual(calls, [])
        self.assertEqual(by_file(out, "courier_quotes_20261222.json")["outcome"], "SKIPPED_ALREADY_EXECUTED")


class GateTests(Base):
    def test_live_without_env_is_refused(self):
        self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload())
        env = {k: v for k, v in os.environ.items() if k != "OPALCOM_LIVE_ENABLED"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(ea, "load_env", return_value=0), \
                contextlib.redirect_stdout(io.StringIO()):
            code = ea.run(["--live", "--staging-dir", str(self.staging), "--bookings", str(self.bookings),
                           "--details-dir", str(self.details)])
        self.assertEqual(code, ea.EXIT_REFUSED)
        self.assertEqual(load_record(next(self.staging.glob("*.json")))["status"], "APPROVED")

    def test_env_without_flag_stays_dry_run(self):
        self.approved("ad_margin_proposals_20261222.json", "ad_margin_proposals", ad_payload())
        with mock.patch.dict(os.environ, {"OPALCOM_LIVE_ENABLED": "1"}), mock.patch.object(ea, "load_env", return_value=0), \
                mock.patch.object(ea, "ErpClient") as client, contextlib.redirect_stdout(io.StringIO()):
            code = ea.run(["--staging-dir", str(self.staging), "--bookings", str(self.bookings), "--details-dir", str(self.details)])
        self.assertEqual(code, ea.EXIT_OK)
        client.assert_not_called()
        self.assertEqual(load_record(next(self.staging.glob("*.json")))["status"], "APPROVED")

    def test_live_and_dry_run_together_refused(self):
        with mock.patch.object(ea, "load_env", return_value=0), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ea.run(["--live", "--dry-run", "--staging-dir", str(self.staging)]), ea.EXIT_REFUSED)


if __name__ == "__main__":
    unittest.main()
