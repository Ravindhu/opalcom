"""Gateway (Razorpay-style) CSV adapter and settlement / bank reconciler for direct webstore sales.

Dry-run only. Reads CSV fixtures or an input folder and writes a report to data/staging_approvals/. It never writes to
ERPNext, the bank or the GST portal (CLAUDE.md §2A, D8). Gateway amounts are in paise and are converted to rupees here.

Rules:
- Only `captured` and `refunded` payments are included. Other statuses are skipped and counted.
- A payment is in the period when its capture or its refund falls in the period.
- `notes` is a JSON object with optional `state` (name, mapped to a code in gst_rules.json) and `gstin`.
  A missing state is assumed to be the supplier state and flagged `state_assumed`.
- GSTIN first two digits must equal the place-of-supply code. A mismatch is a warning and the row is kept for review.
- A refund in the period for a payment captured in an earlier month is flagged for a credit note in this period.
  The filed original is never amended (CLAUDE.md §3A.3).
- Settlement check: expected net = sum(amount - fee - tax - refund) per settlement id, against the settlement amount.
- Bank check: each settlement UTR is matched to a bank credit, within the ₹1.00 tolerance.
"""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gst_filing_prep as gfp  # noqa: E402
from utr_match import index_bank  # noqa: E402
from gst_filing_prep import CA_WARNING, STATUS, money, read_csv, validate_period, write_csv, write_json  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "gateway"
STAGING_ROOT = REPO_ROOT / "data" / "staging_approvals"
INCLUDED = ("captured", "refunded")
TOL = Decimal("1.00")  # gateway rule (documented above); the matcher takes the tolerance as a parameter
EXIT_REFUSED = 3
LIVE_REFUSAL = ("live gateway API pulls and bank writes are not built. This reconciler runs on CSV fixtures or an "
                "input folder only (use --dry-run).")


def paise_to_inr(value: str) -> Decimal:
    return money(Decimal((value or "").strip() or "0") / 100)


def in_period(ts: str, period: str) -> bool:
    return bool(ts) and ts.strip()[:7] == period


def parse_notes(raw: str) -> dict:
    raw = (raw or "").strip()
    if not raw:
        return {}
    data = json.loads(raw)  # ValueError on malformed JSON
    if not isinstance(data, dict):
        raise ValueError("notes must be a JSON object")
    return data


def adapt_payments(rows: list[dict], period: str, rules: dict) -> dict:
    """Return included sales rows, exceptions and a count of skipped statuses."""
    state_codes = rules["state_codes"]
    supplier_state = rules["supplier_state_code"]
    sales, exceptions, skipped = [], [], 0
    for r in rows:
        status = r["status"].strip().lower()
        if status not in INCLUDED:
            skipped += 1
            continue
        created, refunded_at = r["created_at"].strip(), r.get("refund_created_at", "").strip()
        if not (in_period(created, period) or in_period(refunded_at, period)):
            continue
        pid = r["payment_id"].strip()
        try:
            notes = parse_notes(r.get("notes", ""))
        except ValueError as exc:
            exceptions.append({"payment_id": pid, "reason": f"NOTES_UNPARSEABLE: {exc}"})
            continue
        state_name = str(notes.get("state", "")).strip()
        gstin = str(notes.get("gstin", "")).strip().upper()
        warnings = []
        if state_name:
            if state_name not in state_codes:
                exceptions.append({"payment_id": pid, "reason": f"STATE_NAME_UNKNOWN: {state_name!r} not in state_codes"})
                continue
            place, state_assumed = state_codes[state_name], False
        else:
            place, state_assumed = supplier_state, True
            warnings.append("STATE_ASSUMED: notes carry no state; supplier state used (CA to confirm)")
        if gstin and gstin[:2] != place:
            warnings.append(f"GSTIN_STATE_MISMATCH: GSTIN starts {gstin[:2]} but place of supply is {place}")
        gross = paise_to_inr(r["amount_paise"])
        fee = paise_to_inr(r["fee_paise"])
        tax = paise_to_inr(r["tax_paise"])
        refund = paise_to_inr(r.get("amount_refunded_paise", "0"))
        credit_note = bool(refund > 0 and in_period(refunded_at, period) and not in_period(created, period))
        if credit_note:
            warnings.append("PRIOR_MONTH_REFUND: issue a credit note in this period; do not amend the filed original")
        sales.append({"payment_id": pid, "created_at": created, "status": status, "method": r["method"].strip(),
                      "settlement_id": r.get("settlement_id", "").strip(), "place_of_supply": place,
                      "state_assumed": state_assumed, "buyer_gstin": gstin, "gross_inr": gross, "fee_inr": fee,
                      "tax_inr": tax, "refund_inr": refund, "net_inr": money(gross - fee - tax - refund),
                      "credit_note_required": credit_note, "warnings": " | ".join(warnings)})
    return {"sales": sales, "exceptions": exceptions, "skipped_status": skipped}


def reconcile(sales: list[dict], settlements: list[dict], bank: list[dict]) -> dict:
    """Settlement net vs payments, and settlement UTR vs bank credit. Any variance above the tolerance, a settlement
    with no bank credit, and a bank credit with no settlement are REVIEW items. Nothing is auto-corrected."""
    by_set: dict[str, Decimal] = {}
    for s in sales:
        if s["settlement_id"]:
            by_set[s["settlement_id"]] = by_set.get(s["settlement_id"], Decimal("0")) + s["net_inr"]
    indexed, bank_dupes = index_bank(bank, "utr", "credit_inr")
    bank_by_utr = {utr: row["credit_inr"] for utr, row in indexed.items()}
    settlement_utrs = {x["utr"].strip() for x in settlements}
    rows, orphan = [], sorted({s["settlement_id"] for s in sales if s["settlement_id"]}
                              - {x["settlement_id"].strip() for x in settlements})
    for st in settlements:
        sid, utr = st["settlement_id"].strip(), st["utr"].strip()
        amount = money(st["amount_inr"])
        expected = money(by_set.get(sid, Decimal("0")))
        settle_var = money(amount - expected)
        bank_credit = bank_by_utr.get(utr)
        bank_var = None if bank_credit is None else money(bank_credit - amount)
        problems = []
        if abs(settle_var) > TOL:
            problems.append(f"SETTLEMENT_VARIANCE {settle_var}: payments do not net to the settlement amount")
        if bank_credit is None:
            problems.append("BANK_UNMATCHED: no bank credit carries this UTR")
        elif abs(bank_var) > TOL:
            problems.append(f"BANK_VARIANCE {bank_var}: bank credit differs from the settlement amount")
        rows.append({"settlement_id": sid, "channel": st.get("channel", "").strip() or "gateway",
                     "settled_on": st["settled_on"].strip(), "utr": utr,
                     "payment_count": sum(1 for s in sales if s["settlement_id"] == sid),
                     "expected_net_inr": expected, "settlement_amount_inr": amount, "settlement_variance_inr": settle_var,
                     "bank_credit_inr": bank_credit, "bank_variance_inr": bank_var,
                     "status": "OK" if not problems else "REVIEW", "detail": "; ".join(problems) or "matched"})
    bank_only = []
    for b in bank:
        utr = b["utr"].strip()
        if utr not in settlement_utrs:
            credit = money(b["credit_inr"])
            bank_only.append({"utr": utr, "txn_date": b.get("txn_date", "").strip(), "credit_inr": credit,
                              "status": "REVIEW", "detail": "UNMATCHED_BANK_CREDIT: no settlement statement carries this UTR"})
    return {"rows": rows, "orphan_settlement_ids": orphan, "bank_only": bank_only, "duplicate_bank_utrs": bank_dupes}


def run_gateway(period: str, *, input_dir: Path, output_dir: Path, rules: dict) -> dict:
    validate_period(period)
    yyyymm = period.replace("-", "")
    adapted = adapt_payments(read_csv(input_dir / f"gateway_payments_{period}.csv"), period, rules)
    recon = reconcile(adapted["sales"], read_csv(input_dir / f"gateway_settlements_{period}.csv"),
                      read_csv(input_dir / f"gateway_bank_credits_{period}.csv"))
    exceptions = adapted["exceptions"] + [{"payment_id": sid, "reason": "SETTLEMENT_NOT_IN_FILE: payments carry a settlement id absent from the settlements file"}
                                          for sid in recon["orphan_settlement_ids"]]
    warnings = [s["payment_id"] + ": " + s["warnings"] for s in adapted["sales"] if s["warnings"]]
    review_items = [r for r in recon["rows"] if r["status"] == "REVIEW"] + recon["bank_only"]
    fee_gst = money(sum(s["tax_inr"] for s in adapted["sales"]))
    output_dir.mkdir(parents=True, exist_ok=True)
    head = {"period": period, "status": STATUS, "ca_verified": False, "warning": CA_WARNING, "live_effect": "none"}
    summary = {**head, "payments_included": len(adapted["sales"]), "payments_skipped_status": adapted["skipped_status"],
               "exceptions": exceptions, "warnings": warnings,
               "settlements": {r["settlement_id"]: r["status"] for r in recon["rows"]},
               "bank_only_credits": recon["bank_only"], "review_items": len(review_items),
               "gateway_fee_gst_candidate_inr": fee_gst,
               "gateway_fee_gst_note": "Candidate ITC on gateway fees and GST. CA to confirm before booking."}
    write_csv(output_dir / f"gateway_sales_{yyyymm}.csv", adapted["sales"] or [{"status": "NONE"}])
    write_csv(output_dir / f"gateway_recon_{yyyymm}.csv", recon["rows"] or [{"status": "NONE"}])
    write_json(output_dir / f"gateway_summary_{yyyymm}.json", summary)
    return summary


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gateway CSV adapter and settlement/bank reconciler (dry-run only).")
    parser.add_argument("--period", required=True, help="YYYY-MM, for example 2026-12")
    parser.add_argument("--dry-run", action="store_true", help="Fixtures or the input folder only (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: live gateway and bank reads are not built.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    period = validate_period(args.period)
    out_dir = args.output_dir or (STAGING_ROOT / f"gateway_recon_{period.replace('-', '')}")
    summary = run_gateway(period, input_dir=args.input_dir, output_dir=out_dir, rules=gfp.load_rules())
    print(json.dumps(gfp.jsonable({"status": STATUS, "ca_verified": False, "period": period, "output": str(out_dir),
                                   "payments_included": summary["payments_included"],
                                   "exceptions": len(summary["exceptions"]), "settlements": summary["settlements"]}), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
