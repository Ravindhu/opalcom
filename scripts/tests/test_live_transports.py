"""Gated live transports: Amazon SP-API fetch, Razorpay webhook receiver, Shiprocket AWB tracking.

No test opens a socket or calls a real service. Transports are injected fakes that return fake data (FAKE IDs,
FAKE tokens). Every live path is checked for its refusal gate first.
"""
import contextlib
import copy
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import approval_store as ast_  # noqa: E402
import owner_decisions as od  # noqa: E402
import razorpay_webhook_receiver as rzp  # noqa: E402
import shiprocket_awb_sync as sr  # noqa: E402
import sync_amazon_spapi as amz  # noqa: E402

RECON = SCRIPTS / "tests" / "fixtures" / "recon"
SHIPROCKET_FIXTURE = SCRIPTS / "tests" / "fixtures" / "shiprocket_awb_sample.json"
RZP_FIXTURE = RECON / "razorpay_webhooks_sample.json"
FAKE_SECRET = "FAKE_RAZORPAY_WEBHOOK_SECRET_FOR_TESTS"
FULL_AMAZON = {"AMAZON_SP_REFRESH_TOKEN": "FAKE_REFRESH", "AMAZON_SP_CLIENT_ID": "FAKE_CLIENT",
               "AMAZON_SP_CLIENT_SECRET": "FAKE_SECRET", "AMAZON_SP_MARKETPLACE_ID": "FAKE_MARKET"}


def capture(fn, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*args, **kwargs)
    return code, buf.getvalue()


def live_on():
    return mock.patch.dict(os.environ, {ast_.LIVE_ENV: "1"})


def live_off():
    env = {k: v for k, v in os.environ.items() if k != ast_.LIVE_ENV}
    return mock.patch.dict(os.environ, env, clear=True)


def no_network(*_a, **_k):
    raise AssertionError("a transport was called while a gate should have refused")


# ---------- Amazon SP-API live fetch ----------

def amazon_orders_payload():
    return {"payload": {"Orders": [
        {"AmazonOrderId": "FAKE-AMZ-0101", "OrderStatus": "Shipped", "PurchaseDate": "2026-12-20T10:00:00Z",
         "FulfillmentChannel": "AFN", "ShippingAddress": {"StateOrRegion": "Tamil Nadu"}},
        {"AmazonOrderId": "FAKE-AMZ-0102", "OrderStatus": "Canceled", "PurchaseDate": "2026-12-20T11:00:00Z",
         "FulfillmentChannel": "MFN", "ShippingAddress": {"StateOrRegion": "Kerala"}},
    ]}}


def amazon_items(order_id):
    if order_id == "FAKE-AMZ-0101":
        return {"payload": {"OrderItems": [{"SellerSKU": "FAKE-SKU-A", "QuantityOrdered": 1, "ItemPrice": {"Amount": "1499.00"}}]}}
    return {"payload": {"OrderItems": [{"SellerSKU": "FAKE-SKU-B", "QuantityOrdered": 1, "ItemPrice": {"Amount": "999.00"}}]}}


class FakeAmazon:
    def __init__(self, pages=None, fail_token=False):
        self.calls = []
        self.pages = pages
        self.fail_token = fail_token

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url))
        if url == amz.LWA_URL:
            if self.fail_token:
                raise amz.AmazonFetchError("HTTP 400 from /auth/o2/token")
            return {"access_token": "FAKE_ACCESS_TOKEN"}
        assert headers.get("x-amz-access-token") == "FAKE_ACCESS_TOKEN"
        if "/orderItems" in url:
            order_id = url.split("/orders/")[1].split("/orderItems")[0]
            return amazon_items(order_id)
        if self.pages is not None:
            return self.pages.pop(0)
        return amazon_orders_payload()


class AmazonLiveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self._tmp.name) / "staging"
        self.staging.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_live_refused_without_flag_before_any_call(self):
        with live_off():
            code, out = capture(amz.run, ["--live", "--staging-dir", str(self.staging)], env=dict(FULL_AMAZON), transport=no_network)
        self.assertEqual(code, 3)
        self.assertIn("OPALCOM_LIVE_ENABLED", out)

    def test_live_refused_on_placeholder_or_missing_credentials(self):
        env = dict(FULL_AMAZON, AMAZON_SP_CLIENT_SECRET="CHANGE_ME_SECRET")
        with live_on():
            code, out = capture(amz.run, ["--live", "--staging-dir", str(self.staging)], env=env, transport=no_network)
            self.assertEqual(code, 3)
            self.assertIn("AMAZON_SP_CLIENT_SECRET", out)
            self.assertNotIn("CHANGE_ME_SECRET", out)  # the value is never printed
            code, _ = capture(amz.run, ["--live", "--staging-dir", str(self.staging)],
                              env={k: v for k, v in FULL_AMAZON.items() if k != "AMAZON_SP_MARKETPLACE_ID"}, transport=no_network)
            self.assertEqual(code, 3)

    def test_live_fetch_stages_pending_and_second_run_is_nothing_new(self):
        fake = FakeAmazon()
        with live_on():
            code, out = capture(amz.run, ["--live", "--staging-dir", str(self.staging)], env=dict(FULL_AMAZON), transport=fake)
            self.assertEqual(code, 0)
            first = json.loads(out)
            self.assertEqual(first["source"], "live")
            self.assertEqual(first["orders_valid"], 1)  # the canceled order is skipped
            self.assertEqual(first["canceled_orders_skipped"], 1)
            proposal = json.loads(Path(first["proposal"]).read_text(encoding="utf-8"))
            self.assertEqual(proposal["status"], "PENDING")
            self.assertEqual(proposal["action_type"], "ORDER_IMPORT")
            self.assertEqual(proposal["payload"]["source"], "live")
            self.assertNotIn("FAKE_ACCESS_TOKEN", json.dumps(proposal))
            code, out = capture(amz.run, ["--live", "--staging-dir", str(self.staging)], env=dict(FULL_AMAZON), transport=FakeAmazon())
            second = json.loads(out)
            self.assertEqual(second["status"], "NOTHING_NEW")
            self.assertEqual(len(list(self.staging.glob("*.json"))), 1)

    def test_only_one_post_and_only_read_gets_after_token(self):
        fake = FakeAmazon()
        with live_on():
            capture(amz.run, ["--live", "--staging-dir", str(self.staging)], env=dict(FULL_AMAZON), transport=fake)
        posts = [c for c in fake.calls if c[0] == "POST"]
        self.assertEqual(posts, [("POST", amz.LWA_URL)])
        for method, url in fake.calls[1:]:
            self.assertEqual(method, "GET")
            self.assertTrue(url.startswith(amz.SP_BASE + "/orders/v0/orders"))

    def test_pagination_follows_next_token(self):
        page1 = {"payload": {"Orders": amazon_orders_payload()["payload"]["Orders"][:1], "NextToken": "FAKE-NEXT"}}
        page2 = {"payload": {"Orders": []}}
        fake = FakeAmazon(pages=[page1, page2])
        with live_on():
            code, out = capture(amz.run, ["--live", "--staging-dir", str(self.staging)], env=dict(FULL_AMAZON), transport=fake)
        self.assertEqual(code, 0)
        self.assertTrue(any("NextToken=FAKE-NEXT" in url for _, url in fake.calls))

    def test_failed_token_exchange_stages_nothing(self):
        with live_on():
            code, out = capture(amz.run, ["--live", "--staging-dir", str(self.staging)], env=dict(FULL_AMAZON),
                                transport=FakeAmazon(fail_token=True))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "FAILED")
        self.assertEqual(list(self.staging.glob("*.json")), [])
        self.assertNotIn("FAKE_REFRESH", out)


# ---------- Razorpay webhook receiver ----------

class RazorpayTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self._tmp.name)
        self.captured = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {
            "id": "pay_FAKEW0100", "settlement_id": "setl_FAKEW0100", "amount": 50000, "fee": 1000, "tax": 180,
            "amount_refunded": 0, "method": "upi", "created_at": 1796289600}}}}, separators=(",", ":")).encode()

    def tearDown(self):
        self._tmp.cleanup()

    def test_signature_valid_tampered_wrong_secret_and_missing(self):
        sig = rzp.signature_for(self.captured, FAKE_SECRET)
        self.assertTrue(rzp.verify_signature(self.captured, sig, FAKE_SECRET))
        self.assertTrue(rzp.verify_signature(self.captured, sig.upper(), FAKE_SECRET))  # hex case does not matter
        self.assertFalse(rzp.verify_signature(self.captured + b" ", sig, FAKE_SECRET))
        self.assertFalse(rzp.verify_signature(self.captured, sig, "FAKE_OTHER_SECRET"))
        self.assertFalse(rzp.verify_signature(self.captured, None, FAKE_SECRET))
        self.assertFalse(rzp.verify_signature(self.captured, sig, ""))

    def test_valid_delivery_stages_pending_and_redelivery_is_nothing_new(self):
        sig = rzp.signature_for(self.captured, FAKE_SECRET)
        code, result = rzp.handle_delivery(self.captured, sig, FAKE_SECRET, self.staging)
        self.assertEqual((code, result["status"], result["payments"]), (200, "PENDING", 1))
        record = json.loads((self.staging / result["proposal"]).read_text(encoding="utf-8"))
        self.assertEqual(record["action_type"], "RAZORPAY_EVENT_IMPORT")
        self.assertEqual(record["status"], "PENDING")
        self.assertEqual(record["payload"]["payments"][0]["amount_paise"], "50000")
        code, result = rzp.handle_delivery(self.captured, sig, FAKE_SECRET, self.staging)
        self.assertEqual((code, result["status"]), (200, "NOTHING_NEW"))

    def test_bad_signature_is_401_and_stages_nothing(self):
        code, result = rzp.handle_delivery(self.captured, "0" * 64, FAKE_SECRET, self.staging)
        self.assertEqual(code, 401)
        self.assertNotIn("0" * 64, json.dumps(result))
        self.assertEqual(list(self.staging.glob("*.json")), [])

    def test_order_paid_is_ignored_and_bad_json_is_400(self):
        paid = json.dumps({"event": "order.paid", "payload": {}}).encode()
        code, result = rzp.handle_delivery(paid, rzp.signature_for(paid, FAKE_SECRET), FAKE_SECRET, self.staging)
        self.assertEqual((code, result["status"]), (200, "IGNORED"))
        junk = b"{not json"
        code, result = rzp.handle_delivery(junk, rzp.signature_for(junk, FAKE_SECRET), FAKE_SECRET, self.staging)
        self.assertEqual(code, 400)

    def test_settlement_row_matches_reconciler_csv_headers(self):
        settle = json.dumps({"event": "settlement.processed", "payload": {"settlement": {"entity": {
            "id": "setl_FAKEW0100", "amount": 49000, "utr": "FAKEUTR-W0100001", "created_at": 1796390400}}}}).encode()
        code, result = rzp.handle_delivery(settle, rzp.signature_for(settle, FAKE_SECRET), FAKE_SECRET, self.staging)
        self.assertEqual(result["settlements"], 1)
        with (RECON / "razorpay_settlements_2026-12.csv").open(encoding="utf-8") as fh:
            self.assertEqual(next(csv.reader(fh)), rzp.SETTLEMENT_COLUMNS)
        with (RECON / "razorpay_payments_2026-12.csv").open(encoding="utf-8") as fh:
            self.assertEqual(next(csv.reader(fh)), rzp.PAYMENT_COLUMNS)

    def test_fixture_dry_run_rejects_the_tampered_delivery(self):
        code, out = capture(rzp.run, ["--staging-dir", str(self.staging), "--fixture", str(RZP_FIXTURE)], env={})
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(doc["secret_source"], "fixture")
        self.assertEqual(doc["rejected"], 1)
        self.assertEqual([r["status"] for r in doc["results"]], ["PENDING", "PENDING", "IGNORED", "REJECTED"])

    def test_live_gates_refuse(self):
        code, _ = capture(rzp.run, ["--live"], env={})
        self.assertEqual(code, 3)
        with live_off():
            code, out = capture(rzp.run, ["--serve-live"], env={"RAZORPAY_WEBHOOK_SECRET": "FAKE_LIVE_VALUE"})
        self.assertEqual(code, 3)
        self.assertIn("OPALCOM_LIVE_ENABLED", out)
        with live_on():
            code, out = capture(rzp.run, ["--serve-live"], env={"RAZORPAY_WEBHOOK_SECRET": "CHANGE_ME_SECRET"})
        self.assertEqual(code, 3)
        self.assertNotIn("CHANGE_ME_SECRET", out)
        with live_on():
            code, _ = capture(rzp.run, ["--serve-live"], env={})
        self.assertEqual(code, 3)


# ---------- Shiprocket AWB tracking ----------

def tracking(status_text):
    return {"tracking_data": {"track_status": 1, "shipment_track": [{"current_status": status_text}],
                              "shipment_track_activities": [{"activity": "FAKE activity"}]}}


class ShiprocketTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.staging = self.root / "staging"
        self.staging.mkdir()
        self.state = self.root / "state.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_status_text_classification(self):
        self.assertEqual(sr.classify("RTO Delivered"), "RTO")
        self.assertEqual(sr.classify("RTO Initiated"), "RTO")
        self.assertEqual(sr.classify("Undelivered - Customer not available"), "NDR")
        self.assertEqual(sr.classify("NDR Raised"), "NDR")
        self.assertEqual(sr.classify("Delivered"), "DELIVERED")
        self.assertEqual(sr.classify("Out for delivery"), "IN_TRANSIT")
        self.assertEqual(sr.classify(""), "IN_TRANSIT")

    def test_fixture_dry_run_routes_ndr_and_rto_as_pending_and_writes_no_state(self):
        code, out = capture(sr.run, ["--awbs", str(SHIPROCKET_FIXTURE), "--staging-dir", str(self.staging), "--state", str(self.state)], env={})
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(doc["source"], "fixture")
        self.assertEqual((doc["ndr_events"], doc["rto_events"]), (1, 1))
        self.assertFalse(self.state.exists())
        by_action = {}
        for path in self.staging.glob("*.json"):
            rec = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(rec["status"], "PENDING")
            by_action[rec["action_type"]] = rec["payload"]
        self.assertEqual(by_action["NDR_FOLLOWUP"]["downstream"], "whatsapp_support_engine")
        self.assertEqual(by_action["NDR_FOLLOWUP"]["events"][0]["event"], "NDR")
        self.assertNotIn("customer_phone", json.dumps(by_action["NDR_FOLLOWUP"]))  # no phone stored here
        self.assertEqual(by_action["RTO_TRACKING"]["downstream"], "rto_claims_prep")

    def test_live_gates_refuse_before_any_call(self):
        with live_off():
            code, _ = capture(sr.run, ["--live", "--awbs", str(SHIPROCKET_FIXTURE), "--staging-dir", str(self.staging)],
                              env={"SHIPROCKET_EMAIL": "FAKE_EMAIL", "SHIPROCKET_PASSWORD": "FAKE_PASS"}, transport=no_network)
        self.assertEqual(code, 3)
        with live_on():
            code, out = capture(sr.run, ["--live", "--awbs", str(SHIPROCKET_FIXTURE), "--staging-dir", str(self.staging)],
                                env={"SHIPROCKET_EMAIL": "your_email", "SHIPROCKET_PASSWORD": "FAKE_PASS"}, transport=no_network)
        self.assertEqual(code, 3)
        self.assertIn("SHIPROCKET_EMAIL", out)
        self.assertNotIn("FAKE_PASS", out)

    def fake_live(self, calls, state_fail=False):
        def transport(method, url, headers, body):
            calls.append((method, url))
            if url.endswith("/auth/login"):
                if state_fail:
                    raise sr.TrackingError("HTTP 401")
                return {"token": "FAKE_SR_TOKEN"}
            assert headers["Authorization"] == "Bearer FAKE_SR_TOKEN"
            awb = url.rsplit("/", 1)[1]
            fixture = json.loads(SHIPROCKET_FIXTURE.read_text(encoding="utf-8"))
            return fixture["responses"][awb]
        return transport

    def test_live_tracks_read_only_and_second_run_emits_nothing(self):
        calls = []
        env = {"SHIPROCKET_EMAIL": "FAKE_EMAIL", "SHIPROCKET_PASSWORD": "FAKE_PASS"}
        with live_on():
            code, out = capture(sr.run, ["--live", "--awbs", str(SHIPROCKET_FIXTURE), "--staging-dir", str(self.staging),
                                         "--state", str(self.state)], env=env, transport=self.fake_live(calls))
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["ndr_events"], 1)
            self.assertTrue(self.state.exists())
            code, out = capture(sr.run, ["--live", "--awbs", str(SHIPROCKET_FIXTURE), "--staging-dir", str(self.staging),
                                         "--state", str(self.state)], env=env, transport=self.fake_live([]))
        second = json.loads(out)
        self.assertEqual((second["ndr_events"], second["rto_events"]), (0, 0))
        self.assertEqual(second["status"], "NOTHING_NEW")
        self.assertEqual(len(list(self.staging.glob("*.json"))), 2)
        posts = [c for c in calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0][1].endswith("/auth/login"))
        for method, url in calls:
            if method == "GET":
                self.assertIn("/courier/track/awb/", url)
        self.assertFalse(any("orders" in url or "booking" in url or "cancel" in url for _, url in calls))

    def test_login_failure_stages_nothing_and_leaves_state_unchanged(self):
        env = {"SHIPROCKET_EMAIL": "FAKE_EMAIL", "SHIPROCKET_PASSWORD": "FAKE_PASS"}
        with live_on():
            code, out = capture(sr.run, ["--live", "--awbs", str(SHIPROCKET_FIXTURE), "--staging-dir", str(self.staging),
                                         "--state", str(self.state)], env=env, transport=self.fake_live([], state_fail=True))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "FAILED")
        self.assertEqual(list(self.staging.glob("*.json")), [])
        self.assertFalse(self.state.exists())
        self.assertNotIn("FAKE_PASS", out)

    def test_malformed_awb_is_rejected_not_called(self):
        awbs = self.root / "awbs.json"
        awbs.write_text(json.dumps({"active": [{"awb": "../../etc", "order_id": "SO-FAKE-9", "channel": "WEBSHOP"}]}), encoding="utf-8")
        rows, rejected = sr.load_awbs(awbs)
        self.assertEqual(rows, [])
        self.assertEqual(rejected, ["../../etc"])


# ---------- Owner confirmations ----------

class OwnerConfirmationTests(unittest.TestCase):
    def test_confirmations_are_valid_as_committed(self):
        self.assertEqual(od.validate(od.load()), [])

    def test_unconfirmed_d10_or_changed_tolerance_is_reported(self):
        base = od.load()
        bad = copy.deepcopy(base)
        bad["confirmations"]["D10_48h_digest_trigger"]["value"] = False
        self.assertTrue(any("D10_48h" in p for p in od.validate(bad)))
        bad = copy.deepcopy(base)
        bad["confirmations"]["utr_tolerance_policy"]["razorpay_inr"] = "1.00"
        self.assertTrue(any("razorpay_inr" in p for p in od.validate(bad)))


if __name__ == "__main__":
    unittest.main()
