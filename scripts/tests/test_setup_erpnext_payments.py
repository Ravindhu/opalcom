"""Dry-run and gated-apply tests for the ERPNext payments and webshop provisioner.

No network. ERP calls go to an in-memory fake site that records every request. Covers: the dry-run plan (no ERP calls, no
secret value), INR ledger payloads, Razorpay and Cash on Delivery gateway mapping, the mode of payment, webshop settings, the
apply gates (flag, OPALCOM_LIVE_ENABLED, ERP credentials, Razorpay secret from the environment, company placeholders,
missing DocTypes), idempotent create-if-missing, the secret appearing only in the Razorpay Settings request body, and
the absence of hardcoded secrets.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import setup_erpnext_payments as setup  # noqa: E402
from erpnext_client import ErpClient  # noqa: E402

CFG = setup.load_config()
ALL_DOCTYPES = {"Account", "Payment Gateway", "Payment Gateway Account", "Mode of Payment", "Razorpay Settings",
                "Webshop Settings"}
SECRET = "fixture-rzp-secret-value"
GOOD_ENV = {
    "ERP_BASE_URL": "https://erp.cdn.fixture-only.test",
    "ERP_API_KEY": "fixture-erp-key",
    "ERP_API_SECRET": "fixture-erp-secret",
    "COMPANY_IMPORTER_NAME": "Fixture Traders Private Limited",
    "ERP_COMPANY_ABBR": "FTPL",
    "RAZORPAY_KEY_ID": "fixture-rzp-id",
    "RAZORPAY_KEY_SECRET": SECRET,
    "OPALCOM_LIVE_ENABLED": "1",
}


class FakeSite:
    """In-memory ERPNext. Records every request as (method, path, body)."""

    def __init__(self, doctypes=None, docs=None):
        self.doctypes = set(ALL_DOCTYPES if doctypes is None else doctypes)
        self.docs: dict[tuple[str, str], dict] = dict(docs or {})
        self.singles: dict[str, dict] = {}
        self.calls: list[tuple[str, str, bytes | None]] = []

    def __call__(self, method, url, headers, body):
        parsed = urllib.parse.urlparse(url)
        path = urllib.parse.unquote(parsed.path)
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith("/api/resource/DocType/"):
            name = path.rsplit("/", 1)[1]
            return (200, b'{"data": {}}') if name in self.doctypes else (404, b"{}")
        if method == "GET" and path.startswith("/api/resource/"):
            dt, name = path[len("/api/resource/"):].split("/", 1)
            doc = self.docs.get((dt, name))
            return (200, json.dumps({"data": doc}).encode()) if doc else (404, b"{}")
        if method == "POST" and path.startswith("/api/resource/"):
            dt = path[len("/api/resource/"):]
            payload = json.loads(body.decode())
            self.docs[(dt, payload["name"])] = payload
            return 200, json.dumps({"data": payload}).encode()
        if method == "POST" and path == "/api/method/frappe.client.set_value":
            payload = json.loads(body.decode())
            self.singles.setdefault(payload["doctype"], {}).update(payload["fieldname"])
            return 200, b'{"message": {}}'
        return 404, b"{}"

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


def client_for(site: FakeSite) -> ErpClient:
    return ErpClient(GOOD_ENV["ERP_BASE_URL"], GOOD_ENV["ERP_API_KEY"], GOOD_ENV["ERP_API_SECRET"], transport=site)


def run_quiet(argv, env, client=None):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = setup.run(argv, env=dict(env), client=client)
    return code, buf.getvalue()


def find_step(steps, doctype, name):
    return next(s for s in steps if s["doctype"] == doctype and s["name"] == name)


def dry_plan(env=None):
    _, out = run_quiet(["--dry-run"], env or GOOD_ENV)
    return json.loads(out)


class DryRunTests(unittest.TestCase):
    def test_dry_run_is_the_default_and_makes_no_erp_calls(self):
        site = FakeSite()
        code, out = run_quiet([], GOOD_ENV, client=client_for(site))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["erp_calls"], 0)
        self.assertEqual(site.calls, [])

    def test_plan_lists_three_ledgers_two_gateways_mode_and_two_singles(self):
        plan = dry_plan()
        self.assertEqual(plan["erp_calls"], 0)
        doctypes = [s["doctype"] for s in plan["steps"]]
        self.assertEqual(doctypes.count("Account"), 3)
        self.assertEqual(doctypes.count("Payment Gateway"), 2)
        self.assertEqual(doctypes.count("Payment Gateway Account"), 2)
        self.assertEqual(doctypes.count("Mode of Payment"), 1)
        self.assertIn("Razorpay Settings", doctypes)
        self.assertIn("Webshop Settings", doctypes)

    def test_dry_run_never_prints_the_razorpay_secret_value(self):
        out = run_quiet(["--dry-run"], GOOD_ENV)[1]
        self.assertNotIn(SECRET, out)
        self.assertNotIn("fixture-rzp-id", out)
        self.assertEqual(json.loads(out)["secrets"], {"RAZORPAY_KEY_ID": "set", "RAZORPAY_KEY_SECRET": "set"})

    def test_bench_helper_is_in_the_plan_as_text_only(self):
        plan = dry_plan()
        self.assertEqual(plan["bench_helper_if_payments_app_missing"],
                         "bench get-app payments && bench install-app payments")


class LedgerAndMappingTests(unittest.TestCase):
    def setUp(self):
        self.steps = dry_plan()["steps"]

    def test_ledgers_are_inr_and_parented_under_the_right_groups(self):
        razorpay = find_step(self.steps, "Account", "Razorpay Clearing Account - FTPL")["payload"]
        self.assertEqual(razorpay["account_currency"], "INR")
        self.assertEqual(razorpay["parent_account"], "Bank Accounts - FTPL")
        self.assertEqual(razorpay["account_type"], "Bank")
        cod = find_step(self.steps, "Account", "COD Courier Remittance Clearing - FTPL")["payload"]
        self.assertEqual(cod["parent_account"], "Accounts Receivable - FTPL")
        self.assertNotIn("account_type", cod)  # no Receivable type, which would force a party
        charges = find_step(self.steps, "Account", "Payment Gateway Charges - FTPL")["payload"]
        self.assertEqual((charges["parent_account"], charges["root_type"]), ("Indirect Expenses - FTPL", "Expense"))

    def test_razorpay_gateway_account_maps_to_the_razorpay_clearing_ledger(self):
        pga = find_step(self.steps, "Payment Gateway Account", "Razorpay - INR")["payload"]
        self.assertEqual(pga["payment_gateway"], "Razorpay")
        self.assertEqual(pga["payment_account"], "Razorpay Clearing Account - FTPL")
        self.assertEqual(pga["currency"], "INR")
        self.assertEqual(pga["is_default"], 1)

    def test_cod_gateway_account_maps_to_the_cod_clearing_ledger(self):
        pga = find_step(self.steps, "Payment Gateway Account", "Cash on Delivery - INR")["payload"]
        self.assertEqual(pga["payment_gateway"], "Cash on Delivery")
        self.assertEqual(pga["payment_account"], "COD Courier Remittance Clearing - FTPL")
        self.assertEqual(pga["is_default"], 0)

    def test_mode_of_payment_cod_uses_the_cod_clearing_ledger_and_company(self):
        mop = find_step(self.steps, "Mode of Payment", "Cash on Delivery (COD)")["payload"]
        self.assertEqual(mop["type"], "Cash")
        self.assertEqual(mop["accounts"], [{"company": "Fixture Traders Private Limited",
                                            "default_account": "COD Courier Remittance Clearing - FTPL"}])

    def test_webshop_settings_payload(self):
        ws = find_step(self.steps, "Webshop Settings", "Webshop Settings")["payload"]
        self.assertEqual(ws, {"enable_checkout": 1, "payment_gateway_account": "Razorpay - INR",
                              "payment_success_url": "/orders"})

    def test_webhook_events_cover_payment_captured_and_order_paid(self):
        self.assertEqual(dry_plan()["webhook_events"], ["payment.captured", "order.paid"])

    def test_razorpay_settings_show_only_placeholders_in_the_plan(self):
        rz = find_step(self.steps, "Razorpay Settings", "Razorpay Settings")["payload"]
        self.assertEqual(rz, {"api_key": "[env RAZORPAY_KEY_ID]", "api_secret": "[env RAZORPAY_KEY_SECRET]"})


class ApplyGateTests(unittest.TestCase):
    def test_apply_refused_without_the_live_flag_and_makes_no_calls(self):
        site = FakeSite()
        env = {**GOOD_ENV, "OPALCOM_LIVE_ENABLED": "0"}
        with mock.patch.dict(os.environ, env, clear=True):
            code, out = run_quiet(["--apply"], env, client=client_for(site))
        self.assertEqual(code, setup.EXIT_REFUSED)
        self.assertIn("OPALCOM_LIVE_ENABLED=1", out)
        self.assertEqual(site.calls, [])

    def test_apply_refused_when_razorpay_key_secret_is_missing_from_the_environment(self):
        site = FakeSite()
        env = {k: v for k, v in GOOD_ENV.items() if k != "RAZORPAY_KEY_SECRET"}
        with mock.patch.dict(os.environ, env, clear=True):
            code, out = run_quiet(["--apply"], env, client=client_for(site))
        self.assertEqual(code, setup.EXIT_REFUSED)
        self.assertIn("RAZORPAY_KEY_SECRET", json.loads(out)["missing_variables"])
        self.assertEqual(site.calls, [])

    def test_apply_refused_when_razorpay_key_secret_is_a_placeholder(self):
        site = FakeSite()
        env = {**GOOD_ENV, "RAZORPAY_KEY_SECRET": "CHANGE_ME_razorpay_key_secret"}
        with mock.patch.dict(os.environ, env, clear=True):
            code, _ = run_quiet(["--apply"], env, client=client_for(site))
        self.assertEqual(code, setup.EXIT_REFUSED)
        self.assertEqual(site.calls, [])

    def test_apply_refused_on_placeholder_company_settings(self):
        site = FakeSite()
        env = {**GOOD_ENV, "COMPANY_IMPORTER_NAME": "CHANGE_ME_company_legal_name"}
        with mock.patch.dict(os.environ, env, clear=True):
            code, out = run_quiet(["--apply"], env, client=client_for(site))
        self.assertEqual(code, setup.EXIT_REFUSED)
        self.assertIn("COMPANY_IMPORTER_NAME", json.loads(out)["variables"])
        self.assertEqual(site.calls, [])

    def test_apply_refused_when_erp_credentials_are_blank(self):
        env = {**GOOD_ENV, "ERP_API_KEY": ""}
        with mock.patch.dict(os.environ, env, clear=True):
            code, _ = run_quiet(["--apply"], env)
        self.assertEqual(code, setup.EXIT_REFUSED)

    def test_apply_refused_and_bench_helper_printed_when_payments_doctypes_are_missing(self):
        site = FakeSite(doctypes={"Account", "Mode of Payment", "Webshop Settings"})
        with mock.patch.dict(os.environ, GOOD_ENV, clear=True):
            code, out = run_quiet(["--apply"], GOOD_ENV, client=client_for(site))
        self.assertEqual(code, setup.EXIT_REFUSED)
        body = json.loads(out)
        self.assertIn("Razorpay Settings", body["missing_doctypes"])
        self.assertEqual(body["bench_helper"], "bench get-app payments && bench install-app payments")
        self.assertEqual(site.writes(), [])

    def test_missing_erpnext_core_doctype_is_refused_without_a_bench_helper(self):
        site = FakeSite(doctypes=ALL_DOCTYPES - {"Payment Gateway Account"})
        with mock.patch.dict(os.environ, GOOD_ENV, clear=True):
            code, out = run_quiet(["--apply"], GOOD_ENV, client=client_for(site))
        body = json.loads(out)
        self.assertEqual(code, setup.EXIT_REFUSED)
        self.assertEqual(body["missing_doctypes"], ["Payment Gateway Account"])
        self.assertNotIn("bench_helper", body)
        self.assertEqual(site.writes(), [])

    def test_there_is_no_live_flag_on_this_script(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                setup.run(["--live"], env=dict(GOOD_ENV), client=None)


class ApplyIdempotencyTests(unittest.TestCase):
    def apply(self, site):
        with mock.patch.dict(os.environ, GOOD_ENV, clear=True):
            return run_quiet(["--apply"], GOOD_ENV, client=client_for(site))

    def test_first_apply_creates_eight_documents_and_sets_two_singles(self):
        site = FakeSite()
        code, out = self.apply(site)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "APPLIED")
        creates = [c for c in site.writes() if c[1] != "/api/method/frappe.client.set_value"]
        self.assertEqual(len(creates), 8)
        self.assertEqual(set(site.singles), {"Razorpay Settings", "Webshop Settings"})
        self.assertEqual(site.singles["Webshop Settings"]["payment_success_url"], "/orders")

    def test_second_apply_creates_nothing_new_and_reports_existing(self):
        site = FakeSite()
        self.apply(site)
        before = len(site.writes())
        code, out = self.apply(site)
        self.assertEqual(code, 0)
        creates_second = [c for c in site.writes()[before:] if c[1] != "/api/method/frappe.client.set_value"]
        self.assertEqual(creates_second, [])
        actions = {r["action"] for r in json.loads(out)["results"] if r["doctype"] not in ("Razorpay Settings", "Webshop Settings")}
        self.assertEqual(actions, {"EXISTS_SKIPPED"})

    def test_razorpay_secret_only_reaches_the_request_body_of_razorpay_settings(self):
        site = FakeSite()
        code, out = self.apply(site)
        self.assertNotIn(SECRET, out)
        carriers = [c for c in site.calls if c[2] and SECRET.encode() in c[2]]
        self.assertEqual(len(carriers), 1)
        self.assertEqual(carriers[0][1], "/api/method/frappe.client.set_value")
        self.assertIn(b"Razorpay Settings", carriers[0][2])

    def test_erp_credentials_never_appear_in_the_output(self):
        site = FakeSite()
        _, out = self.apply(site)
        self.assertNotIn("fixture-erp-secret", out)
        self.assertNotIn("fixture-erp-key", out)


class DoctypeOwnershipTests(unittest.TestCase):
    def test_payment_gateway_is_payments_app_and_account_is_erpnext_core(self):
        self.assertIn("Payment Gateway", CFG["payments_app_doctypes"])
        self.assertIn("Payment Gateway Account", CFG["erpnext_core_doctypes"])
        self.assertNotIn("Payment Gateway Account", CFG["payments_app_doctypes"])

    def test_razorpay_is_inr_only_and_the_integration_note_is_kept(self):
        self.assertIn("INR", CFG["currency_constraint"])
        self.assertIn("Payment Gateway", CFG["razorpay_integration_note"])


class HygieneTests(unittest.TestCase):
    SOURCES = [SCRIPTS / "setup_erpnext_payments.py", SCRIPTS / "config" / "erp_payments.json",
               SCRIPTS / "erpnext_client.py"]

    def test_no_hardcoded_razorpay_keys_or_secret_assignments(self):
        for path in self.SOURCES:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"rzp_(live|test)_[A-Za-z0-9]{6,}", text), path.name)
            self.assertIsNone(re.search(r"RAZORPAY_KEY_(ID|SECRET)\s*[=:]\s*['\"][^'\"]+['\"]", text), path.name)
            self.assertNotIn("fixture-rzp-secret-value", text, path.name)

    def test_config_holds_only_env_variable_names_for_razorpay(self):
        rz = CFG["razorpay_settings"]
        self.assertEqual((rz["api_key_env"], rz["api_secret_env"]), ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET"))


if __name__ == "__main__":
    unittest.main()
