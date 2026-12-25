"""B2B wholesale credit control and overdue AR guard (dry-run). Audits customers against credit limits, open sales
orders and aging invoices. Stages HOLD_DISPATCH proposals that need a promoter override, plus polite payment-reminder
drafts.

Dry-run only. No order is held or released in ERPNext, and no message is sent. Holds and drafts are PENDING under D8.
Hold release needs an explicit promoter override. --live exits 3 (CLAUDE.md §2A, D8).

Rules:
  exposure = outstanding invoices + open order value (status TO_DISPATCH)
  breach   = exposure > credit_limit_inr  -> HOLD on that customer's open orders (CREDIT_LIMIT_BREACH)
  overdue  = days past due > 30 on any invoice -> HOLD on open orders (OVERDUE_30PLUS)
  aging buckets use days past due: 0-30 (including not yet due), 31-60, 61-90, 90+
  reminder tier: 1-30 days overdue GENTLE, 31-60 FIRM, over 60 ESCALATE (promoter reviews before sending)
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
HOLD_STATUS = "PENDING_OVERRIDE"
LIVE_REFUSAL = "live hold or send is not built: ERPNext dispatch holds and customer messages stay refused (CLAUDE.md §2A, D8)."
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "growth_ops" / "b2b"
STAGING_ROOT = DEFAULT_STAGING_DIR
OVERDUE_HOLD_DAYS = 30
Q2 = Decimal("0.01")


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(Q2, rounding=ROUND_HALF_UP)


def bucket(days_past_due: int) -> str:
    if days_past_due <= 30:
        return "0-30"
    if days_past_due <= 60:
        return "31-60"
    if days_past_due <= 90:
        return "61-90"
    return "90+"


def reminder_tier(days_past_due: int) -> str | None:
    if days_past_due <= 0:
        return None
    if days_past_due <= 30:
        return "GENTLE"
    if days_past_due <= 60:
        return "FIRM"
    return "ESCALATE"


def reminder_text(tier: str, name: str, invoice_id: str, amount: Decimal, due: str) -> str:
    base = f"Dear {name}, a friendly note that invoice {invoice_id} for INR {amount} was due on {due}."
    if tier == "GENTLE":
        return base + " Could you please arrange payment at your earliest convenience? Thank you."
    if tier == "FIRM":
        return base + " The invoice is now more than 30 days past due. Please arrange payment this week so that " \
                      "further orders are not held."
    return base + " This invoice needs urgent attention. Please contact us today to agree a payment date."


def analyse(customers: list[dict], orders: list[dict], invoices: list[dict], as_of: date) -> dict:
    by_cust = {c["customer_id"]: c for c in customers}
    holds, aging, reminders = [], [], []
    for cust in customers:
        cid = cust["customer_id"]
        limit = money(cust["credit_limit_inr"])
        open_orders = [o for o in orders if o["customer_id"] == cid and o["status"] == "TO_DISPATCH"]
        inv = [i for i in invoices if i["customer_id"] == cid]
        outstanding = sum((money(i["outstanding_inr"]) for i in inv), Decimal("0"))
        order_value = sum((money(o["order_value_inr"]) for o in open_orders), Decimal("0"))
        exposure = money(outstanding + order_value)
        reasons = []
        if exposure > limit:
            reasons.append("CREDIT_LIMIT_BREACH")
        buckets: dict[str, str] = {}
        for i in inv:
            dpd = (as_of - date.fromisoformat(i["due_date"])).days
            b = bucket(dpd)
            buckets[i["invoice_id"]] = b
            if dpd > OVERDUE_HOLD_DAYS and "OVERDUE_30PLUS" not in reasons:
                reasons.append("OVERDUE_30PLUS")
            tier = reminder_tier(dpd)
            if tier:
                amount = money(i["outstanding_inr"])
                text = reminder_text(tier, cust["customer_name"], i["invoice_id"], amount, i["due_date"])
                reminders.append({"customer_id": cid, "invoice_id": i["invoice_id"], "days_past_due": dpd, "tier": tier,
                                  "amount_inr": str(amount), "status": STATUS, "channels": {
                                      "whatsapp": {"to": cust["phone"], "text": text},
                                      "email": {"to": cust["email"], "subject": f"Payment reminder: {i['invoice_id']}",
                                                "body": text}},
                                  "review_flags": ["ESCALATE: promoter reviews before any message"] if tier == "ESCALATE" else []})
        for o in open_orders:
            if reasons:
                holds.append({"order_id": o["order_id"], "customer_id": cid, "order_value_inr": str(money(o["order_value_inr"])),
                              "reasons": list(reasons), "status": HOLD_STATUS,
                              "override_required": "promoter must approve release (D8)"})
        aging.append({"customer_id": cid, "customer_name": cust["customer_name"], "credit_limit_inr": str(limit),
                      "outstanding_inr": str(money(outstanding)), "open_order_value_inr": str(money(order_value)),
                      "exposure_inr": str(exposure), "headroom_inr": str(money(limit - exposure)),
                      "invoice_buckets": buckets, "reasons": reasons})
    return {"holds": holds, "aging": aging, "reminders": reminders}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="B2B credit and overdue AR guard (dry-run; D8 holds need override).")
    parser.add_argument("--dry-run", action="store_true", help="Calculate and stage PENDING holds and drafts (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: no ERPNext holds and no customer messages.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    d = args.input_dir
    result = analyse(read_csv(d / "customers.csv"), read_csv(d / "open_orders.csv"), read_csv(d / "invoices.csv"), as_of)
    packet = {"packet": "b2b_credit", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run", "live_effect": "none",
              "warnings": ["No order is held in ERPNext and no message is sent. Holds need a promoter override (D8).",
                           "Aging buckets and reminder tiers are planning defaults pending owner review."],
              "holds": result["holds"], "aging": result["aging"], "reminders": result["reminders"],
              "hold_count": len(result["holds"]), "reminder_count": len(result["reminders"])}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"b2b_credit_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "holds": len(result["holds"]),
                      "reminders": len(result["reminders"])}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
