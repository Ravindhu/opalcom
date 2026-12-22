"""WEBSHOP AWB staging and Shiprocket booking (build spec §3).

Two steps, so proposal, approval and execution are separate (D8):
1. stage (default). For each WEBSHOP order, check the COD firewall, rank couriers with
   courier_rate_analyzer, and write a PENDING booking proposal. Nothing is sent to Shiprocket. In dry-run
   the proposal carries a deterministic mock response, labelled mock: true.
2. book (--live, OPALCOM_LIVE_ENABLED=1, APPROVED record, real SHIPROCKET_EMAIL / SHIPROCKET_PASSWORD).
   Books each approved proposal. Before booking, it checks the booking ledger, so a duplicate is refused.
   It records IN_FLIGHT first. A timeout is recorded as UNKNOWN and is never retried automatically, because
   a retry could create a second shipment. Only the owner reconciles UNKNOWN entries.

Ship-to name, phone and address are never staged. The book step reads them from
data/imports/shiprocket_details/<SO>.json, which is git-ignored.

UNVERIFIED: the Shiprocket endpoint paths and response fields are written from the public API pattern and
have not been checked against a live account. Treat the first live booking as a supervised test.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from approval_store import APPROVED, ApprovalError, PENDING, load_record, locked_update_json, require_live, stage_pending
from cod_firewall import decide as cod_decide
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from config_util import load_automation_rules
from courier_rate_analyzer import RATE_CARD, chargeable_kg, load_card, rank_couriers, zone_for_state
from send_digest import is_placeholder

HERE = Path(__file__).resolve().parent
FIXTURE = REPO_ROOT / "scripts" / "tests" / "fixtures" / "shiprocket_orders_sample.csv"
COURIER_IDS = REPO_ROOT / "scripts" / "config" / "shiprocket_couriers.json"
BOOKINGS_PATH = REPO_ROOT / "data" / "shiprocket_bookings.json"
DETAILS_DIR = REPO_ROOT / "data" / "imports" / "shiprocket_details"
API_BASE = "https://apiv2.shiprocket.in/v1/external"
TIMEOUT_S = 25
EXIT_REFUSED = 3
COLUMNS = ["so_no", "channel", "payment", "order_value_inr", "state", "dead_weight_g", "length_cm", "width_cm", "height_cm", "confirmation_status"]




class BookingError(RuntimeError):
    pass


def read_orders(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise BookingError(f"orders file is missing columns: {missing}")
        return [dict(r) for r in reader if (r.get("so_no") or "").strip()]


def stage_booking(order: dict, card: dict, rules: dict, bookings: dict, *, dry_run: bool, stamp: str, staging_dir: Path) -> dict:
    so = order["so_no"].strip()
    if (order.get("channel") or "").strip().upper() != "WEBSHOP":
        return {"so_no": so, "outcome": "SKIPPED_NOT_WEBSHOP"}
    if bookings.get(so, {}).get("status") in ("BOOKED", "IN_FLIGHT", "UNKNOWN"):
        return {"so_no": so, "outcome": "SKIPPED_DUPLICATE", "ledger_status": bookings[so]["status"]}
    firewall = cod_decide(order, card, rules)
    if not firewall["clear_for_awb"]:
        return {"so_no": so, "outcome": "BLOCKED_COD_FIREWALL", "firewall_decision": firewall["decision"], "reasons": firewall["reasons"]}
    state = (order.get("state") or "").strip().upper()
    zone = zone_for_state(state, card)
    try:
        dead = Decimal(order["dead_weight_g"])
        dims = [Decimal(order["length_cm"]), Decimal(order["width_cm"]), Decimal(order["height_cm"])]
        value = Decimal(order["order_value_inr"])
    except (InvalidOperation, KeyError) as exc:
        return {"so_no": so, "outcome": "BLOCKED_BAD_INPUT", "reason": type(exc).__name__}
    weight = chargeable_kg(dead, *dims)
    kg = weight.pop("_kg")
    ranking = rank_couriers(card, zone=zone, kg=kg, payment=order["payment"].strip().upper(), order_value=value)
    top = next((r for r in ranking if r["recommended"]), None)
    if top is None:
        return {"so_no": so, "outcome": "BLOCKED_NO_COURIER", "zone": zone}
    payload = {
        "doctype": "Sales Order", "so_no": so, "courier": top["courier"], "zone": zone,
        "chargeable_kg": str(kg), "effective_landed_cost_inr": top["effective_landed_cost_inr"],
        "payment": order["payment"].strip().upper(), "firewall_decision": firewall["decision"],
        "awb_placeholder": None, "tracking_update": {"status": "PENDING_BOOKING"},
        "mock": dry_run,
    }
    if dry_run:
        payload["mock_response"] = {"awb": f"MOCK-{so}", "courier_company_id": "MOCK", "status": "MOCK_BOOKED_NOT_SENT"}
    path = stage_pending(staging_dir, f"awb_booking_{stamp}_{so}.json", "shiprocket_awb_booking", payload)
    return {"so_no": so, "outcome": "STAGED", "courier": top["courier"], "file": str(path)}


def book_approved(path: Path, *, env: dict, transport, ids: dict, bookings_path: Path, details_dir: Path) -> dict:
    record = load_record(path)
    if record["status"] != APPROVED:
        return {"file": path.name, "outcome": "REFUSED", "reason": f"status is {record['status']}, not APPROVED"}
    return book_payload(record["payload"], file_name=path.name, env=env, transport=transport, ids=ids,
                        bookings_path=bookings_path, details_dir=details_dir)


def book_payload(payload: dict, *, file_name: str, env: dict, transport, ids: dict, bookings_path: Path, details_dir: Path) -> dict:
    """Book one order. The caller is responsible for the authorisation (an APPROVED booking or an approved courier quote)."""
    so, courier = payload["so_no"], payload["courier"]
    if ids.get(courier) is None:
        return {"file": file_name, "outcome": "REFUSED", "reason": f"no Shiprocket courier id for {courier} (fail closed)"}
    details_file = details_dir / f"{so}.json"
    if not details_file.exists():
        return {"file": file_name, "outcome": "REFUSED", "reason": "ship-to details file not found for this order"}

    def claim(data: dict):
        entry = data.get(so)
        if entry and entry.get("status") in ("BOOKED", "IN_FLIGHT", "UNKNOWN"):
            return entry["status"]
        data[so] = {"status": "IN_FLIGHT", "started_at": now_ist().isoformat(), "courier": courier}
        return None

    existing = locked_update_json(bookings_path, {}, claim)
    if existing:
        return {"file": file_name, "outcome": "SKIPPED_DUPLICATE", "ledger_status": existing}

    if is_placeholder(env.get("SHIPROCKET_EMAIL")) or is_placeholder(env.get("SHIPROCKET_PASSWORD")):
        raise BookingError("Shiprocket credentials are blank or placeholders; set SHIPROCKET_EMAIL and SHIPROCKET_PASSWORD in .env")
    # Login happens before any order exists, so a failure here is FAILED and a later retry is safe.
    try:
        token_resp = transport("POST", f"{API_BASE}/auth/login",
                               {"email": env["SHIPROCKET_EMAIL"], "password": env["SHIPROCKET_PASSWORD"]}, None)
        token = token_resp.get("token")
    except (OSError, TimeoutError, KeyError, TypeError, ValueError) as exc:
        return _finish(so, bookings_path, "FAILED", error=f"login: {type(exc).__name__}")
    if not token:
        return _finish(so, bookings_path, "FAILED", error="no token in login response")
    details = json.loads(details_file.read_text(encoding="utf-8"))
    shipment_id = None
    try:
        order = transport("POST", f"{API_BASE}/orders/create/adhoc", details, token)
        shipment_id = order["shipment_id"]
        assign = transport("POST", f"{API_BASE}/courier/assign/awb",
                           {"shipment_id": shipment_id, "courier_id": ids[courier]}, token)
        awb = assign["response"]["data"]["awb_code"]
    except TimeoutError:
        return _finish(so, bookings_path, "UNKNOWN", error="timeout after a booking request; reconcile in the Shiprocket panel before any retry")
    except (KeyError, TypeError, ValueError) as exc:
        # once an order exists in Shiprocket a retry could create a second shipment, so this is UNKNOWN, not FAILED
        status = "UNKNOWN" if shipment_id else "FAILED"
        return _finish(so, bookings_path, status, error=f"invalid response: {type(exc).__name__}", shipment_id=shipment_id)
    except OSError as exc:
        status = "UNKNOWN" if shipment_id else "FAILED"
        return _finish(so, bookings_path, status, error=f"network: {type(exc).__name__}", shipment_id=shipment_id)
    return _finish(so, bookings_path, "BOOKED", awb=awb, shipment_id=shipment_id)


def _finish(so: str, bookings_path: Path, status: str, **extra) -> dict:
    def mark(data: dict):
        data[so] = {**data.get(so, {}), "status": status, "finished_at": now_ist().isoformat(), **extra}
    locked_update_json(bookings_path, {}, lambda d: mark(d))
    return {"so_no": so, "outcome": status, **extra}


def http_transport(method: str, url: str, body: dict, token: str | None) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except socket.timeout:
        raise TimeoutError from None


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Stage WEBSHOP AWB bookings, or book approved ones (live-gated).")
    parser.add_argument("--mode", choices=("stage", "book"), default="stage")
    parser.add_argument("--input", type=Path, default=FIXTURE)
    parser.add_argument("--rate-card", type=Path, default=RATE_CARD)
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--stamp", default=now_ist().strftime("%Y%m%d"))
    parser.add_argument("--bookings", type=Path, default=BOOKINGS_PATH)
    parser.add_argument("--approved", type=Path, nargs="*", default=[])
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        card, warnings = load_card(args.rate_card)
        rules = load_automation_rules(args.rules)
        if args.mode == "stage":
            bookings = json.loads(args.bookings.read_text(encoding="utf-8")) if args.bookings.exists() else {}
            results = [stage_booking(o, card, rules, bookings, dry_run=args.dry_run, stamp=args.stamp,
                                     staging_dir=args.staging_dir) for o in read_orders(args.input)]
            result = {"mode": "stage", "status": "PENDING", "dry_run": args.dry_run, "results": results}
        else:
            if args.dry_run:
                raise BookingError("book mode calls Shiprocket; use --live, not --dry-run")
            require_live(args.live)
            env = dict(os.environ)
            if is_placeholder(env.get("SHIPROCKET_EMAIL")) or is_placeholder(env.get("SHIPROCKET_PASSWORD")):
                raise BookingError("Shiprocket credentials are blank or placeholders; set SHIPROCKET_EMAIL and SHIPROCKET_PASSWORD in .env")
            ids = json.loads(COURIER_IDS.read_text(encoding="utf-8"))["courier_company_id"]
            results = [book_approved(p, env=env, transport=http_transport, ids=ids,
                                     bookings_path=args.bookings, details_dir=DETAILS_DIR) for p in args.approved]
            result = {"mode": "book", "status": "OK", "results": results}
    except (BookingError, ApprovalError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    result["warnings"] = warnings
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
