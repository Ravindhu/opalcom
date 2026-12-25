#!/usr/bin/env python3
"""Approved-action executor (CLAUDE.md §2A, D8). Dry-run unless --live is passed.

Scans data/staging_approvals/*.json for records with status APPROVED and no executed_at, and runs each through its handler:
  courier_quotes_*.json      -> Shiprocket AWB booking for the recommended courier (the quote must carry so_no)
  ad_margin_*.json           -> ERPNext Item Price update for approved BUYBOX_NUDGE actions. Margin floor, MRP and the live
                                ERP deal lock are re-checked first. Marketplace feed payloads are logged to staging, never sent.
                                Other ad actions are reported as MANUAL (no automation exists for them).
  import_costing_*.json      -> ERPNext Landed Cost Voucher DRAFT carrying the costing summary (never posted)
  brand_registry_filing      -> Brand Registry submission (summary only). Refuses until the endpoint is verified; the
                                record then stays APPROVED, not FAILED, so it runs once the endpoint is ready.
  export_doc_parsed_*.json   -> ERPNext Comment on the matched Sales Invoice carrying shipping bill / e-BRC metadata.
                                The invoice itself is never edited (post-filing lock, CLAUDE.md §3A(3)).

Gates: a live run needs --live AND OPALCOM_LIVE_ENABLED=1. --live alone is refused (exit 3). Without --live the run only
plans; nothing is called and no record changes.

Lifecycle: APPROVED -> EXECUTING (claimed under the file lock) -> EXECUTED | FAILED | UNKNOWN, with executed_at and a receipt.
A record with executed_at set is never run again. EXECUTING, FAILED and UNKNOWN are never retried automatically.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from approval_store import APPROVED, ApprovalError, append_audit, atomic_write_json, file_lock, load_record, require_live
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from ai_cost_governor import halt_signal, status as ai_status
from config_util import load_automation_rules
import owner_decisions
import safe_pause
from erpnext_client import ErpClient, ErpError
from margin_rules import dec, floor_price_inc_gst
import sync_shiprocket as sr

EXIT_OK = 0
EXIT_REFUSED = 3
EXECUTING = "EXECUTING"
EXECUTED = "EXECUTED"
FAILED = "FAILED"
UNKNOWN = "UNKNOWN"
DEFAULT_BOOKINGS = sr.BOOKINGS_PATH
DEFAULT_DETAILS = sr.DETAILS_DIR
DEAL_LOCK_FIELD = "custom_campaign_deal_lock"


@dataclass
class Ctx:
    live: bool
    staging_dir: Path
    env: dict
    bookings_path: Path
    details_dir: Path
    sr_transport: object
    sr_ids: dict
    price_list: str
    erp_factory: object = None
    brand_transport: object = None
    _erp: object = None

    def erp(self):
        if self._erp is None:
            if self.erp_factory is None:
                raise ErpError("no ERP client configured")
            self._erp = self.erp_factory()
        return self._erp


def act(kind: str, outcome: str, detail: str, **receipt) -> dict:
    return {"kind": kind, "outcome": outcome, "detail": detail, **receipt}


def _now() -> str:
    return now_ist().isoformat()


# ---------- guards ----------

def check_buybox(proposal: dict, result: dict) -> tuple[bool, str]:
    pricing = result.get("pricing")
    if not isinstance(pricing, dict):
        return False, "record has no pricing inputs; re-run ad_margin_controller"
    lock = str(pricing.get("campaign_deal_lock", "")).strip()
    if lock != "0":
        return False, f"deal lock is {lock or 'missing'!r}; only an explicit 0 allows a price change"
    try:
        proposed = dec(proposal["proposed"], "proposed")
        mrp = dec(pricing["mrp_inr"], "mrp_inr")
        floor_price = floor_price_inc_gst(dec(pricing["unit_variable_cost_inr"], "cost"), dec(pricing["gst_pct"], "gst"),
                                          dec(pricing["fee_pct"], "fee"), dec(result["floor_pct"], "floor"))
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return False, "pricing inputs are missing or invalid"
    if proposed > mrp:
        return False, f"proposed {proposed} is above MRP {mrp}"
    if proposed < floor_price:
        return False, f"proposed {proposed} is below the margin floor price {floor_price}"
    return True, f"within floor {floor_price}, MRP {mrp} and deal lock"


# ---------- handlers: each returns a list of action dicts ----------

def handle_quote(path: Path, record: dict, ctx: Ctx) -> list[dict]:
    so = (record.get("input") or {}).get("so_no")
    winner = record.get("recommended")
    if not so or not winner:
        return [act("BOOK_AWB", "REFUSED", "quote has no so_no or no recommended courier; rerun the quote with --so-no")]
    found = find_booking(ctx.staging_dir, so, winner)
    if found is None:
        return [act("BOOK_AWB", "REFUSED", f"no staged booking for {so} with courier {winner}")]
    bpath, bpayload = found
    if bpayload.get("firewall_decision") != "CLEAR_FOR_AWB":
        return [act("BOOK_AWB", "REFUSED", f"COD firewall did not clear {so}")]
    if not ctx.live:
        return [act("BOOK_AWB", "PLANNED", f"would book {so} with {winner} via Shiprocket")]
    out = sr.book_payload(bpayload, file_name=bpath.name, env=ctx.env, transport=ctx.sr_transport, ids=ctx.sr_ids,
                          bookings_path=ctx.bookings_path, details_dir=ctx.details_dir)
    outcome = out.get("outcome")
    if outcome == "BOOKED":
        return [act("BOOK_AWB", "EXECUTED", f"booked {so} with {winner}", awb=out.get("awb"), shipment_id=out.get("shipment_id"))]
    if outcome == "SKIPPED_DUPLICATE":
        return [act("BOOK_AWB", "EXECUTED", f"{so} was already booked by an earlier run; nothing sent", ledger_status=out.get("ledger_status"))]
    if outcome == "UNKNOWN":
        return [act("BOOK_AWB", "UNKNOWN", str(out.get("error", "unknown booking state")), shipment_id=out.get("shipment_id"))]
    if outcome == "REFUSED":
        return [act("BOOK_AWB", "REFUSED", str(out.get("reason", "refused")))]
    return [act("BOOK_AWB", "FAILED", str(out.get("error") or out.get("reason") or outcome))]


def find_booking(staging_dir: Path, so: str, courier: str):
    hits = []
    for p in sorted(staging_dir.glob("awb_booking_*.json")):
        try:
            rec = load_record(p)
        except (ApprovalError, ValueError, OSError):
            continue
        payload = rec.get("payload") or {}
        if payload.get("so_no") == so and payload.get("courier") == courier:
            hits.append((p, payload))
    return hits[-1] if hits else None


def handle_ad(path: Path, record: dict, ctx: Ctx) -> list[dict]:
    actions: list[dict] = []
    feed_rows: list[dict] = []
    for result in (record.get("payload") or {}).get("results") or []:
        if result.get("status") != "EVALUATED":
            continue
        sku = result.get("sku_code")
        for proposal in result.get("proposals") or []:
            if proposal.get("action") != "BUYBOX_NUDGE":
                actions.append(act("MANUAL_AD_ACTION", "MANUAL",
                                   f"{sku}: {proposal.get('action')} has no automation; apply it in the marketplace ad console",
                                   sku=sku))
                continue
            ok, why = check_buybox(proposal, result)
            if not ok:
                actions.append(act("ITEM_PRICE", "REFUSED", f"{sku}: {why}", sku=sku))
                continue
            rate = str(dec(proposal["proposed"], "proposed"))
            if not ctx.live:
                actions.append(act("ITEM_PRICE", "PLANNED", f"{sku}: {ctx.price_list} rate to {rate} ({why})", sku=sku))
                continue
            try:
                erp = ctx.erp()
                item = erp.get_doc("Item", sku)
                if item is None:
                    actions.append(act("ITEM_PRICE", "REFUSED", f"{sku}: Item not found in ERP", sku=sku))
                    continue
                live_lock = str(item.get(DEAL_LOCK_FIELD, "")).strip()
                if live_lock != "0":
                    actions.append(act("ITEM_PRICE", "REFUSED", f"{sku}: live ERP deal lock is {live_lock or 'missing'!r}", sku=sku))
                    continue
                rows = erp.get_list("Item Price", filters=[["item_code", "=", sku], ["price_list", "=", ctx.price_list]],
                                    fields=["name"], limit=1)
                doc = {"doctype": "Item Price", "item_code": sku, "price_list": ctx.price_list, "price_list_rate": rate}
                if rows:
                    doc["name"] = rows[0]["name"]
                saved = erp.save_doc("Item Price", doc)
            except ErpError as exc:
                actions.append(act("ITEM_PRICE", "UNKNOWN" if "network error" in str(exc) else "FAILED", f"{sku}: {exc}", sku=sku))
                continue
            actions.append(act("ITEM_PRICE", "EXECUTED", f"{sku}: {ctx.price_list} rate set to {rate}", sku=sku,
                               doctype="Item Price", name=saved.get("name"), price_list_rate=rate))
            feed_rows.append({"sku_code": sku, "channel_type": result.get("channel_type"), "price_inc_gst": rate})
    if ctx.live and feed_rows:
        # Logged only. This executor makes no marketplace API call.
        atomic_write_json(ctx.staging_dir / f"marketplace_feed_{path.stem}.json",
                          {"sent": False, "note": "payload log only; no marketplace API call is made by execute_approved",
                           "rows": feed_rows, "logged_at": _now()})
    return actions


def handle_import(path: Path, record: dict, ctx: Ctx) -> list[dict]:
    sid = str(record.get("shipment_id") or path.stem)
    totals = record.get("totals") or {}
    summary = (f"Opalcom import costing {sid}: true landed INR {totals.get('true_landed_inr')}, "
               f"IGST ITC INR {totals.get('igst_itc_inr')}. DRAFT for CA review (D9); not posted.")
    if not ctx.live:
        return [act("LANDED_COST_VOUCHER", "PLANNED", f"would create a Landed Cost Voucher draft for {sid}")]
    erp = ctx.erp()
    if not erp.doctype_exists("Landed Cost Voucher"):
        return [act("LANDED_COST_VOUCHER", "FAILED", "Landed Cost Voucher doctype not found in ERP; nothing created")]
    saved = erp.save_doc("Landed Cost Voucher", {"doctype": "Landed Cost Voucher", "remarks": summary})
    return [act("LANDED_COST_VOUCHER", "EXECUTED", f"draft created for {sid}", doctype="Landed Cost Voucher",
                name=saved.get("name"), docstatus=saved.get("docstatus"))]


def handle_export(path: Path, record: dict, ctx: Ctx) -> list[dict]:
    update = record.get("erp_update_payload") or {}
    match, values = update.get("match") or {}, update.get("values") or {}
    if not match or not values or not any(v not in (None, "") for v in match.values()):
        return [act("COMMENT", "FAILED", "parsed document has no usable ERP match or values")]
    key, value = next(iter(match.items()))
    if not ctx.live:
        return [act("COMMENT", "PLANNED", f"would add a Comment to the Sales Invoice matched by {key}={value}")]
    erp = ctx.erp()
    if key == "invoice_no":
        invoice = value
    else:
        rows = erp.get_list("Sales Invoice", filters=[[key, "=", value]], fields=["name"], limit=2)
        if len(rows) != 1:
            return [act("COMMENT", "REFUSED", f"{len(rows)} Sales Invoices match {key}={value}; need exactly one")]
        invoice = rows[0]["name"]
    content = "Opalcom draft metadata for CA review (not filed): " + json.dumps(values, ensure_ascii=False, sort_keys=True)
    saved = erp.save_doc("Comment", {"doctype": "Comment", "comment_type": "Info", "reference_doctype": "Sales Invoice",
                                     "reference_name": invoice, "content": content})
    return [act("COMMENT", "EXECUTED", f"comment added to Sales Invoice {invoice}", doctype="Comment", name=saved.get("name"))]


def handle_brand(path: Path, record: dict, ctx: Ctx) -> list[dict]:
    import brand_registry_filing as brf  # noqa: PLC0415
    filing = record.get("payload") or {}
    if not ctx.live:
        return [act("BRAND_REGISTRY_SUBMIT", "PLANNED", f"would submit the {filing.get('brand_name')} filing summary")]
    try:
        receipt = brf.submit_live(filing, brf.load_endpoint(), ctx.env, transport=ctx.brand_transport)
    except brf.BrandRegistryError as exc:
        return [act("BRAND_REGISTRY_SUBMIT", "FAILED", str(exc))]
    return [act("BRAND_REGISTRY_SUBMIT", "EXECUTED", "filing summary submitted", reference=receipt["reference"])]


HANDLERS = {"courier_quote": handle_quote, "ad_margin_proposals": handle_ad,
            "import_costing": handle_import, "export_doc_parsed": handle_export, "brand_registry": handle_brand}


def classify(path: Path, record: dict) -> str | None:
    if record.get("action_type") == "brand_registry_filing":
        return "brand_registry"
    if record.get("report_type") == "courier_quote":
        return "courier_quote"
    if record.get("action_type") == "ad_margin_proposals":
        return "ad_margin_proposals"
    if path.name.startswith("import_costing_"):
        return "import_costing"
    if path.name.startswith("export_doc_parsed_"):
        return "export_doc_parsed"
    return None


def outcome_of(actions: list[dict]) -> str:
    kinds = {a["outcome"] for a in actions}
    if UNKNOWN in kinds:
        return UNKNOWN
    if not actions or kinds & {"FAILED", "REFUSED"}:
        return FAILED
    return EXECUTED


# ---------- lifecycle ----------

def claim(path: Path) -> bool:
    with file_lock(path):
        rec = load_record(path)
        if rec.get("status") != APPROVED or rec.get("executed_at"):
            return False
        rec["status"] = EXECUTING
        rec["claimed_at"] = _now()
        atomic_write_json(path, rec)
    return True


def finalize(path: Path, outcome: str, actions: list[dict]) -> None:
    with file_lock(path):
        rec = load_record(path)
        rec["status"] = outcome
        rec["executed_at"] = _now()
        rec["execution"] = {"outcome": outcome, "actions": actions}
        atomic_write_json(path, rec)


def process(path: Path, ctx: Ctx) -> dict:
    name = path.name
    try:
        record = load_record(path)
    except (ApprovalError, ValueError, OSError):
        return {"file": name, "outcome": "SKIPPED_NOT_A_RECORD"}
    status = record.get("status")
    if record.get("executed_at"):
        return {"file": name, "outcome": "SKIPPED_ALREADY_EXECUTED", "status": status}
    if status == EXECUTING:
        return {"file": name, "outcome": "SKIPPED_STUCK_EXECUTING",
                "detail": "claimed by an earlier run and never finished; inspect it, nothing is retried"}
    if status != APPROVED:
        return {"file": name, "outcome": "SKIPPED_NOT_APPROVED", "status": status}
    kind = classify(path, record)
    if kind is None:
        return {"file": name, "outcome": "SKIPPED_UNKNOWN_TYPE"}
    if ctx.live and kind == "brand_registry":
        import brand_registry_filing as brf  # noqa: PLC0415
        reason = brf.submission_blocker(record.get("payload") or {}, brf.load_endpoint(), ctx.env)
        if reason:  # configuration not ready: leave the approval intact for a later run
            return {"file": name, "kind": kind, "outcome": "SKIPPED_NOT_READY", "detail": reason}
    body = record  # each handler reads the parts it needs (ad handler reads payload.results)
    handler = HANDLERS[kind]
    if not ctx.live:
        return {"file": name, "kind": kind, "outcome": "PLANNED", "actions": handler(path, body, ctx)}
    if not claim(path):
        return {"file": name, "outcome": "SKIPPED_CLAIMED_ELSEWHERE"}
    try:
        actions = handler(path, body, ctx)
        outcome = outcome_of(actions)
    except sr.BookingError as exc:
        actions, outcome = [act(kind.upper(), FAILED, str(exc))], FAILED
    except ErpError as exc:
        outcome = UNKNOWN if "network error" in str(exc) else FAILED
        actions = [act(kind.upper(), outcome, str(exc))]
    except TimeoutError:
        outcome, actions = UNKNOWN, [act(kind.upper(), UNKNOWN, "timeout; reconcile in the target system before any retry")]
    except (KeyError, ValueError, TypeError, OSError) as exc:
        outcome, actions = FAILED, [act(kind.upper(), FAILED, f"unexpected {type(exc).__name__}; see the record")]
    finalize(path, outcome, actions)
    append_audit({"event": "execution", "file": name, "kind": kind, "outcome": outcome, "action_count": len(actions)})
    return {"file": name, "kind": kind, "outcome": outcome, "actions": actions}


def execute_all(staging_dir: Path, *, live: bool, env: dict, sr_transport, sr_ids: dict, bookings_path: Path,
                details_dir: Path, price_list: str, erp_factory, brand_transport=None) -> dict:
    ctx = Ctx(live=live, staging_dir=staging_dir, env=env, bookings_path=bookings_path, details_dir=details_dir,
              sr_transport=sr_transport, sr_ids=sr_ids, price_list=price_list, erp_factory=erp_factory,
              brand_transport=brand_transport)
    results = [process(p, ctx) for p in sorted(staging_dir.glob("*.json"))]
    return {"mode": "live" if live else "dry-run", "scanned": len(results),
            "counts": dict(Counter(r["outcome"] for r in results)), "results": results}


def execute_dry_run(staging_dir: Path) -> dict:
    """Used by run_engine full-cycle. Plans only; never calls ERP or Shiprocket and never changes a record."""
    return execute_all(staging_dir, live=False, env={}, sr_transport=None, sr_ids={}, bookings_path=DEFAULT_BOOKINGS,
                       details_dir=DEFAULT_DETAILS, price_list="(dry-run)", erp_factory=None)


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Execute APPROVED staging records. Dry-run unless --live (plus OPALCOM_LIVE_ENABLED=1).")
    parser.add_argument("--live", action="store_true", help="Make real ERP and Shiprocket calls. Also needs OPALCOM_LIVE_ENABLED=1.")
    parser.add_argument("--dry-run", action="store_true", help="Plan only (the default).")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--bookings", type=Path, default=DEFAULT_BOOKINGS)
    parser.add_argument("--details-dir", type=Path, default=DEFAULT_DETAILS)
    parser.add_argument("--price-list", help="ERPNext Item Price list (default from automation_rules.json erp.price_list).")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    if args.live and args.dry_run:
        print(json.dumps({"status": "REFUSED", "reason": "choose --live or --dry-run, not both"}, indent=2))
        return EXIT_REFUSED
    try:
        if args.live:
            require_live(True)
            safe_pause.enforce(ai_halt=halt_signal(ai_status(now_ist().date())))
            owner_decisions.require_d7_ready(dict(os.environ))
    except ApprovalError as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    env = dict(os.environ)
    rules = load_automation_rules()
    price_list = args.price_list or rules.get("erp", {}).get("price_list") or "Standard Selling"
    sr_ids = json.loads(sr.COURIER_IDS.read_text(encoding="utf-8"))["courier_company_id"]
    result = execute_all(args.staging_dir, live=args.live, env=env, sr_transport=sr.http_transport, sr_ids=sr_ids,
                         bookings_path=args.bookings, details_dir=args.details_dir, price_list=price_list,
                         erp_factory=lambda: ErpClient.from_env(env))
    result["status"] = "OK"
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
