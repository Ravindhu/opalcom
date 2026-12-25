"""ERPNext payments and webshop provisioner.

Creates the INR ledgers, the Razorpay and Cash on Delivery payment gateways, the Cash on Delivery mode of payment, the
Razorpay Settings credentials and the Webshop Settings. Every step is create-if-missing or a field set, so a second run
changes nothing that is already correct.

  --dry-run   (default) prints the exact plan and payloads. Makes no ERP calls and never reads the Razorpay secret.
  --apply     writes to the live ERPNext site. It needs all of:
                1. the --apply flag;
                2. OPALCOM_LIVE_ENABLED=1 (approval_store.require_live, CLAUDE.md §2A);
                3. ERP_BASE_URL, ERP_API_KEY and ERP_API_SECRET in .env;
                4. RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in the environment (never in a file the repo tracks);
                5. COMPANY_IMPORTER_NAME and ERP_COMPANY_ABBR set to real values, not placeholders;
                6. the payments DocTypes installed on the site. If they are missing, apply refuses and prints the bench helper.
                   The helper is printed, never run.

Refusals exit 3 and make no ERP write. The Razorpay secret is read only at apply time, sent only in the request body, and
never printed, staged or written to a file. Only the words "set" or "missing" appear in the output.

Dry-run only by default. No other live write path exists in this script.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import LIVE_ENV, live_enabled  # noqa: E402
from common import REPO_ROOT, load_env  # noqa: E402
from erpnext_client import ErpClient, ErpError  # noqa: E402
from send_digest import is_placeholder  # noqa: E402

EXIT_REFUSED = 3
EXIT_FAILED = 1
CONFIG_PATH = REPO_ROOT / "scripts" / "config" / "erp_payments.json"
SECRET_PLACEHOLDER = "[env RAZORPAY_KEY_SECRET]"
ID_PLACEHOLDER = "[env RAZORPAY_KEY_ID]"


class SetupError(RuntimeError):
    pass


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def bench_helper(cfg: dict) -> str:
    return cfg["bench_helper"]


def full_name(account_name: str, abbr: str) -> str:
    return f"{account_name} - {abbr}"


def build_plan(cfg: dict, company: str, abbr: str) -> list[dict]:
    """Every step with its target and payload. Secrets appear only as placeholders."""
    steps: list[dict] = []
    for led in cfg["ledgers"]:
        name = full_name(led["account_name"], abbr)
        payload = {"doctype": "Account", "name": name, "account_name": led["account_name"], "company": company,
                   "parent_account": full_name(led["parent"], abbr), "root_type": led["root_type"],
                   "account_currency": cfg["currency"], "is_group": 0}
        if led["account_type"]:
            payload["account_type"] = led["account_type"]
        steps.append({"step": "ledger", "doctype": "Account", "name": name, "action": "CREATE_IF_MISSING",
                      "payload": payload})
    for gw in cfg["payment_gateways"]:
        steps.append({"step": "payment_gateway", "doctype": "Payment Gateway", "name": gw["gateway"],
                      "action": "CREATE_IF_MISSING",
                      "payload": {"doctype": "Payment Gateway", "name": gw["gateway"], "gateway_settings": gw["gateway_settings"],
                                  "gateway_controller": gw["gateway_controller"]}})
        steps.append({"step": "payment_gateway_account", "doctype": "Payment Gateway Account",
                      "name": gw["gateway_account_name"], "action": "CREATE_IF_MISSING",
                      "payload": {"doctype": "Payment Gateway Account", "name": gw["gateway_account_name"],
                                  "payment_gateway": gw["gateway"],
                                  "payment_account": full_name(gw["clearing_account"], abbr),
                                  "currency": cfg["currency"], "is_default": gw["is_default"]}})
    mop = cfg["mode_of_payment"]
    steps.append({"step": "mode_of_payment", "doctype": "Mode of Payment", "name": mop["name"],
                  "action": "CREATE_IF_MISSING",
                  "payload": {"doctype": "Mode of Payment", "name": mop["name"], "type": mop["type"],
                              "accounts": [{"company": company,
                                            "default_account": full_name(mop["clearing_account"], abbr)}]}})
    rz = cfg["razorpay_settings"]
    steps.append({"step": "single", "doctype": "Razorpay Settings", "name": "Razorpay Settings", "action": "SET_FIELDS",
                  "payload": {"api_key": ID_PLACEHOLDER, "api_secret": SECRET_PLACEHOLDER},
                  "env_required": [rz["api_key_env"], rz["api_secret_env"]]})
    steps.append({"step": "single", "doctype": "Webshop Settings", "name": "Webshop Settings", "action": "SET_FIELDS",
                  "payload": dict(cfg["webshop_settings"])})
    return steps


def resolve_secrets(steps: list[dict], env) -> list[dict]:
    """Return a copy of the steps with the Razorpay placeholders replaced by env values. Used only at apply time."""
    out = []
    for st in steps:
        if st["doctype"] == "Razorpay Settings":
            payload = {"api_key": env["RAZORPAY_KEY_ID"], "api_secret": env["RAZORPAY_KEY_SECRET"]}
            out.append({**st, "payload": payload})
        else:
            out.append(st)
    return out


def missing_env(cfg: dict, env) -> list[str]:
    """Names of required variables that are unset or placeholders. Values are never returned."""
    needed = [cfg["razorpay_settings"]["api_key_env"], cfg["razorpay_settings"]["api_secret_env"]]
    return [name for name in needed if is_placeholder(env.get(name, ""))]


def company_problems(env) -> list[str]:
    problems = []
    if is_placeholder(env.get("COMPANY_IMPORTER_NAME", "")):
        problems.append("COMPANY_IMPORTER_NAME")
    if is_placeholder(env.get("ERP_COMPANY_ABBR", "")):
        problems.append("ERP_COMPANY_ABBR")
    return problems


def apply_plan(steps: list[dict], client: ErpClient, cfg: dict) -> list[dict]:
    results = []
    for st in steps:
        if st["action"] == "SET_FIELDS":
            values = st["payload"]
            client.set_single(st["doctype"], values)
            # Report the field names only, never the values.
            results.append({"doctype": st["doctype"], "name": st["name"], "action": "FIELDS_SET",
                            "fields": sorted(values.keys())})
            continue
        existing = client.get_doc(st["doctype"], st["name"])
        if existing is not None:
            results.append({"doctype": st["doctype"], "name": st["name"], "action": "EXISTS_SKIPPED"})
            continue
        client.save_doc(st["doctype"], st["payload"])
        results.append({"doctype": st["doctype"], "name": st["name"], "action": "CREATED"})
    return results


def run(argv: list[str] | None = None, *, env=None, client: ErpClient | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision ERPNext payments and webshop settings (dry-run by default).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print the plan and payloads; no ERP calls (default).")
    mode.add_argument("--apply", action="store_true", help="Write to the live ERPNext site (needs OPALCOM_LIVE_ENABLED=1).")
    args = parser.parse_args(argv)
    if env is None:
        load_env(REPO_ROOT / ".env")
        env = os.environ
    cfg = load_config()
    company = env.get("COMPANY_IMPORTER_NAME", "")
    abbr = env.get("ERP_COMPANY_ABBR", "")
    steps = build_plan(cfg, company if not is_placeholder(company) else "CHANGE_ME_company_legal_name",
                       abbr if not is_placeholder(abbr) else "CHANGE_ME_abbr")

    if not args.apply:
        summary = {
            "mode": "dry-run", "erp_calls": 0, "currency": cfg["currency"],
            "steps": steps,
            "secrets": {name: ("set" if not is_placeholder(env.get(name, "")) else "missing")
                        for name in (cfg["razorpay_settings"]["api_key_env"], cfg["razorpay_settings"]["api_secret_env"])},
            "company_placeholders": company_problems(env),
            "bench_helper_if_payments_app_missing": bench_helper(cfg),
            "doctypes_checked_on_apply": cfg["payments_app_doctypes"] + cfg["erpnext_core_doctypes"],
            "razorpay_integration_note": cfg["razorpay_integration_note"],
            "webhook_events": cfg["webhook_events"],
            "unverified_note": "Field keys and parent group names are not checked against the live ERP.",
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    if not live_enabled(True) or env.get(LIVE_ENV, "") != "1":
        print(json.dumps({"status": "REFUSED",
                          "reason": f"live write refused: pass --apply and set {LIVE_ENV}=1 (CLAUDE.md §2A)"}, indent=2))
        return EXIT_REFUSED
    gaps = missing_env(cfg, env)
    if gaps:
        print(json.dumps({"status": "REFUSED", "reason": "Razorpay credentials missing from the environment",
                          "missing_variables": gaps}, indent=2))
        return EXIT_REFUSED
    bad = company_problems(env)
    if bad:
        print(json.dumps({"status": "REFUSED", "reason": "placeholder or blank company settings in .env",
                          "variables": bad}, indent=2))
        return EXIT_REFUSED
    try:
        erp = client if client is not None else ErpClient.from_env(env)
    except ErpError as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    required = cfg["payments_app_doctypes"] + cfg["erpnext_core_doctypes"]
    try:
        absent = [dt for dt in required if not erp.doctype_exists(dt)]
    except ErpError as exc:
        print(json.dumps({"status": "FAILED", "reason": str(exc)}, indent=2))
        return EXIT_FAILED
    if absent:
        app_gap = [dt for dt in absent if dt in cfg["payments_app_doctypes"]]
        body = {"status": "REFUSED", "missing_doctypes": absent,
                "reason": "required DocTypes are not installed on the site"}
        if app_gap:
            body["bench_helper"] = bench_helper(cfg)
            body["note"] = ("The payments app is not installed. The helper is printed, not run. Run it on the server, then "
                            "apply again.")
        else:
            body["note"] = "These DocTypes are ERPNext core. Check the ERPNext version on the site."
        print(json.dumps(body, indent=2))
        return EXIT_REFUSED
    try:
        results = apply_plan(resolve_secrets(steps, env), erp, cfg)
    except ErpError as exc:
        print(json.dumps({"status": "FAILED", "reason": str(exc)}, indent=2))
        return EXIT_FAILED
    print(json.dumps({"status": "APPLIED", "mode": "apply", "results": results}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(run())
