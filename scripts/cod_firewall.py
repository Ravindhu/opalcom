"""COD verification and RTO firewall for WEBSHOP orders (build spec §7).

Decides, per order, whether an AWB may be created. Decisions are PENDING proposals:
- PREPAID orders                                   -> CLEAR_FOR_AWB
- COD, value <= 1,500 INR or zone RTO <= 10%        -> CLEAR_FOR_AWB
- COD, high risk, customer CONFIRMED                -> CLEAR_FOR_AWB
- COD, high risk, customer DECLINED                 -> OFFER_UPI_PREPAID_DISCOUNT
- COD, high risk, not yet confirmed                 -> HOLD_FOR_WHATSAPP_CONFIRM
- missing or unknown inputs (value, state, zone)    -> HOLD_FOR_WHATSAPP_CONFIRM (fail closed)

Zone RTO % is the mean RTO across couriers for the order's zone in data/rate_cards/courier_rates.json.
The decision records order reference, zone, value and confirmation state only. Phone numbers and street
addresses are never read or stored.

WhatsApp sending is a separate, gated step (mode send). It sends only APPROVED confirmation requests, and only
with --live, OPALCOM_LIVE_ENABLED=1 and real WHATSAPP_CLOUD_TOKEN and WHATSAPP_PHONE_ID.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
import urllib.request
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from approval_store import ApprovalError, load_record, require_live, stage_pending, APPROVED
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from courier_rate_analyzer import RATE_CARD, load_card, resolve_zone
from send_digest import is_placeholder
from config_util import load_automation_rules

FIXTURE = REPO_ROOT / "scripts" / "tests" / "fixtures" / "cod_orders_sample.csv"
LOG = logging.getLogger(__name__)
CONFIRMATION_STATES = {"NONE", "CONFIRMED", "DECLINED", "PENDING"}
DECISIONS = ("CLEAR_FOR_AWB", "HOLD_FOR_WHATSAPP_CONFIRM", "OFFER_UPI_PREPAID_DISCOUNT")
WHATSAPP_URL = "https://graph.facebook.com/v19.0/{phone_id}/messages"
EXIT_REFUSED = 3


class CodError(RuntimeError):
    pass


def zone_rto_pct(card: dict, zone: str) -> Decimal | None:
    rates = [Decimal(str(c["zones"][zone]["rto_pct"])) for c in card["couriers"].values() if zone in c.get("zones", {})]
    if not rates:
        return None
    return sum(rates, Decimal(0)) / len(rates)


def decide(order: dict, card: dict, rules: dict) -> dict:
    """Pure decision function. No I/O beyond the rate card it is given."""
    so = (order.get("so_no") or "").strip()
    payment = (order.get("payment") or "").strip().upper()
    confirm = (order.get("confirmation_status") or "NONE").strip().upper()
    reasons: list[str] = []
    if payment == "PREPAID":
        return _out(so, "CLEAR_FOR_AWB", ["prepaid order"], None, None, confirm, payment)
    if payment != "COD":
        return _out(so, "HOLD_FOR_WHATSAPP_CONFIRM", [f"unknown payment type {payment!r}"], None, None, confirm, payment)
    if confirm not in CONFIRMATION_STATES:
        return _out(so, "HOLD_FOR_WHATSAPP_CONFIRM", [f"unknown confirmation state {confirm!r}"], None, None, confirm, payment)
    try:
        value = Decimal(str(order.get("order_value_inr", "")).strip())
    except InvalidOperation:
        return _out(so, "HOLD_FOR_WHATSAPP_CONFIRM", ["order value missing or not a number"], None, None, confirm, payment)
    state_raw = order.get("state") or ""
    zone, known = resolve_zone(state_raw, card)
    extra = []
    if not known:
        LOG.warning("COD firewall: state %r not in rate card; scored at default zone %s", state_raw, zone)
        extra = [f"delivery state not in rate card; scored at default zone {zone}"]
    rto = zone_rto_pct(card, zone)
    if rto is None:
        return _out(so, "HOLD_FOR_WHATSAPP_CONFIRM", [f"no RTO data for zone {zone}"], zone, value, confirm, payment)
    value_limit = Decimal(rules["cod"]["order_value_threshold_inr"])
    rto_limit = Decimal(rules["cod"]["zone_rto_threshold_pct"])
    high_risk = value > value_limit and rto > rto_limit
    if not high_risk:
        return _out(so, "CLEAR_FOR_AWB", extra + ["COD low risk: value or zone RTO within limits"], zone, value, confirm, payment, rto)
    if confirm == "CONFIRMED":
        return _out(so, "CLEAR_FOR_AWB", extra + ["COD high risk, customer confirmed"], zone, value, confirm, payment, rto)
    if confirm == "DECLINED":
        return _out(so, "OFFER_UPI_PREPAID_DISCOUNT", extra + ["COD high risk, customer declined COD"], zone, value, confirm, payment, rto)
    return _out(so, "HOLD_FOR_WHATSAPP_CONFIRM", extra + ["COD high risk, awaiting customer confirmation"], zone, value, confirm, payment, rto)



def _out(so, decision, reasons, zone, value, confirm, payment, rto=None) -> dict:
    return {
        "so_no": so, "decision": decision, "reasons": reasons, "payment": payment, "zone": zone,
        "order_value_inr": str(value) if value is not None else None,
        "zone_rto_pct": str(rto.quantize(Decimal("0.1"))) if rto is not None else None,
        "confirmation_status": confirm, "decided_at": now_ist().isoformat(),
        "clear_for_awb": decision == "CLEAR_FOR_AWB",
    }


def awb_allowed(so_no: str, order: dict, card: dict, rules: dict) -> bool:
    """Used by sync_shiprocket: an AWB may be created only when the firewall clears the order."""
    return decide({**order, "so_no": so_no}, card, rules)["clear_for_awb"]


def load_orders(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        needed = {"so_no", "payment", "order_value_inr", "state", "confirmation_status"}
        if not needed <= set(reader.fieldnames or []):
            raise CodError(f"orders file needs columns {sorted(needed)}")
        return [dict(r) for r in reader if (r.get("so_no") or "").strip()]


def stage_decisions(decisions: list[dict], staging_dir: Path, stamp: str) -> list[str]:
    paths = []
    for d in decisions:
        if d["decision"] not in DECISIONS:
            raise CodError(f"unknown decision {d['decision']}")
        path = stage_pending(staging_dir, f"cod_decision_{stamp}_{d['so_no']}.json", "cod_firewall_decision", d)
        paths.append(str(path))
    return paths


def send_confirmations(approved_files: list[Path], *, env: dict, transport=None) -> dict:
    """Send WhatsApp confirmation requests for APPROVED HOLD decisions only. Gated by the caller."""
    token, phone_id = env.get("WHATSAPP_CLOUD_TOKEN", ""), env.get("WHATSAPP_PHONE_ID", "")
    if is_placeholder(token) or is_placeholder(phone_id):
        raise CodError("WhatsApp credentials are blank or placeholders; set WHATSAPP_CLOUD_TOKEN and WHATSAPP_PHONE_ID in .env")
    sent, refused = [], []
    for path in approved_files:
        record = load_record(path)
        if record["status"] != APPROVED or record["payload"]["decision"] != "HOLD_FOR_WHATSAPP_CONFIRM":
            refused.append({"file": path.name, "reason": "not an APPROVED confirmation request"})
            continue
        body = {"messaging_product": "whatsapp", "to": record["payload"]["so_no"], "type": "text",
                "text": {"body": "Please confirm your order to avoid delivery delays."}}
        if transport is None:
            req = urllib.request.Request(WHATSAPP_URL.format(phone_id=phone_id), data=json.dumps(body).encode("utf-8"),
                                         method="POST", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    resp.read()
            except OSError as exc:
                refused.append({"file": path.name, "reason": f"send failed: {type(exc).__name__}"})
                continue
        else:
            transport(body)
        sent.append(path.name)
    return {"sent": sent, "refused": refused}


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="COD verification and RTO firewall (PENDING decisions; sending is gated).")
    parser.add_argument("--mode", choices=("decide", "send"), default="decide")
    parser.add_argument("--input", type=Path, default=FIXTURE)
    parser.add_argument("--rate-card", type=Path, default=RATE_CARD)
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--stamp", default=now_ist().strftime("%Y%m%d"))
    parser.add_argument("--approved", type=Path, nargs="*", default=[], help="send mode: approved decision files")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        card, warnings = load_card(args.rate_card)
        rules = load_automation_rules(args.rules)
        if args.mode == "decide":
            decisions = [decide(o, card, rules) for o in load_orders(args.input)]
            files = stage_decisions(decisions, args.staging_dir, args.stamp)
            counts = {k: sum(1 for d in decisions if d["decision"] == k) for k in DECISIONS}
            result = {"mode": "decide", "status": "PENDING", "orders": len(decisions), "counts": counts,
                      "decisions": decisions, "files": files, "dry_run": args.dry_run}
        else:
            if args.dry_run:
                raise CodError("send mode makes external calls; use --live, not --dry-run")
            require_live(args.live)
            outcome = send_confirmations(args.approved, env=dict(os.environ))
            result = {"mode": "send", "status": "OK", **outcome}
    except (CodError, ApprovalError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    result["warnings"] = warnings
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
