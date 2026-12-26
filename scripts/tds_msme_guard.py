"""Monthly TDS challan guard (194C / 194J) and MSME Section 43B(h) payment priority.

STRUCTURAL TEMPLATE. Rates, due-date rules and TDS base are pending CA sign-off
(CLAUDE.md §2D, context.md §1 D9). This script makes no tax determination.

Dry-run only. Writes PENDING proposals: TDS_CHALLAN and AP_BATCH.

Input CSV columns
  required: invoice_no, invoice_date (YYYY-MM-DD), taxable_amount, gross_amount
  optional: supplier, msme_type (Micro|Small|Medium|Non-MSME), tds_section (194C|194J|NONE),
            payee_type (INDIVIDUAL_HUF|OTHER), paid_date (YYYY-MM-DD; blank = unpaid),
            acceptance_date (YYYY-MM-DD; reference date for MSME days, else invoice_date),
            written_agreement (YES|NO; blank = NO, so the 15-day limit applies)

Logic
  - TDS is computed on taxable_amount for each invoice with tds_section != NONE.
  - TDS is counted in the month of paid_date (deduction at payment). Unpaid TDS is an estimate.
  - Challan for month M: ready-by 3rd of M+1 (internal), due 7th of M+1.
    March deductions: due 30 April (CA to confirm).
  - Unpaid invoices are ordered: Micro/Small first (oldest first). Medium and Non-MSME
    share the next rank, oldest first. Medium is flagged for CA review and is not
    auto-prioritised.
  - Days outstanding run from the reference date: acceptance_date if present, else invoice_date.
  - MSME status by days outstanding (thresholds in config/tds_msme_rules.json):
    WITHIN_TERMS < 35 <= APPROACHING < 40 <= PRIORITY_NOW < 45 <= BREACH.
  - Legal payment limit (MSMED Act, CA to confirm): 45 days with a written agreement,
    15 days without. Items past their limit get legal_limit_exceeded = true.
  - Output carries a warning while config/tds_msme_rules.json has ca_verified = false.

Usage:
  python3 tds_msme_guard.py --input data/imports/payables.csv [--as-of 2026-12-18] [--staging-dir DIR]
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from common import DEFAULT_STAGING_DIR, TWO_PLACES, new_run_id, now_ist, parse_money, write_pending_proposal

HERE = Path(__file__).resolve().parent
DEFAULT_RULES = HERE / "config" / "tds_msme_rules.json"
REQUIRED_COLUMNS = ["invoice_no", "invoice_date", "taxable_amount", "gross_amount"]
# Medium shares the rank with OTHER: flagged for CA review, never auto-prioritised.
# This guard accrues TDS on UNPAID invoices only. tds_compliance_packet totals PAID deductions by period. The two do not add.
ACCRUAL_VIEW = ("UNPAID payables with a TDS section only. Deductions on PAID invoices are in "
                "tds_compliance_packet (by period). Invoices tagged NONE carry no TDS here; their value is in "
                "unpaid_section_none_gross_inr.")
CLASS_RANK = {"MSME_43BH": 0, "MEDIUM_CA_REVIEW": 1, "OTHER": 1}


def parse_iso(value: str) -> date:
    return datetime.strptime(value.strip(), "%Y-%m-%d").date()


def challan_dates(year: int, month: int) -> tuple[date, date]:
    """Return (ready_by, due) for TDS deducted in the given year and month."""
    if month == 12:
        next_year, next_month = year + 1, 1
    else:
        next_year, next_month = year, month + 1
    due = date(next_year, 4, 30) if month == 3 else date(next_year, next_month, 7)
    ready_by = date(next_year, next_month, 3)
    return ready_by, due


def tds_amount(base: Decimal, section: str, payee_type: str, rates: dict) -> Decimal:
    table = rates.get(section)
    if table is None:
        raise ValueError(f"no TDS rate configured for section {section}")
    rate = table.get(payee_type) or table.get("OTHER")
    if rate is None:
        raise ValueError(f"no TDS rate for {section}/{payee_type}")
    return (base * Decimal(rate)).quantize(TWO_PLACES)


def msme_status(days: int, rules: dict) -> str:
    if days >= rules["msme_breach_day"]:
        return "BREACH"
    if days >= rules["msme_priority_day"]:
        return "PRIORITY_NOW"
    if days >= rules["msme_warn_day"]:
        return "APPROACHING"
    return "WITHIN_TERMS"


def analyse(rows: list[dict[str, str]], as_of: date, rules: dict) -> dict:
    exceptions: list[dict] = []
    deducted: dict[tuple[int, int], dict[str, Decimal]] = {}
    accrued = Decimal("0.00")
    accrued_by_section: dict[str, Decimal] = {}
    none_unpaid_gross = Decimal("0.00")
    items: list[dict] = []

    for line_no, row in enumerate(rows, start=2):
        invoice_no = (row.get("invoice_no") or "").strip()
        try:
            if not invoice_no:
                raise ValueError("invoice_no is empty")
            inv_date = parse_iso(row["invoice_date"])
            ack_text = (row.get("acceptance_date") or "").strip()
            ref_date = parse_iso(ack_text) if ack_text else inv_date
            ref_source = "acceptance_date" if ack_text else "invoice_date"
            agreement = (row.get("written_agreement") or "NO").strip().upper() == "YES"
            taxable = parse_money(row["taxable_amount"], "taxable_amount")
            gross = parse_money(row["gross_amount"], "gross_amount")
            section = (row.get("tds_section") or "NONE").strip().upper()
            payee = (row.get("payee_type") or "OTHER").strip().upper()
            msme_type = (row.get("msme_type") or "Non-MSME").strip()
            paid_text = (row.get("paid_date") or "").strip()
            paid = parse_iso(paid_text) if paid_text else None

            tds = Decimal("0.00")
            if section != "NONE":
                tds = tds_amount(taxable, section, payee, rules["tds_rates"])

            if paid is not None:
                if tds:
                    bucket = deducted.setdefault((paid.year, paid.month), {})
                    bucket[section] = bucket.get(section, Decimal("0.00")) + tds
                continue

            accrued += tds
            if section != "NONE":
                accrued_by_section[section] = accrued_by_section.get(section, Decimal("0.00")) + tds
            else:
                none_unpaid_gross += gross
            days = (as_of - ref_date).days
            is_msme = msme_type in ("Micro", "Small", "Medium")
            if msme_type in ("Micro", "Small"):
                cls, status = "MSME_43BH", msme_status(days, rules)
            elif msme_type == "Medium":
                cls, status = "MEDIUM_CA_REVIEW", msme_status(days, rules)
            else:
                cls, status = "OTHER", "NOT_MSME"

            legal_limit = rules["agreement_days_limit"] if agreement else rules["no_agreement_days_limit"]
            item = {
                "invoice_no": invoice_no,
                "supplier": (row.get("supplier") or "").strip(),
                "msme_type": msme_type,
                "invoice_date": inv_date.isoformat(),
                "reference_date": ref_date.isoformat(),
                "reference_date_source": ref_source,
                "days_outstanding": days,
                "gross_amount": str(gross),
                "tds_deduct_estimate": str(tds),
                "payable_after_tds": str(gross - tds),
                "priority_class": cls,
                "msme_status": status,
                "written_agreement": agreement,
                "legal_limit_days": legal_limit if is_msme else None,
                "legal_limit_exceeded": (days > legal_limit) if is_msme else None,
            }
            if cls != "OTHER" and as_of.month in (1, 2, 3):
                item["fy_end_note"] = "pay before 31 March (FY end)"
            items.append(item)
        except ValueError as exc:
            exceptions.append({"line_no": line_no, "invoice_no": invoice_no, "reason": str(exc)})

    items.sort(key=lambda i: (CLASS_RANK[i["priority_class"]], -i["days_outstanding"]))

    challans = []
    for (year, month) in sorted(deducted):
        ready_by, due = challan_dates(year, month)
        by_section = deducted[(year, month)]
        total = sum(by_section.values(), Decimal("0.00"))
        if as_of > due:
            status = "OVERDUE"
        elif as_of >= ready_by:
            status = "PAY_BY_DUE"
        else:
            status = "SCHEDULED"
        challans.append(
            {
                "period": f"{year}-{month:02d}",
                "by_section": {s: str(v) for s, v in sorted(by_section.items())},
                "total_tds": str(total),
                "ready_by": ready_by.isoformat(),
                "due_date": due.isoformat(),
                "status": status,
            }
        )

    total_payable = sum((Decimal(i["payable_after_tds"]) for i in items), Decimal("0.00"))
    return {
        "as_of": as_of.isoformat(),
        "items": items,
        "challans": challans,
        "accrued_tds_estimate": str(accrued),
        "accrued_by_section": {s: str(v) for s, v in sorted(accrued_by_section.items())},
        "unpaid_section_none_gross_inr": str(none_unpaid_gross),
        "accrued_view": ACCRUAL_VIEW,
        "total_payable_unpaid": str(total_payable),
        "exceptions": exceptions,
    }


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="TDS 194C/194J challan guard and MSME 43B(h) priority (dry-run).")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    parser.add_argument("--as-of", default=now_ist().date().isoformat(), help="YYYY-MM-DD; default today (IST)")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--live", action="store_true", help="Not implemented in the MVP build; refuses to run.")
    args = parser.parse_args(argv)

    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": "live mode is not implemented in the MVP build (CLAUDE.md §2A)"}, indent=2))
        return 3

    rules = json.loads(args.rules.read_text(encoding="utf-8"))
    as_of = parse_iso(args.as_of)
    with args.input.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        header = [h.strip() for h in (reader.fieldnames or [])]
        rows = [{k.strip(): (v or "").strip() for k, v in r.items() if k} for r in reader]

    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        print(json.dumps({"status": "REJECTED", "reason": "missing required columns", "missing_columns": missing}, indent=2))
        return 2

    result = analyse(rows, as_of, rules)
    run_id = new_run_id("ap-tds")
    summary = {
        "run_id": run_id,
        "as_of": result["as_of"],
        "rules_ca_verified": rules.get("ca_verified", False),
        "rows_read": len(rows),
        "unpaid_items": len(result["items"]),
        "accrued_tds_estimate": result["accrued_tds_estimate"],
        "accrued_by_section": result["accrued_by_section"],
        "unpaid_section_none_gross_inr": result["unpaid_section_none_gross_inr"],
        "accrued_view": result["accrued_view"],
        "total_payable_unpaid": result["total_payable_unpaid"],
        "challans": result["challans"],
        "exceptions": result["exceptions"],
        "proposal_files": [],
    }
    if not rules.get("ca_verified", False):
        summary["warning"] = (
            "rules are structural defaults pending CA sign-off (CLAUDE.md §2D, context.md D9); "
            "do not treat the output as a tax determination"
        )
    if result["challans"]:
        path = write_pending_proposal(
            name="tds_challan",
            action_type="TDS_CHALLAN",
            payload={"as_of": result["as_of"], "challans": result["challans"], "accrued_tds_estimate": result["accrued_tds_estimate"]},
            run_id=run_id,
            staging_dir=args.staging_dir,
            dry_run=True,
        )
        summary["proposal_files"].append(str(path))
    if result["items"]:
        path = write_pending_proposal(
            name="ap_batch",
            action_type="AP_BATCH",
            payload={"as_of": result["as_of"], "items": result["items"], "total_payable_unpaid": result["total_payable_unpaid"]},
            run_id=run_id,
            staging_dir=args.staging_dir,
            dry_run=True,
        )
        summary["proposal_files"].append(str(path))
    print(json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
