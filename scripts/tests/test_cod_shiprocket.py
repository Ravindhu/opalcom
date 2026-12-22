import json
import os
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import cod_firewall as cf  # noqa: E402
import sync_shiprocket as sr  # noqa: E402
from approval_store import APPROVED, stage_pending, decide, load_record  # noqa: E402
from config_util import load_automation_rules  # noqa: E402
from courier_rate_analyzer import load_card, RATE_CARD  # noqa: E402

CARD, _ = load_card(RATE_CARD)
RULES = load_automation_rules()


def order(**kw):
    base = {"so_no": "SO-T", "payment": "COD", "order_value_inr": "2600", "state": "AS", "confirmation_status": "NONE"}
    base.update(kw)
    return base


class FirewallTests(unittest.TestCase):
    def test_prepaid_always_clears(self):
        self.assertEqual(cf.decide(order(payment="PREPAID"), CARD, RULES)["decision"], "CLEAR_FOR_AWB")

    def test_low_value_cod_clears(self):
        self.assertTrue(cf.decide(order(order_value_inr="899", state="TN"), CARD, RULES)["clear_for_awb"])

    def test_high_risk_cod_holds_until_confirmed(self):
        self.assertEqual(cf.decide(order(), CARD, RULES)["decision"], "HOLD_FOR_WHATSAPP_CONFIRM")
        self.assertEqual(cf.decide(order(confirmation_status="CONFIRMED"), CARD, RULES)["decision"], "CLEAR_FOR_AWB")
        self.assertEqual(cf.decide(order(confirmation_status="DECLINED"), CARD, RULES)["decision"], "OFFER_UPI_PREPAID_DISCOUNT")

    def test_missing_or_unknown_inputs_fail_closed(self):
        cases = [order(state="ZZ"), order(order_value_inr=""), order(confirmation_status="MAYBE"), order(payment="CHEQUE")]
        for case in cases:
            with self.subTest(case=case):
                result = cf.decide(case, CARD, RULES)
                self.assertFalse(result["clear_for_awb"])

    def test_decision_stores_no_personal_fields(self):
        result = cf.decide(order(phone="9999999999", address="x"), CARD, RULES)
        self.assertNotIn("phone", json.dumps(result))
        self.assertNotIn("address", json.dumps(result))

    def test_zone_rto_is_mean_across_couriers(self):
        rto = cf.zone_rto_pct(CARD, "ne_jk")
        self.assertGreater(rto, Decimal(10))

    def test_send_refuses_placeholders_and_unapproved(self):
        with self.assertRaises(cf.CodError):
            cf.send_confirmations([], env={"WHATSAPP_CLOUD_TOKEN": "CHANGE_ME", "WHATSAPP_PHONE_ID": "1"})

    def test_send_only_sends_approved_hold_requests(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        held = stage_pending(d, "cod_decision_1_SO-A.json", "cod", {"so_no": "SO-A", "decision": "HOLD_FOR_WHATSAPP_CONFIRM"})
        pending = stage_pending(d, "cod_decision_1_SO-B.json", "cod", {"so_no": "SO-B", "decision": "HOLD_FOR_WHATSAPP_CONFIRM"})
        decide(held, "APPROVED", actor_id="1", audit_path=d / "audit.jsonl")
        sent = []
        out = cf.send_confirmations([held, pending], env={"WHATSAPP_CLOUD_TOKEN": "tok", "WHATSAPP_PHONE_ID": "123"},
                                    transport=lambda body: sent.append(body))
        self.assertEqual(out["sent"], ["cod_decision_1_SO-A.json"])
        self.assertEqual(out["refused"][0]["file"], "cod_decision_1_SO-B.json")
        self.assertEqual(len(sent), 1)


FAKE_ENV = {"SHIPROCKET_EMAIL": "fake.user@example.invalid", "SHIPROCKET_PASSWORD": "fake-pass-not-real"}


class ShiprocketTests(unittest.TestCase):
    IDS = {"dtdc": 11, "shadowfax": 22, "delhivery": 33, "bluedart": 44, "xpressbees": 55}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.bookings = self.d / "bookings.json"
        self.details = self.d / "details"
        self.details.mkdir()
        (self.details / "SO-2002.json").write_text(json.dumps({"order_id": "SO-2002"}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def approved_file(self, so="SO-2002", courier="shadowfax"):
        p = stage_pending(self.d, f"awb_booking_{so}.json", "shiprocket_awb_booking",
                          {"so_no": so, "courier": courier, "mock": False})
        decide(p, APPROVED, actor_id="1", audit_path=self.d / "audit.jsonl")
        return p

    def ok_transport(self, method, url, body, token):
        if url.endswith("/auth/login"):
            return {"token": "t"}
        if url.endswith("/orders/create/adhoc"):
            return {"shipment_id": 9001}
        if url.endswith("/courier/assign/awb"):
            return {"response": {"data": {"awb_code": "AWB123456"}}}
        raise AssertionError(url)

    def test_stage_blocks_cod_firewall_and_skips_non_webshop(self):
        results = [sr.stage_booking(o, CARD, RULES, {}, dry_run=True, stamp="20260822", staging_dir=self.d)
                   for o in sr.read_orders(sr.FIXTURE)]
        outcomes = {r["so_no"]: r["outcome"] for r in results}
        self.assertEqual(outcomes["SO-2003"], "BLOCKED_COD_FIREWALL")
        self.assertEqual(outcomes["SO-9001"], "SKIPPED_NOT_WEBSHOP")
        self.assertEqual(outcomes["SO-2001"], "STAGED")

    def test_staged_booking_is_pending_mock_and_has_no_pii(self):
        res = sr.stage_booking(sr.read_orders(sr.FIXTURE)[0], CARD, RULES, {}, dry_run=True, stamp="20260822", staging_dir=self.d)
        record = load_record(Path(res["file"]))
        self.assertEqual(record["status"], "PENDING")
        self.assertTrue(record["payload"]["mock"])
        self.assertTrue(record["payload"]["mock_response"]["awb"].startswith("MOCK-"))
        text = json.dumps(record)
        for field in ("name", "phone", "address"):
            self.assertNotIn(field, record["payload"])

    def test_duplicate_ledger_entry_blocks_staging(self):
        res = sr.stage_booking(sr.read_orders(sr.FIXTURE)[0], CARD, RULES,
                               {"SO-2001": {"status": "BOOKED"}}, dry_run=True, stamp="20260822", staging_dir=self.d)
        self.assertEqual(res["outcome"], "SKIPPED_DUPLICATE")

    def test_book_refuses_placeholder_credentials(self):
        p = self.approved_file()
        with self.assertRaises(sr.BookingError):
            sr.book_approved(p, env={"SHIPROCKET_EMAIL": "CHANGE_ME", "SHIPROCKET_PASSWORD": "x"}, transport=self.ok_transport,
                             ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)

    def test_book_refuses_unapproved_record(self):
        p = stage_pending(self.d, "awb_booking_SO-2002.json", "shiprocket_awb_booking", {"so_no": "SO-2002", "courier": "shadowfax"})
        out = sr.book_approved(p, env=FAKE_ENV, transport=self.ok_transport, ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual(out["outcome"], "REFUSED")

    def test_book_refuses_courier_without_id(self):
        p = self.approved_file(courier="delhivery")
        out = sr.book_approved(p, env=FAKE_ENV, transport=self.ok_transport, ids={"delhivery": None},
                               bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual(out["outcome"], "REFUSED")
        self.assertIn("fail closed", out["reason"])

    def test_book_refuses_missing_ship_to_details(self):
        p = self.approved_file(so="SO-NODETAILS")
        out = sr.book_approved(p, env=FAKE_ENV, transport=self.ok_transport, ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual(out["outcome"], "REFUSED")

    def test_successful_booking_records_awb_and_blocks_repeat(self):
        p = self.approved_file()
        out = sr.book_approved(p, env=FAKE_ENV, transport=self.ok_transport, ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual((out["outcome"], out["awb"]), ("BOOKED", "AWB123456"))
        again = sr.book_approved(p, env=FAKE_ENV, transport=self.ok_transport, ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual(again["outcome"], "SKIPPED_DUPLICATE")

    def test_timeout_is_unknown_never_retried(self):
        p = self.approved_file()

        def slow(method, url, body, token):
            if url.endswith("/orders/create/adhoc"):
                raise TimeoutError
            return self.ok_transport(method, url, body, token)

        out = sr.book_approved(p, env=FAKE_ENV, transport=slow, ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual(out["outcome"], "UNKNOWN")
        again = sr.book_approved(p, env=FAKE_ENV, transport=self.ok_transport, ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual(again["outcome"], "SKIPPED_DUPLICATE")

    def test_assign_failure_after_order_creation_is_unknown(self):
        p = self.approved_file()

        def bad_assign(method, url, body, token):
            if url.endswith("/courier/assign/awb"):
                return {"response": {}}  # missing awb_code
            return self.ok_transport(method, url, body, token)

        out = sr.book_approved(p, env=FAKE_ENV, transport=bad_assign, ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual(out["outcome"], "UNKNOWN")
        self.assertEqual(json.loads(self.bookings.read_text(encoding="utf-8"))["SO-2002"]["shipment_id"], 9001)

    def test_network_error_before_order_is_failed_and_retryable(self):
        p = self.approved_file()

        def down(method, url, body, token):
            raise OSError("no route")

        out = sr.book_approved(p, env=FAKE_ENV, transport=down, ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual(out["outcome"], "FAILED")
        out2 = sr.book_approved(p, env=FAKE_ENV, transport=self.ok_transport, ids=self.IDS, bookings_path=self.bookings, details_dir=self.details)
        self.assertEqual(out2["outcome"], "BOOKED")

    def test_cli_book_refused_without_live_and_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            code = sr.run(["--mode", "book", "--live", "--bookings", str(self.bookings)])
        self.assertEqual(code, 3)

    def test_cli_book_refused_with_dry_run(self):
        self.assertEqual(sr.run(["--mode", "book", "--dry-run", "--bookings", str(self.bookings)]), 3)


if __name__ == "__main__":
    unittest.main()
