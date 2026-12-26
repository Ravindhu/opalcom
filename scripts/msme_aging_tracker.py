"""MSME Section 43B(h) payment aging tracker (dry-run). Flags unpaid Micro and Small supplier invoices that are
approaching or past their statutory payment limit, flags late payments that carry disallowance risk, and writes the
lines for the 8:00 AM CEO Digest.

STRUCTURAL TEMPLATE. Limits and the section reference are pending CA sign-off (D9). Dry-run only. Nothing is paid, and no
ERP or bank write is made. --live exits 3 (CLAUDE.md §2A).

Limits: 45 days with a written agreement, otherwise 15 days (config/msme_rules.json). The reference date is the
acceptance date when recorded, otherwise the invoice date. Medium suppliers are flagged for CA review and never raised
as automatic alerts. Other classes are ignored.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gst_filing_prep as gfp  # noqa: E402
from gst_filing_prep import CA_WARNING, STATUS, money, read_csv, write_csv, write_json  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_PATH = REPO_ROOT / "scripts" / "config" / "msme_rules.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "msme"
STAGING_ROOT = REPO_ROOT / "data" / "staging_approvals"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EXIT_REFUSED = 3
LIVE_REFUSAL = "live ERP or bank writes are not built. This tracker runs on fixtures or an input folder only (use --dry-run)."


class MsmeError(ValueError):
    pass


def load_rules(path: Path = RULES_PATH) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8"))
    if rules.get("ca_verified") is not False:
        raise MsmeError("msme_rules.json must keep ca_verified false until the CA signs off (D9)")
    return rules


def _date(value: str, field: str) -> date:
    text = (value or "").strip()
    if not DATE_RE.match(text):
        raise MsmeError(f"{field} must be YYYY-MM-DD, got {value!r}")
    return date.fromisoformat(text)


def classify(row: dict, as_of: date, rules: dict) -> dict:
    cls = row["udyam_class"].strip()
    amount = money(row["amount_inr"])
    invoice = _date(row["invoice_date"], "invoice_date")
    acceptance = _date(row["acceptance_date"], "acceptance_date") if row.get("acceptance_date", "").strip() else None
    ref = acceptance or invoice
    agreement = row.get("written_agreement", "").strip().upper() == "YES"
    limit = rules["limit_with_written_agreement_days"] if agreement else rules["limit_without_written_agreement_days"]
    paid = _date(row["paid_date"], "paid_date") if row.get("paid_date", "").strip() else None
    base = {"invoice_no": row["invoice_no"].strip(), "supplier_ref": row["supplier_ref"].strip(), "udyam_class": cls,
            "invoice_date": invoice.isoformat(), "reference_date": ref.isoformat(), "limit_days": limit,
            "written_agreement": "YES" if agreement else "NO", "amount_inr": amount,
            "due_date": (ref + timedelta(days=limit)).isoformat()}
    if cls not in rules["eligible_udyam_classes"] and cls != rules["medium_class"]:
        return {**base, "status": "NOT_MSME", "days_outstanding": None, "days_remaining": None, "alert": False}
    if paid is not None:
        days_to_pay = (paid - ref).days
        late = days_to_pay > limit
        return {**base, "paid_date": paid.isoformat(), "days_to_pay": days_to_pay,
                "status": "PAID_LATE_43BH_RISK" if late and cls in rules["eligible_udyam_classes"] else "PAID_ON_TIME",
                "days_outstanding": None, "days_remaining": None,
                "alert": late and cls in rules["eligible_udyam_classes"]}
    days = (as_of - ref).days
    remaining = limit - days
    if cls == rules["medium_class"]:
        status = "MEDIUM_CA_REVIEW" if remaining < 0 else "MEDIUM_WITHIN_TERMS"
        return {**base, "status": status, "days_outstanding": days, "days_remaining": remaining, "alert": False}
    if remaining < 0:
        status = "BREACHED"
    elif remaining <= rules["due_within_days"][0]:
        status = "DUE_WITHIN_7"
    elif remaining <= rules["due_within_days"][1]:
        status = "DUE_WITHIN_15"
    else:
        status = "WITHIN_TERMS"
    return {**base, "status": status, "days_outstanding": days, "days_remaining": remaining,
            "alert": status in ("BREACHED", "DUE_WITHIN_7", "DUE_WITHIN_15")}


def digest_lines(rows: list[dict]) -> list[str]:
    lines = []
    for r in sorted((x for x in rows if x["alert"]), key=lambda x: (x["days_remaining"] if x["days_remaining"] is not None
                                                                   else -999)):
        who = f"{r['supplier_ref']} ({r['udyam_class']}), invoice {r['invoice_no']}, INR {r['amount_inr']}"
        if r["status"] == "BREACHED":
            lines.append(f"BREACHED: {who}. {r['days_outstanding']} days vs {r['limit_days']}-day limit. Pay now.")
        elif r["status"] == "PAID_LATE_43BH_RISK":
            lines.append(f"PAID LATE: {who}. Paid after {r['days_to_pay']} days vs {r['limit_days']}. "
                         "43B(h) disallowance risk. CA to confirm.")
        else:
            lines.append(f"DUE IN {r['days_remaining']} DAY(S) (by {r['due_date']}): {who}.")
    return lines


def load_guard_payload(path: Path) -> dict:
    """Payload of a tds_msme_guard AP_BATCH proposal (the record's "payload" key, or a bare payload)."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    return doc.get("payload", doc)


def guard_cross_check(classified: list[dict], guard_payload: dict) -> list[dict]:
    """Compare this tracker's BREACHED flag with the guard's legal_limit_exceeded for each unpaid Micro or Small invoice.
    Both use the same reference date and limit, so disagreement means one of them is wrong or out of date. The digest
    keeps one line per invoice either way; this only reports agreement."""
    guard = {i["invoice_no"]: i for i in guard_payload.get("items", []) if i.get("msme_type") in ("Micro", "Small")}
    out, seen = [], set()
    for r in classified:
        if r["udyam_class"] not in ("Micro", "Small") or str(r["status"]).startswith("PAID"):
            continue
        seen.add(r["invoice_no"])
        g = guard.get(r["invoice_no"])
        if g is None:
            out.append({"invoice_no": r["invoice_no"], "tracker_status": r["status"], "guard_legal_limit_exceeded": "",
                        "result": "MISSING_IN_GUARD"})
            continue
        guard_flag = bool(g.get("legal_limit_exceeded"))
        tracker_flag = r["status"] == "BREACHED"
        out.append({"invoice_no": r["invoice_no"], "tracker_status": r["status"],
                    "guard_legal_limit_exceeded": guard_flag,
                    "result": "AGREE" if guard_flag == tracker_flag else "MISMATCH"})
    for inv in guard:
        if inv not in seen:
            out.append({"invoice_no": inv, "tracker_status": "", "guard_legal_limit_exceeded": bool(guard[inv].get("legal_limit_exceeded")),
                        "result": "MISSING_IN_TRACKER"})
    return out


def run_tracker(rows: list[dict], as_of: date, rules: dict, output_dir: Path, guard_payload: dict | None = None) -> dict:
    classified = [classify(r, as_of, rules) for r in rows]
    output_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    for r in classified:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    lines = digest_lines(classified)
    head = {"as_of": as_of.isoformat(), "status": STATUS, "ca_verified": False, "warning": CA_WARNING, "live_effect": "none"}
    tag = as_of.strftime("%Y%m%d")
    write_csv(output_dir / f"msme_aging_{tag}.csv", classified or [{"status": "NONE"}])
    digest = {**head, "counts": counts, "alerts": sum(1 for r in classified if r["alert"]), "digest_lines": lines,
              "medium_for_ca_review": [r["invoice_no"] for r in classified if r["status"] == "MEDIUM_CA_REVIEW"]}
    if guard_payload is not None:
        cross = guard_cross_check(classified, guard_payload)
        digest["guard_cross_check"] = cross
        digest["guard_disagreements"] = sum(1 for c in cross if c["result"] != "AGREE")
        # TDS view carried from the guard: accrual on UNPAID coded invoices, not the packet's paid-deduction total.
        digest["tds_accrual_view"] = {"accrued_tds_estimate": guard_payload.get("accrued_tds_estimate", "0.00"),
                                      "accrued_by_section": guard_payload.get("accrued_by_section", {}),
                                      "unpaid_section_none_gross_inr": guard_payload.get("unpaid_section_none_gross_inr", "0.00"),
                                      "label": guard_payload.get("accrued_view", "")}
    write_json(output_dir / f"msme_digest_{tag}.json", digest)
    return digest


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MSME 43B(h) aging tracker (dry-run only; CA sign-off required).")
    parser.add_argument("--as-of", required=True, help="YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="Fixtures or the input folder only (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: live ERP and bank writes are not built.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--input-file", default="msme_unpaid_2026-12.csv")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--guard-proposal", type=Path, default=None,
                        help="Optional tds_msme_guard AP_BATCH proposal JSON to cross-check against.")
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = _date(args.as_of, "--as-of")
    out_dir = args.output_dir or (STAGING_ROOT / "msme_aging")
    guard = load_guard_payload(args.guard_proposal) if args.guard_proposal else None
    digest = run_tracker(read_csv(args.input_dir / args.input_file), as_of, load_rules(), out_dir, guard_payload=guard)
    summary = {"status": STATUS, "ca_verified": False, "as_of": args.as_of, "output": str(out_dir),
               "counts": digest["counts"], "alerts": digest["alerts"]}
    if guard is not None:
        summary["guard_disagreements"] = digest["guard_disagreements"]
    print(json.dumps(gfp.jsonable(summary), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
