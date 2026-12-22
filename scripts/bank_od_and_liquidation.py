"""Bank reconciliation, OD drawing power and dead-stock bundle planner (build spec §8).

Mode bank-od
- Matches NEFT credits in the bank statement against marketplace settlement batches by UTR, then checks the
  amount and the date window. Flags MATCHED, UNMATCHED_CREDIT, DUPLICATE_UTR, AMOUNT_MISMATCH (partial or
  excess), DATE_OUTSIDE_WINDOW and MISSING_PAYOUT.
- Computes the drawing power: 75% of eligible paid stock, plus 80% of receivables aged under 90 days, minus
  unpaid creditors. Every DP result is "ca_verified": false and is labelled as CALCULATED ONLY. It is NOT
  bank-approved drawing power. Source values, exclusions, date basis and the breakdown are shown.

Mode dead-stock
- Finds SKUs unsold for more than 60 days, pairs each with a top-margin bestseller, and proposes a bundle
  or clearance coupon. Only bundles whose blended net margin is at least 20% are proposed. Each bundle is a
  PENDING proposal with composition, stock, pricing assumptions, margin calculation and an expiry date. No
  coupon is published and no price is changed.

Dry-run is the default. Nothing here changes a live price, coupon or bank record.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from approval_store import safe_name, stage_pending
from common import DEFAULT_STAGING_DIR, REPO_ROOT, TWO_PLACES, load_env, now_ist
from config_util import load_automation_rules
from margin_rules import MarginError, dec, net_margin_pct

FIX = REPO_ROOT / "scripts" / "tests" / "fixtures"
BANK_FIXTURE = FIX / "bank_statement_sample.csv"
SETTLE_FIXTURE = FIX / "settlements_sample.csv"
DP_FIXTURE = FIX / "dp_inputs_sample.json"
AGING_FIXTURE = FIX / "inventory_aging_sample.csv"
EXIT_REFUSED = 3
HUNDRED = Decimal(100)


class BankError(RuntimeError):
    pass


def money(value: Decimal) -> str:
    return str(value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP))


def read_csv(path: Path, columns: list[str]) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in columns if c not in (reader.fieldnames or [])]
        if missing:
            raise BankError(f"{path.name} is missing columns: {missing}")
        return [dict(r) for r in reader if any((r.get(c) or "").strip() for c in columns[:1])]


def _date(text: str, field: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise BankError(f"{field} must be YYYY-MM-DD: {text!r}") from None


def reconcile(bank_rows: list[dict], settlements: list[dict], window_days: int) -> dict:
    credits = [r for r in bank_rows if (r.get("credit_inr") or "").strip()]
    utr_counts: dict[str, int] = {}
    for c in credits:
        utr_counts[c["utr"].strip()] = utr_counts.get(c["utr"].strip(), 0) + 1
    settle_by_utr = {s["utr"].strip(): s for s in settlements}
    findings = []
    matched_utrs = set()
    for c in credits:
        utr = c["utr"].strip()
        amount = dec(c["credit_inr"], "credit_inr")
        when = _date(c["txn_date"], "txn_date")
        base = {"utr": utr, "bank_date": c["txn_date"], "bank_amount_inr": money(amount), "description": c["description"]}
        if utr_counts[utr] > 1:
            findings.append({**base, "status": "DUPLICATE_UTR", "detail": f"UTR appears {utr_counts[utr]} times in the statement"})
            if utr in settle_by_utr:
                matched_utrs.add(utr)
            continue
        s = settle_by_utr.get(utr)
        if s is None:
            findings.append({**base, "status": "UNMATCHED_CREDIT", "detail": "no settlement batch carries this UTR"})
            continue
        matched_utrs.add(utr)
        expected = dec(s["amount_inr"], "amount_inr")
        base.update({"settlement_id": s["settlement_id"], "channel": s["channel"], "settlement_amount_inr": money(expected)})
        if abs((when - _date(s["settlement_date"], "settlement_date")).days) > window_days:
            findings.append({**base, "status": "DATE_OUTSIDE_WINDOW", "detail": f"more than {window_days} days from the settlement date"})
        elif amount == expected:
            findings.append({**base, "status": "MATCHED", "detail": "amount and UTR agree"})
        else:
            kind = "partial payout" if amount < expected else "excess payout"
            findings.append({**base, "status": "AMOUNT_MISMATCH", "detail": f"{kind}: difference {money(amount - expected)} INR"})
    for s in settlements:
        if s["utr"].strip() not in utr_counts:
            findings.append({"utr": s["utr"].strip(), "channel": s["channel"], "settlement_id": s["settlement_id"],
                             "settlement_amount_inr": money(dec(s["amount_inr"], "amount_inr")), "status": "MISSING_PAYOUT",
                             "detail": "settlement batch has no matching credit in the statement"})
    summary: dict[str, int] = {}
    for f in findings:
        summary[f["status"]] = summary.get(f["status"], 0) + 1
    return {"findings": findings, "summary": summary}


def drawing_power(inputs: dict, rules: dict) -> dict:
    stock_pct = dec(rules["bank"]["dp_stock_pct"], "dp_stock_pct") / HUNDRED
    recv_pct = dec(rules["bank"]["dp_receivables_pct"], "dp_receivables_pct") / HUNDRED
    max_age = int(rules["bank"]["dp_receivable_max_age_days"])
    included, excluded = [], []
    stock_total = Decimal(0)
    for item in inputs["stock_items"]:
        value = dec(item["value_inr"], "value_inr")
        if item.get("paid") is True and item.get("eligible") is True:
            included.append({"sku_code": item["sku_code"], "value_inr": money(value)})
            stock_total += value
        else:
            excluded.append({"kind": "stock", "sku_code": item["sku_code"], "value_inr": money(value),
                             "reason": item.get("exclusion_reason", "not eligible")})
    recv_total = Decimal(0)
    for r in inputs["receivables"]:
        amount, age = dec(r["amount_inr"], "amount_inr"), int(r["age_days"])
        if age < max_age:
            recv_total += amount
            included.append({"invoice_no": r["invoice_no"], "amount_inr": money(amount), "age_days": age})
        else:
            excluded.append({"kind": "receivable", "invoice_no": r["invoice_no"], "amount_inr": money(amount),
                             "reason": f"aged {age} days, 90 or more"})
    creditors = sum((dec(c["amount_inr"], "creditor amount") for c in inputs["unpaid_creditors"]), Decimal(0))
    raw = stock_total * stock_pct + recv_total * recv_pct - creditors
    dp = max(Decimal(0), raw)
    return {
        "label": "CALCULATED ONLY - NOT BANK-APPROVED DRAWING POWER", "ca_verified": False, "as_of": inputs["as_of"],
        "breakdown": {"eligible_stock_inr": money(stock_total), "stock_advance_pct": str(stock_pct * HUNDRED),
                      "stock_advance_inr": money(stock_total * stock_pct),
                      "eligible_receivables_under_90_inr": money(recv_total), "receivables_advance_pct": str(recv_pct * HUNDRED),
                      "receivables_advance_inr": money(recv_total * recv_pct),
                      "unpaid_creditors_inr": money(creditors), "raw_drawing_power_inr": money(raw),
                      "drawing_power_inr": money(dp), "floored_at_zero": raw < 0},
        "included": included, "excluded": excluded,
        "date_basis": f"receivable age in days as at {inputs['as_of']}",
    }


def dead_stock_bundles(rows: list[dict], rules: dict, as_of: date) -> list[dict]:
    cfg = rules["dead_stock"]
    threshold = int(cfg["unsold_days_threshold"])
    floor = dec(cfg["bundle_net_margin_floor_pct"], "bundle floor")
    cap = int(cfg["bundle_units_cap"])
    items = []
    for r in rows:
        price, cost = dec(r["price_inc_gst"], "price"), dec(r["unit_cost_inr"], "unit_cost")
        fee, gst = dec(r["fee_pct"], "fee_pct"), dec(r["gst_pct"], "gst_pct")
        items.append({"sku_code": r["sku_code"].strip(), "qty": int(r["qty_on_hand"]), "price": price, "cost": cost,
                      "fee": fee, "gst": gst, "days": int(r["days_since_last_sale"]),
                      "margin": net_margin_pct(price, gst, fee, cost)})
    slow = sorted([i for i in items if i["days"] > threshold and i["qty"] > 0], key=lambda i: -i["qty"])
    best = sorted([i for i in items if i["days"] <= threshold and i["qty"] > 0], key=lambda i: -i["margin"])[: int(cfg["top_bestsellers"])]
    proposals = []
    for n, s in enumerate(slow):
        if not best:
            proposals.append({"slow_sku": s["sku_code"], "status": "NO_BESTSELLER", "reason": "no bestseller available to pair"})
            continue
        b = best[n % len(best)]
        units = min(s["qty"], b["qty"], cap)
        proposals.append(_price_bundle(s, b, units, rules, floor, as_of))
    return proposals


SEVERITY_BY_BAND = {0: "info", 1: "warning", 2: "danger"}


def aging_alerts(rows: list[dict], rules: dict, as_of: date) -> list[dict]:
    """FR-21: dead-stock aging alerts at 30, 60 and 90 days since last sale. Read-only; each alert is informational."""
    bands = sorted(int(d) for d in rules["dead_stock"]["aging_alert_days"])
    alerts = []
    for r in rows:
        qty = int(r["qty_on_hand"])
        days = int(r["days_since_last_sale"])
        if qty <= 0 or days < bands[0]:
            continue
        reached = [d for d in bands if days >= d]
        band_idx = len(reached) - 1
        cost = dec(r["unit_cost_inr"], "unit_cost")
        alerts.append({
            "sku_code": r["sku_code"].strip(),
            "days_since_last_sale": days,
            "band_days": reached[-1],
            "severity": SEVERITY_BY_BAND.get(min(band_idx, 2), "danger"),
            "qty_on_hand": qty,
            "value_at_cost_inr": money(cost * qty),
            "as_of": as_of.isoformat(),
        })
    order = {"danger": 0, "warning": 1, "info": 2}
    return sorted(alerts, key=lambda a: (order[a["severity"]], -Decimal(a["value_at_cost_inr"])))


def _price_bundle(s: dict, b: dict, units: int, rules: dict, floor: Decimal, as_of: date) -> dict:
    list_total = s["price"] + b["price"]
    chosen = None
    tried = []
    for step in rules["dead_stock"]["discount_steps_pct"]:
        disc = dec(step, "discount")
        bundle_price = (list_total * (1 - disc / HUNDRED)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        revenue_total, contribution_total = Decimal(0), Decimal(0)
        for item in (s, b):
            share = item["price"] / list_total
            alloc = bundle_price * share
            rev = alloc / (1 + item["gst"] / HUNDRED)
            contribution_total += (rev * (1 - item["fee"] / HUNDRED) - item["cost"]) * units
            revenue_total += rev * units
        blended = contribution_total / revenue_total * HUNDRED
        tried.append({"discount_pct": str(disc), "bundle_price_inc_gst": money(bundle_price), "blended_net_margin_pct": str(blended.quantize(TWO_PLACES))})
        if blended >= floor:
            chosen = {"discount_pct": str(disc), "bundle_price_inc_gst": money(bundle_price), "blended_net_margin_pct": str(blended.quantize(TWO_PLACES))}
    if chosen is None:
        return {"slow_sku": s["sku_code"], "bestseller_sku": b["sku_code"], "status": "REJECTED_BELOW_FLOOR",
                "reason": f"no discount step keeps blended net margin at or above {floor}%", "tried": tried}
    return {
        "slow_sku": s["sku_code"], "bestseller_sku": b["sku_code"], "status": "PROPOSED", "bundle_units": units,
        "composition": [{"sku_code": s["sku_code"], "units_per_bundle": 1, "days_since_last_sale": s["days"], "qty_on_hand": s["qty"]},
                        {"sku_code": b["sku_code"], "units_per_bundle": 1, "net_margin_pct": str(b["margin"].quantize(TWO_PLACES)), "qty_on_hand": b["qty"]}],
        "pricing": {"list_total_inc_gst": money(list_total), **chosen, "allocation": "proportional to list price"},
        "margin_calculation": "per item: ((allocated price / (1+GST)) x (1 - fee%) - unit cost) x units, summed and divided by summed net revenue",
        "tried_steps": tried, "valid_until": (as_of + timedelta(days=int(rules["dead_stock"]["coupon_valid_days"]))).isoformat(),
        "publish": "NOT PUBLISHED - requires owner approval (D8)", "ca_verified": False,
    }


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Bank reconciliation and drawing power (bank-od) and dead-stock bundles (dead-stock). PENDING only.")
    parser.add_argument("--mode", choices=("bank-od", "dead-stock"), required=True)
    parser.add_argument("--bank", type=Path, default=BANK_FIXTURE)
    parser.add_argument("--settlements", type=Path, default=SETTLE_FIXTURE)
    parser.add_argument("--dp-inputs", type=Path, default=DP_FIXTURE)
    parser.add_argument("--aging", type=Path, default=AGING_FIXTURE)
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--as-of", help="YYYY-MM-DD (default: today IST)")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        rules = load_automation_rules(args.rules)
        as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
        stamp = as_of.strftime("%Y%m%d")
        if args.mode == "bank-od":
            bank = read_csv(args.bank, ["txn_date", "description", "debit_inr", "credit_inr", "utr"])
            settle = read_csv(args.settlements, ["channel", "settlement_id", "settlement_date", "amount_inr", "utr"])
            recon = reconcile(bank, settle, int(rules["bank"]["neft_match_window_days"]))
            dp_inputs = json.loads(args.dp_inputs.read_text(encoding="utf-8"))
            dp = drawing_power(dp_inputs, rules)
            staged = stage_pending(args.staging_dir, safe_name(f"bank_od_{stamp}.json", "file"), "bank_od_report",
                                   {"reconciliation": recon, "drawing_power": dp, "ca_verified": False})
            result = {"mode": "bank-od", "status": "PENDING", "dry_run": args.dry_run, "reconciliation": recon,
                      "drawing_power": dp, "file": str(staged)}
        else:
            rows = read_csv(args.aging, ["sku_code", "qty_on_hand", "unit_cost_inr", "price_inc_gst", "gst_pct", "fee_pct", "days_since_last_sale"])
            proposals = dead_stock_bundles(rows, rules, as_of)
            files = []
            for p in proposals:
                if p["status"] == "PROPOSED":
                    name = safe_name(f"dead_stock_bundle_{p['slow_sku']}_{p['bestseller_sku']}_{stamp}.json", "bundle file")
                    files.append(str(stage_pending(args.staging_dir, name, "dead_stock_bundle_proposal", p)))
            result = {"mode": "dead-stock", "status": "PENDING", "dry_run": args.dry_run, "proposals": proposals, "files": files}
    except (BankError, MarginError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
