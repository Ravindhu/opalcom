"""Razorpay settlement and bank reconciler (dry-run).

Reads Razorpay payment and settlement CSV fixtures (B2C webshop, B2B payment links, refunds, chargebacks) and bank credit
lines. For each settlement it splits the amounts into:
  gross customer collections      (credited to the Razorpay Clearing account)
  refunds and lost chargebacks    (debited to the Razorpay Clearing account)
  payment gateway MDR fee         (Payment Gateway Charges)
  GST on the gateway fee          (18%; IGST when the gateway GSTIN state differs from the supplier state, otherwise CGST and
                                   SGST; Input GST ledgers; ca_verified false, D9)
  net bank payout                 (matched to a bank credit by UTR)

Checks: settlement net against the stated amount, GST on fee against 18% (tolerance ₹0.50), UTR match to bank, and a penny
variance above ₹0.50. Open disputes are reported as exposure and are not deducted.

Staged output: ERPNext Journal Entry payloads (one per settlement) and Payment Entry payloads (one per B2B payment link).
Both stay PENDING (D8) and ca_verified false (D9). Nothing is posted to ERPNext, the bank, or the GST portal.

The gateway GSTIN comes from data/company_profile.json (key gateway_gstin, git-ignored) or --profile. Only its state code is
used. The GSTIN itself is never written to the output. A missing or placeholder value blocks the GST split.

Overlap: reconcile_settlements.py already checks the webstore gateway CSV in paise. This module adds the Razorpay split,
Journal Entry and Payment Entry payloads, and the UTR match to the bank.

Dry-run only. --live exits 3 (CLAUDE.md §2A, D8, D9).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402
from utr_match import index_bank, match_utrs  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = ("live Razorpay API pulls, bank writes and ERPNext postings are not built. This reconciler runs on CSV fixtures "
                "or an input folder only (use --dry-run). CLAUDE.md §2A, D8, D9.")
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "recon"
RULES_PATH = REPO_ROOT / "scripts" / "config" / "cash_returns_rules.json"
GST_RULES_PATH = REPO_ROOT / "scripts" / "config" / "gst_rules.json"
DEFAULT_PROFILE = REPO_ROOT / "data" / "company_profile.json"
STAGING_ROOT = DEFAULT_STAGING_DIR
CENT = Decimal("0.01")
ZERO = Decimal("0")
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]$")
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
BLOCKING = {"NET_MISMATCH", "GST_RATE_MISMATCH", "GST_SPLIT_BLOCKED"}


class ReconError(RuntimeError):
    pass


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def paise(value) -> Decimal:
    raw = (value or "").strip() or "0"
    return (Decimal(raw) / 100).quantize(CENT, rounding=ROUND_HALF_UP)


def load_rules() -> dict:
    cfg = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    if cfg.get("ca_verified") is not False:
        raise ReconError("cash_returns_rules.json must carry ca_verified false (D9)")
    r = cfg["razorpay"]
    supplier = json.loads(GST_RULES_PATH.read_text(encoding="utf-8"))["supplier_state_code"]
    return {"tolerance": Decimal(r["penny_tolerance_inr"]), "gst_rate_pct": Decimal(r["gst_on_fee_pct"]),
            "accounts": r["accounts"], "supplier_state": supplier}


def load_provider_state(path: Path) -> tuple[str | None, str]:
    """Return (gateway state code, status). The GSTIN itself is never returned."""
    if not path.exists():
        return None, "BLOCKED_PROFILE_ABSENT"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None, "BLOCKED_PROFILE_UNREADABLE"
    value = str(data.get("gateway_gstin", "")).strip()
    if not value or value.startswith(("CHANGE_ME", "[REPLACE", "TODO")):
        return None, "BLOCKED_GSTIN_NOT_CONFIGURED"
    if not GSTIN_RE.match(value):
        return None, "BLOCKED_GSTIN_FORMAT"
    return value[:2], "OK"


def split_gst(tax: Decimal, provider_state: str, supplier_state: str) -> dict:
    if provider_state == supplier_state:
        cgst = (tax / 2).quantize(CENT, rounding=ROUND_HALF_UP)
        return {"type": "CGST_SGST", "igst": "0.00", "cgst": str(cgst), "sgst": str(tax - cgst)}
    return {"type": "IGST", "igst": str(tax), "cgst": "0.00", "sgst": "0.00"}


def settle_one(settlement: dict, payments: list[dict], bank_by_utr: dict, rules: dict, provider_state: str | None,
               profile_status: str) -> tuple[dict, dict]:
    tol = rules["tolerance"]
    gross = sum((paise(p["amount_paise"]) for p in payments), ZERO)
    fee = sum((paise(p["fee_paise"]) for p in payments), ZERO)
    tax = sum((paise(p["tax_paise"]) for p in payments), ZERO)
    refunds = sum((paise(p["refund_paise"]) for p in payments), ZERO)
    chargebacks = sum((paise(p["dispute_amount_paise"]) for p in payments if p["dispute_status"] == "LOST"), ZERO)
    open_exposure = sum((paise(p["dispute_amount_paise"]) for p in payments if p["dispute_status"] == "OPEN"), ZERO)
    expected_gst = (fee * rules["gst_rate_pct"] / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    net = gross - refunds - chargebacks - fee - tax
    stated = paise(settlement["amount_paise"])
    exceptions: list[dict] = []
    if abs(stated - net) > tol:
        exceptions.append({"code": "NET_MISMATCH", "detail": f"stated {stated} vs computed {net}"})
    if abs(expected_gst - tax) > tol:
        exceptions.append({"code": "GST_RATE_MISMATCH", "detail": f"18% of fee {expected_gst} vs posted {tax}"})
    bank = bank_by_utr.get(settlement["utr"].strip())
    bank_credit = money(bank["credit_inr"]) if bank else None
    if bank is None:
        exceptions.append({"code": "UNMATCHED_UTR", "detail": "no bank credit with this UTR"})
    elif abs(stated - bank_credit) > tol:
        exceptions.append({"code": "PENNY_VARIANCE", "detail": f"settlement {stated} vs bank {bank_credit}"})
    if open_exposure > 0:
        exceptions.append({"code": "OPEN_DISPUTE_EXPOSURE", "detail": f"{open_exposure} open, not deducted"})
    split = None
    if profile_status == "OK" and provider_state is not None:
        split = split_gst(tax, provider_state, rules["supplier_state"])
    else:
        exceptions.append({"code": "GST_SPLIT_BLOCKED", "detail": profile_status})

    accounts = rules["accounts"]
    lines = [{"account": accounts["clearing"], "credit": str(gross)}]
    if refunds + chargebacks > 0:
        lines.append({"account": accounts["clearing"], "debit": str(refunds + chargebacks)})
    lines.append({"account": accounts["gateway_charges"], "debit": str(fee)})
    if split is None:
        lines.append({"account": "UNRESOLVED_GST_SPLIT", "debit": str(tax)})
    elif split["type"] == "IGST":
        lines.append({"account": accounts["input_igst"], "debit": split["igst"]})
    else:
        lines.append({"account": accounts["input_cgst"], "debit": split["cgst"]})
        lines.append({"account": accounts["input_sgst"], "debit": split["sgst"]})
    lines.append({"account": accounts["bank"], "debit": str(net)})
    total_dr = sum((Decimal(l.get("debit", "0")) for l in lines), ZERO)
    total_cr = sum((Decimal(l.get("credit", "0")) for l in lines), ZERO)
    codes = {e["code"] for e in exceptions}
    je = {"doctype": "Journal Entry", "voucher_type": "Journal Entry", "posting_date": settlement["settled_on"],
          "user_remark": f"Razorpay settlement {settlement['settlement_id']} (UTR {settlement['utr']})",
          "accounts": lines, "total_debit": str(total_dr), "total_credit": str(total_cr),
          "balanced": total_dr == total_cr, "_submit": "NOT_SUBMITTED", "ca_verified": False,
          "status": "BLOCKED" if codes & BLOCKING else STATUS}
    record = {"settlement_id": settlement["settlement_id"], "settled_on": settlement["settled_on"],
              "utr": settlement["utr"], "payment_count": len(payments),
              "gross_inr": str(gross), "refunds_inr": str(refunds), "chargebacks_inr": str(chargebacks),
              "mdr_fee_inr": str(fee), "gst_on_fee_inr": str(tax), "gst_expected_inr": str(expected_gst),
              "gst_split": split, "net_computed_inr": str(net), "net_stated_inr": str(stated),
              "bank_credit_inr": str(bank_credit) if bank_credit is not None else None,
              "bank_variance_inr": str(stated - bank_credit) if bank_credit is not None else None,
              "exceptions": exceptions, "status": je["status"]}
    return record, je


def analyse(payments: list[dict], settlements: list[dict], bank_rows: list[dict], rules: dict, provider_state: str | None,
            profile_status: str) -> dict:
    nonzero = [b for b in bank_rows if (b.get("credit_inr") or "").strip() not in ("", "0", "0.00")]
    bank_by_utr, bank_dupes = index_bank(nonzero, "utr", "credit_inr")
    settlement_utrs = {s["utr"].strip() for s in settlements}
    by_settlement: dict[str, list[dict]] = {}
    for p in payments:
        by_settlement.setdefault(p["settlement_id"].strip(), []).append(p)
    records, journals, payment_entries = [], [], []
    for s in settlements:
        rec, je = settle_one(s, by_settlement.get(s["settlement_id"].strip(), []), bank_by_utr, rules, provider_state,
                             profile_status)
        records.append(rec)
        journals.append(je)
    for p in payments:
        if p["channel"].strip() != "B2B_PAYMENT_LINK":
            continue
        gross = paise(p["amount_paise"])
        ref = p["invoice_ref"].strip()
        payment_entries.append({
            "doctype": "Payment Entry", "payment_type": "Receive", "party_type": "Customer",
            "party": p["customer_code"].strip(), "paid_to": rules["accounts"]["clearing"],
            "paid_amount": str(gross), "received_amount": str(gross), "reference_payment_id": p["payment_id"].strip(),
            "references": [{"reference_doctype": "Sales Invoice", "reference_name": ref, "allocated_amount": str(gross)}]
            if ref else [],
            "status": STATUS if ref else "BLOCKED", "_submit": "NOT_SUBMITTED", "ca_verified": False,
            "note": "gateway fee and GST are posted in the settlement JE, not here"
            if ref else "no invoice reference on the payment link"})
    unmatched_bank = [{"txn_date": b["txn_date"], "utr": b["utr"].strip(), "credit_inr": money(b["credit_inr"]),
                       "description": b["description"]}
                      for b in bank_rows if "RAZORPAY" in b["description"].upper()
                      and b["utr"].strip() not in settlement_utrs]
    totals = {k: str(sum((Decimal(r[f]) for r in records), ZERO)) for k, f in
              (("gross_inr", "gross_inr"), ("mdr_fee_inr", "mdr_fee_inr"), ("gst_on_fee_inr", "gst_on_fee_inr"),
               ("net_stated_inr", "net_stated_inr"))}
    counts = {"settlements": len(records), "journal_entries_pending": sum(j["status"] == STATUS for j in journals),
              "journal_entries_blocked": sum(j["status"] == "BLOCKED" for j in journals),
              "payment_entries": len(payment_entries), "unmatched_bank_lines": len(unmatched_bank)}
    utr_view = match_utrs([s["utr"] for s in settlements], bank_by_utr)
    return {"records": records, "journals": journals, "payment_entries": payment_entries,
            "unmatched_bank_lines": unmatched_bank, "totals": totals, "counts": counts,
            "utr_match": utr_view, "duplicate_bank_utrs": bank_dupes}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Razorpay settlement and bank reconciler (dry-run; D8 PENDING, D9).")
    parser.add_argument("--dry-run", action="store_true", help="Stage PENDING payloads (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: nothing is posted or pulled by this script.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--period", default="2026-12", help="Settlement period YYYY-MM (selects the input file names).")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE, help="Company profile with gateway_gstin.")
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    if not PERIOD_RE.match(args.period):
        raise ReconError(f"period must be YYYY-MM, got {args.period!r}")
    as_of = now_ist().date() if args.as_of is None else date.fromisoformat(args.as_of)
    rules = load_rules()
    provider_state, profile_status = load_provider_state(args.profile)
    payments = read_csv(args.input_dir / f"razorpay_payments_{args.period}.csv")
    settlements = read_csv(args.input_dir / f"razorpay_settlements_{args.period}.csv")
    bank_rows = read_csv(args.input_dir / f"bank_credits_{args.period}.csv")
    result = analyse(payments, settlements, bank_rows, rules, provider_state, profile_status)
    digest = []
    for r in result["records"]:
        split = r["gst_split"]
        split_txt = f"{split['type']} INR {r['gst_on_fee_inr']}" if split else "GST split BLOCKED"
        digest.append(f"{r['settlement_id']}: gross INR {r['gross_inr']}, MDR INR {r['mdr_fee_inr']}, {split_txt}, "
                      f"net INR {r['net_computed_inr']} ({r['status']}).")
    for u in result["unmatched_bank_lines"]:
        digest.append(f"Unmatched bank credit {u['utr']} INR {u['credit_inr']} (no settlement).")
    packet = {"packet": "razorpay_recon", "as_of": as_of.isoformat(), "period": args.period, "status": STATUS,
              "ca_verified": False, "mode": "dry-run", "live_effect": "none",
              "gateway_state_code": provider_state, "gateway_gstin_status": profile_status,
              "supplier_state_code": rules["supplier_state"],
              "warnings": ["Nothing is posted to ERPNext or the bank. Each JE and Payment Entry needs promoter approval (D8).",
                           "D9: GST on gateway fee and the ITC treatment are a CA item. ca_verified stays false.",
                           "ERPNext account names are placeholders (cash_returns_rules.json unverified_items).",
                           "The gateway GSTIN is read from the git-ignored profile; only its state code is shown."],
              "counts": result["counts"], "totals": result["totals"], "settlements": result["records"],
              "journal_entries": result["journals"], "payment_entries": result["payment_entries"],
              "unmatched_bank_lines": result["unmatched_bank_lines"], "digest_lines": digest}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"razorpay_recon_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "counts": result["counts"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
