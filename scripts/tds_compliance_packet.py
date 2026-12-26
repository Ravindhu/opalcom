"""Monthly TDS compliance packet (dry-run). Computes deductions we make as payer (194C, 194H, 194I, 194J, 194Q),
builds challan totals by section for the 7th-of-next-month deposit, and reconciles the 194O credits that marketplaces
deduct from our payouts.

STRUCTURAL TEMPLATE. Rates, thresholds and the new-Act references are pending CA sign-off (D9). Nothing is deposited,
filed or paid by this script. --live exits 3 (CLAUDE.md §2A).

Threshold models (config/tds_sections.json):
  SINGLE               deduct the payment when the payment exceeds the single threshold.
  SINGLE_OR_AGGREGATE  deduct when the payment exceeds the single threshold or the running FY total exceeds the aggregate.
  MONTHLY              deduct when the vendor's running month total exceeds the monthly threshold.
  AGGREGATE            deduct when the running FY total exceeds the aggregate threshold.
  CUMULATIVE_EXCESS    194Q: deduct only the part of each payment that takes the FY total above the threshold.
Simplification: a crossing payment is deducted in full (threshold models above). The CA confirms the aggregate mechanics.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gst_filing_prep as gfp  # noqa: E402
from gst_filing_prep import CA_WARNING, STATUS, money, read_csv, write_csv, write_json  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_PATH = REPO_ROOT / "scripts" / "config" / "tds_sections.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "tds"
STAGING_ROOT = REPO_ROOT / "data" / "staging_approvals"
PERIOD_RE = __import__("re").compile(r"^\d{4}-(0[1-9]|1[0-2])$")
RECON_TOLERANCE = Decimal("1.00")
EXIT_REFUSED = 3
LIVE_REFUSAL = ("live TDS deposit, TRACES or ERP reads are not built. This packet runs on fixtures or an input folder only "
                "(use --dry-run).")


class TdsError(ValueError):
    pass


def load_rules(path: Path = RULES_PATH) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8"))
    if rules.get("ca_verified") is not False:
        raise TdsError("tds_sections.json must keep ca_verified false until the CA signs off (D9)")
    return rules


def _rate(section_cfg: dict, vendor_type: str) -> Decimal:
    rates = section_cfg["rates_pct"]
    key = vendor_type if vendor_type in rates else "ALL"
    if key not in rates:
        raise TdsError(f"no rate for vendor type {vendor_type!r}")
    return Decimal(rates[key])


def _code(section_cfg: dict, vendor_type: str) -> str:
    codes = section_cfg["payment_codes"]
    return codes[vendor_type] if vendor_type in codes else codes["ALL"]


def compute_deductions(payments: list[dict], ytd_prior: list[dict], rules: dict, period: str) -> dict:
    """Two passes. Pass 1 totals each vendor/section for the period and marks which aggregate or monthly thresholds are
    crossed. Pass 2 applies the threshold model to each payment. When an aggregate or monthly threshold is crossed, every
    in-period payment for that vendor and section is deducted (catch-up). That is the conservative reading, and the CA
    confirms it. 194Q is cumulative per payment and needs no catch-up."""
    prior = {(r["vendor_ref"].strip(), r["section"].strip()): money(r["ytd_before_period_inr"]) for r in ytd_prior}
    buyer_gt_10cr = bool(rules["buyer_turnover_gt_10cr_for_194q"])
    period_rows = sorted((p for p in payments if p["payment_date"].startswith(period)),
                         key=lambda r: (r["payment_date"], r["payment_id"]))
    totals: dict[tuple, Decimal] = {}
    for p in period_rows:
        key = (p["vendor_ref"].strip(), p["section"].strip())
        totals[key] = totals.get(key, Decimal("0")) + money(p["taxable_inr"])
    crossed_agg, crossed_month = set(), set()
    for key, total in totals.items():
        section = key[1]
        if section not in rules["sections"] or rules["sections"][section].get("role") != "DEDUCT":
            continue
        cfg = rules["sections"][section]
        if cfg["threshold_model"] in ("AGGREGATE", "SINGLE_OR_AGGREGATE") and "aggregate_threshold_inr" in cfg:
            if prior.get(key, Decimal("0")) + total > money(cfg["aggregate_threshold_inr"]):
                crossed_agg.add(key)
        if cfg["threshold_model"] == "MONTHLY" and total > money(cfg["monthly_threshold_inr"]):
            crossed_month.add(key)
    cum: dict[tuple, Decimal] = {}
    rows, exceptions = [], []
    for p in period_rows:
        section = p["section"].strip()
        if section == "NONE":
            rows.append({**_base_row(p), "section": "NONE", "rate_pct": Decimal("0"), "tds_inr": Decimal("0"),
                         "status": "NOT_DEDUCTIBLE_SECTION"})
            continue
        if section not in rules["sections"] or rules["sections"][section]["role"] != "DEDUCT":
            exceptions.append({"payment_id": p["payment_id"], "reason": f"section {section!r} is not a deduction we make"})
            continue
        cfg = rules["sections"][section]
        key = (p["vendor_ref"].strip(), section)
        amount = money(p["taxable_inr"])
        cum_before = prior.get(key, Decimal("0")) + cum.get(key, Decimal("0"))
        cum[key] = cum.get(key, Decimal("0")) + amount
        model = cfg["threshold_model"]
        if model == "SINGLE":
            base = amount if amount > money(cfg["single_threshold_inr"]) else Decimal("0")
        elif model == "SINGLE_OR_AGGREGATE":
            hit = amount > money(cfg["single_threshold_inr"]) or key in crossed_agg
            base = amount if hit else Decimal("0")
        elif model == "MONTHLY":
            base = amount if key in crossed_month else Decimal("0")
        elif model == "AGGREGATE":
            base = amount if key in crossed_agg else Decimal("0")
        elif model == "CUMULATIVE_EXCESS":
            if not buyer_gt_10cr:
                base = Decimal("0")
            else:
                threshold = money(cfg["cumulative_threshold_inr"])
                fy_after = cum_before + amount  # FY total including prior periods
                excess = fy_after - max(cum_before, threshold)
                base = min(amount, excess) if excess > 0 else Decimal("0")
        else:
            raise TdsError(f"unknown threshold model {model!r}")
        rate = _rate(cfg, p["vendor_type"].strip())
        tds = money(base * rate / Decimal("100"))
        if tds > 0:
            status = "DEDUCT"
        elif section == "194Q" and not buyer_gt_10cr:
            status = "NOT_APPLICABLE_194Q_FLAG_OFF"
        else:
            status = "BELOW_THRESHOLD"
        rows.append({**_base_row(p), "section": section, "new_section": cfg["new_section"],
                     "payment_code": _code(cfg, p["vendor_type"].strip()), "rate_pct": rate, "taxable_inr": amount,
                     "deductible_base_inr": money(base), "tds_inr": tds, "status": status})
    return {"rows": rows, "exceptions": exceptions, "catch_up_keys": sorted(crossed_agg | crossed_month)}


def _base_row(p: dict) -> dict:
    return {"payment_id": p["payment_id"].strip(), "payment_date": p["payment_date"].strip(),
            "vendor_ref": p["vendor_ref"].strip(), "vendor_type": p["vendor_type"].strip()}


def challan_totals(rows: list[dict], period: str, rules: dict) -> dict:
    by_section: dict[str, dict] = {}
    for r in rows:
        if r["status"] != "DEDUCT":
            continue
        s = by_section.setdefault(r["section"], {"new_section": r["new_section"], "tds_inr": Decimal("0"),
                                                 "deductee_count": set(), "payment_codes": set()})
        s["tds_inr"] += r["tds_inr"]
        s["deductee_count"].add(r["vendor_ref"])
        s["payment_codes"].add(r["payment_code"])
    year, month = map(int, period.split("-"))
    due_year, due_month = (year + 1, 1) if month == 12 else (year, month + 1)
    due = date(due_year, due_month, rules["challan_due_day"])
    out = {}
    for section, s in sorted(by_section.items()):
        out[section] = {"new_section": s["new_section"], "payment_codes": sorted(s["payment_codes"]),
                        "tds_inr": money(s["tds_inr"]), "deductee_count": len(s["deductee_count"])}
    total = money(sum((v["tds_inr"] for v in out.values()), Decimal("0")))
    return {"by_section": out, "total_tds_inr": total, "deposit_due_date": due.isoformat()}


def reconcile_194o(statement: list[dict], rules: dict) -> list[dict]:
    rate = Decimal(rules["sections"]["194O"]["rates_pct"]["ALL"]) / Decimal("100")
    out = []
    for s in statement:
        gross = money(s["gross_taxable_net_of_returns_inr"])
        expected = money(gross * rate)
        credited = money(s["tds_194o_credited_inr"])
        variance = money(credited - expected)
        out.append({"operator": s["operator"].strip(), "statement_ref": s["statement_ref"].strip(),
                    "gross_taxable_net_of_returns_inr": gross, "expected_194o_inr": expected,
                    "credited_194o_inr": credited, "variance_inr": variance,
                    "status": "OK" if abs(variance) <= RECON_TOLERANCE else "REVIEW"})
    return out


def render_summary(period: str, challan: dict, recon: list[dict], rules: dict, deductions: list[dict]) -> str:
    L = ["# DRAFT — PENDING CA REVIEW", "", f"> {CA_WARNING}", "",
         f"**Period:** {period} · **Status:** `{STATUS}` · **ca_verified:** `false`", "",
         "TDS we deduct as payer, in INR. Structural template: rates and thresholds are not a tax determination.", "",
         "## Challan totals by section", "", "| Section | New-Act reference | Payment code(s) | Deductees | TDS |", "|---|---|---|---|---|"]
    for section, v in challan["by_section"].items():
        L.append(f"| {section} | {v['new_section']} | {', '.join(v['payment_codes'])} | {v['deductee_count']} | {v['tds_inr']} |")
    L += ["", f"**Total TDS to deposit (INR): {challan['total_tds_inr']}**", "",
          f"Deposit due date (7th of the following month): **{challan['deposit_due_date']}**. Deposit only after CA approval.", "",
          "## Deductions", "", "| Payment | Vendor | Section | Rate % | Base | TDS | Status |", "|---|---|---|---|---|---|---|"]
    for r in deductions:
        L.append(f"| {r['payment_id']} | {r['vendor_ref']} | {r['section']} | {r.get('rate_pct', '')} | "
                 f"{r.get('deductible_base_inr', '')} | {r['tds_inr']} | {r['status']} |")
    L += ["", "## 194O credits from marketplaces (we are the seller)", "", "| Operator | Expected | Credited | Variance | Status |",
          "|---|---|---|---|---|"]
    for r in recon:
        L.append(f"| {r['operator']} | {r['expected_194o_inr']} | {r['credited_194o_inr']} | {r['variance_inr']} | {r['status']} |")
    L += ["", "## Open items for the CA", "",
          "- New Act (from 1 April 2026): confirm the section and payment-code reference printed on each challan.",
          "- 194Q buyer-turnover condition is an assumption in `tds_sections.json`. Confirm the flag.",
          "- Aggregate-threshold mechanics for 194C, 194J and 194I (crossing payment deducted in full): CA to confirm.",
          "- 194Q interplay with other TDS sections on the same purchase: CA to confirm.",
          "- 194J sub-codes: 194J_PROF (professional, 10%) and 194J_FTS (fees for technical services, 2%) are standard "
          "bifurcation. CA sign-off is pending under O2 before ca_verified can change (D9).",
          "- Two TDS views, not one figure: this packet totals deductions on PAID payments by period. The MSME payables "
          "guard (tds_msme_guard) accrues TDS only on UNPAID invoices with a section and reports Section NONE unpaid value "
          "separately. The two do not add.", ""]
    return "\n".join(L)


def run_period(period: str, *, input_dir: Path, output_dir: Path, rules: dict) -> dict:
    if not PERIOD_RE.match(period or ""):
        raise TdsError("period must be YYYY-MM")
    yyyymm = period.replace("-", "")
    payments = read_csv(input_dir / f"vendor_payments_{period}.csv")
    ytd = read_csv(input_dir / f"vendor_ytd_prior_{period}.csv")
    stmt = read_csv(input_dir / f"marketplace_194o_{period}.csv")
    ded = compute_deductions(payments, ytd, rules, period)
    challan = challan_totals(ded["rows"], period, rules)
    recon = reconcile_194o(stmt, rules)
    output_dir.mkdir(parents=True, exist_ok=True)
    head = {"period": period, "status": STATUS, "ca_verified": False, "warning": CA_WARNING, "live_effect": "none"}
    write_csv(output_dir / f"tds_deductions_{yyyymm}.csv", ded["rows"] or [{"status": "NONE"}])
    write_json(output_dir / f"challan_totals_{yyyymm}.json", {**head, **challan, "exceptions": ded["exceptions"]})
    write_csv(output_dir / f"recon_194o_{yyyymm}.csv", recon or [{"status": "NONE"}])
    (output_dir / "tds-summary.md").write_text(render_summary(period, challan, recon, rules, ded["rows"]), encoding="utf-8")
    review = [r for r in recon if r["status"] == "REVIEW"]
    manifest = {**head, "files": sorted(p.name for p in output_dir.iterdir()), "deductions": len(ded["rows"]),
                "total_tds_inr": challan["total_tds_inr"], "deposit_due_date": challan["deposit_due_date"],
                "review_194o": len(review), "exceptions": len(ded["exceptions"])}
    write_json(output_dir / "tds_packet_manifest.json", manifest)
    return {"manifest": manifest, "challan": challan, "recon": recon, "rows": ded["rows"]}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monthly TDS compliance packet (dry-run only; CA sign-off required).")
    parser.add_argument("--period", required=True, help="YYYY-MM")
    parser.add_argument("--dry-run", action="store_true", help="Fixtures or the input folder only (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: live deposit and TRACES access are not built.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    out_dir = args.output_dir or (STAGING_ROOT / f"tds_packet_{args.period.replace('-', '')}")
    result = run_period(args.period, input_dir=args.input_dir, output_dir=out_dir, rules=load_rules())
    print(json.dumps(gfp.jsonable({"status": STATUS, "ca_verified": False, "period": args.period, "packet": str(out_dir),
                                   "total_tds_inr": result["manifest"]["total_tds_inr"],
                                   "deposit_due_date": result["manifest"]["deposit_due_date"],
                                   "review_194o": result["manifest"]["review_194o"]}), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
