#!/usr/bin/env python3
"""Monthly GST filing packet compiler: GSTR-1, GSTR-1A deltas, GSTR-2B + ICEGATE BoE ITC reconciliation, GSTR-3B draft.

Dry-run only. Reads fixtures (or an explicit input folder) and writes a CA-ready packet to
data/staging_approvals/gst_packet_<YYYYMM>/. Nothing is uploaded to the GST portal, no challan is generated,
and no tax is paid. Every output carries "ca_verified": false (D9) and status PENDING_CA_REVIEW.
The ERP and portal reads are not built, so --live is refused.

Usage:
  python3 scripts/gst_filing_prep.py --period 2026-12 --dry-run
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "gst"
RULES_PATH = REPO_ROOT / "scripts" / "config" / "gst_rules.json"
STAGING_ROOT = REPO_ROOT / "data" / "staging_approvals"
SNAPSHOT_DIR = STAGING_ROOT / "gst_filed_snapshots"
TWO = Decimal("0.01")
HEADS = ("igst", "cgst", "sgst", "cess")
CA_WARNING = "DRAFT FOR CA VERIFICATION ONLY (D9) — Do not upload or pay challan until CA approves."
EXIT_REFUSED = 3
LIVE_REFUSAL = ("live ERP or GST portal reads and submissions are not built. This compiler runs on fixtures or an "
                "input folder only (use --dry-run).")
STATUS = "PENDING_CA_REVIEW"
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
INVOICE_FIELDS = ("buyer_gstin", "taxable_value", "cgst", "sgst", "igst", "shipping_bill_no", "is_credit_note")


class GstError(ValueError):
    pass


# ---------- money and parsing ----------
def money(value) -> Decimal:
    return Decimal(str(value)).quantize(TWO, rounding=ROUND_HALF_UP)


def num(value) -> Decimal:
    text = value.strip() if isinstance(value, str) else value
    return Decimal("0.00") if text in ("", None) else money(text)


def yes(value: str) -> bool:
    return str(value or "").strip().lower() in ("y", "yes", "true", "1")


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def load_rules(path: Path = RULES_PATH) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8"))
    if rules.get("ca_verified") is not False:
        raise GstError("gst_rules.json must keep ca_verified false until the CA signs off (D9)")
    return rules


def validate_period(period: str) -> str:
    if not PERIOD_RE.match(period or ""):
        raise GstError(f"period must be YYYY-MM, got {period!r}")
    return period


def jsonable(value):
    if isinstance(value, Decimal):
        return str(money(value))
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


# ---------- sales ----------
def normalise_sale(r: dict) -> dict:
    return {
        "invoice_no": r["invoice_no"].strip(), "invoice_date": r["invoice_date"].strip(),
        "channel": r["channel"].strip(), "supplier_gstin": r["supplier_gstin"].strip(),
        "place": r["place_of_supply"].strip().zfill(2), "buyer_gstin": r["buyer_gstin"].strip(),
        "hsn": r["hsn"].strip(), "qty": int(Decimal(r["qty"].strip() or "0")),
        "rate": num(r["gst_rate"]), "taxable": num(r["taxable_value"]), "cgst": num(r["cgst"]), "sgst": num(r["sgst"]),
        "igst": num(r["igst"]), "cess": num(r["cess"]), "is_cn": yes(r["is_credit_note"]),
        "original": r.get("original_invoice_no", "").strip(), "gst_mode": r.get("gst_mode", "").strip(),
        "sb_no": r.get("shipping_bill_no", "").strip(), "sb_date": r.get("shipping_bill_date", "").strip(),
        "port": r.get("port_code", "").strip(), "value": num(r["invoice_value"]),
    }


def tax_total(row: dict) -> Decimal:
    return row["cgst"] + row["sgst"] + row["igst"] + row["cess"]


def sale_exception(r: dict, rules: dict) -> str | None:
    if r["channel"] == "export":
        if r["is_cn"]:
            return "export credit note: CA to confirm treatment"
        if r["gst_mode"] not in ("LUT_ZERO_RATED", "WITH_IGST"):
            return f"unknown gst_mode {r['gst_mode']!r}"
        if r["gst_mode"] == "LUT_ZERO_RATED" and r["igst"] != 0:
            return "LUT zero-rated export carries IGST"
        if not r["sb_no"] or not r["sb_date"]:
            return "export without shipping bill number or date (excluded until filed)"
        if r["port"] not in rules["port_codes"]:
            return f"port code {r['port'] or 'blank'} not in the allowed list"
        return None
    if r["is_cn"] and r["buyer_gstin"]:
        return "B2B credit note: CA to report in table 9B"
    intra = r["supplier_gstin"][:2] == r["place"]
    if intra and r["igst"] != 0:
        return "intrastate sale carries IGST instead of CGST/SGST"
    if not intra and (r["cgst"] != 0 or r["sgst"] != 0):
        return "interstate sale carries CGST/SGST instead of IGST"
    return None


def split_sales(rows: list[dict], rules: dict) -> tuple[list[dict], list[dict]]:
    valid, exceptions = [], []
    for r in rows:
        reason = sale_exception(r, rules)
        if reason:
            exceptions.append({"invoice_no": r["invoice_no"], "channel": r["channel"], "reason": reason,
                               "taxable_inr": r["taxable"]})
        else:
            valid.append(r)
    return valid, exceptions


def _blank_bucket() -> dict:
    return {"taxable": Decimal("0"), "cgst": Decimal("0"), "sgst": Decimal("0"), "igst": Decimal("0"),
            "cess": Decimal("0"), "qty": 0, "invoice_count": 0, "credit_note_count": 0}


def build_gstr1(valid: list[dict], exceptions: list[dict], rules: dict) -> dict:
    threshold = money(rules["b2c_large_threshold_inr"])
    b2b, b2cl, exports = [], [], []
    b2cs: dict[tuple, dict] = {}
    hsn: dict[str, dict] = {}
    for r in valid:
        line = {"invoice_no": r["invoice_no"], "invoice_date": r["invoice_date"], "channel": r["channel"],
                "place_of_supply": r["place"], "rate": r["rate"], "hsn": r["hsn"], "qty": r["qty"],
                "taxable": r["taxable"], "cgst": r["cgst"], "sgst": r["sgst"], "igst": r["igst"], "cess": r["cess"]}
        if r["channel"] == "export":
            exports.append({**line, "gst_mode": r["gst_mode"], "shipping_bill_no": r["sb_no"],
                            "shipping_bill_date": r["sb_date"], "port_code": r["port"]})
        elif r["buyer_gstin"]:
            b2b.append({**line, "buyer_gstin": r["buyer_gstin"]})
        else:
            interstate = r["supplier_gstin"][:2] != r["place"]
            if interstate and not r["is_cn"] and r["value"] > threshold:
                b2cl.append({**line, "invoice_value": r["value"]})
            else:
                bucket = b2cs.setdefault((r["place"], r["rate"]), _blank_bucket())
                for k in ("taxable", "cgst", "sgst", "igst", "cess"):
                    bucket[k] += r[k]
                bucket["qty"] += r["qty"]
                bucket["credit_note_count" if r["is_cn"] else "invoice_count"] += 1
        h = hsn.setdefault(r["hsn"], _blank_bucket())
        for k in ("taxable", "cgst", "sgst", "igst", "cess"):
            h[k] += r[k]
        h["qty"] += r["qty"]
        h["invoice_count"] += 1
    table7 = [{"place_of_supply": p, "rate": rate, **{k: v for k, v in b.items()}} for (p, rate), b in sorted(b2cs.items())]
    table12 = [{"hsn": code, **b} for code, b in sorted(hsn.items())]
    totals = {
        "table4_b2b": _sum(b2b), "table5_b2c_large": _sum(b2cl), "table7_b2c_small": _sum(table7),
        "table6a_exports": _sum(exports),
    }
    return {"period": None, "tables": {"4_b2b": b2b, "5_b2c_large": b2cl, "6a_exports": exports,
                                       "7_b2c_small": table7, "12_hsn": table12},
            "exceptions_excluded": exceptions, "totals": totals}


def _sum(rows: list[dict]) -> dict:
    out = {k: Decimal("0") for k in ("taxable", "cgst", "sgst", "igst", "cess")}
    for r in rows:
        for k in out:
            out[k] += r[k]
    return out


def build_tcs(valid: list[dict], statement: list[dict], rules: dict) -> dict:
    rate = Decimal(rules["tcs_rate_pct"]) / Decimal("100")
    tol = money(rules["variance_tolerance_inr"])
    channels = set(rules["tcs_marketplace_channels"])
    net: dict[tuple, Decimal] = {}
    for r in valid:
        if r["channel"] in channels:
            key = (r["supplier_gstin"], r["channel"])
            net[key] = net.get(key, Decimal("0")) + r["taxable"]
    stated = {(s["supplier_gstin"].strip(), s["channel"].strip()): num(s["tcs_amount"]) for s in statement}
    rows, total_exp, total_stated = [], Decimal("0"), Decimal("0")
    for key in sorted(set(net) | set(stated)):
        expected = money(net.get(key, Decimal("0")) * rate)
        got = stated.get(key, Decimal("0"))
        variance = money(got - expected)
        total_exp += expected
        total_stated += got
        rows.append({"supplier_gstin": key[0], "channel": key[1], "net_taxable_inr": money(net.get(key, 0)),
                     "tcs_expected_inr": expected, "tcs_per_statement_inr": got, "variance_inr": variance,
                     "status": "OK" if abs(variance) <= tol else "REVIEW"})
    return {"rows": rows, "total_expected_inr": money(total_exp), "total_per_statement_inr": money(total_stated)}


# ---------- GSTR-1A ----------
def _invoice_view(r: dict) -> dict:
    return {"buyer_gstin": r["buyer_gstin"], "taxable_value": str(r["taxable"]), "cgst": str(r["cgst"]),
            "sgst": str(r["sgst"]), "igst": str(r["igst"]), "shipping_bill_no": r["sb_no"],
            "is_credit_note": "yes" if r["is_cn"] else "no"}


def build_gstr1a(all_rows: list[dict], snapshot: dict | None) -> dict:
    if snapshot is None:
        return {"gstr1a_required": False, "reason": "no GSTR-1 snapshot for this period", "deltas": [],
                "tax_delta_inr": {h: "0.00" for h in ("igst", "cgst", "sgst")}}
    filed = {i["invoice_no"]: i for i in snapshot.get("invoices", [])}
    current = {r["invoice_no"]: r for r in all_rows}
    deltas = []
    tax_delta = {h: Decimal("0") for h in ("igst", "cgst", "sgst")}

    def add(kind, inv, field, was, now):
        deltas.append({"invoice_no": inv, "delta_type": kind, "field": field, "filed_value": was, "current_value": now,
                       "action": "CA_REVIEW"})

    for inv, r in current.items():
        if inv not in filed:
            add("LATE_CREDIT_NOTE" if r["is_cn"] else "MISSED_INVOICE", inv, "invoice", "absent", "present")
            for h in ("igst", "cgst", "sgst"):
                tax_delta[h] += r[h]
            continue
        f = filed[inv]
        cur = _invoice_view(r)
        if cur["buyer_gstin"] != f["buyer_gstin"]:
            add("REVISED_B2B_GSTIN", inv, "buyer_gstin", f["buyer_gstin"], cur["buyer_gstin"])
        if cur["shipping_bill_no"] != f.get("shipping_bill_no", ""):
            add("SHIPPING_BILL_UPDATE", inv, "shipping_bill_no", f.get("shipping_bill_no", ""), cur["shipping_bill_no"])
        for field in ("taxable_value", "cgst", "sgst", "igst"):
            if Decimal(cur[field]) != Decimal(f[field]):
                add("VALUE_CHANGE", inv, field, f[field], cur[field])
        for h in ("igst", "cgst", "sgst"):
            tax_delta[h] += Decimal(cur[h]) - Decimal(f[h])
    for inv, f in filed.items():
        if inv not in current:
            add("REMOVED_FROM_LEDGER", inv, "invoice", "present", "absent")
            for h in ("igst", "cgst", "sgst"):
                tax_delta[h] -= Decimal(f[h])
    return {"gstr1a_required": bool(deltas), "reason": "deltas found" if deltas else "zero deltas",
            "deltas": deltas, "tax_delta_inr": {h: str(money(v)) for h, v in tax_delta.items()}}


# ---------- GSTR-2B + ICEGATE BoE ITC ----------
def build_itc_recon(purchases: list[dict], gstr2b: dict, boes: list[dict], rules: dict) -> dict:
    tol = money(rules["variance_tolerance_inr"])
    blocked = set(rules["blocked_itc_categories"])
    b2b_index = {(i["ctin"].strip(), i["inum"].strip()): i for i in gstr2b.get("b2b", [])}
    imports_index = {i["boe_no"].strip(): i for i in gstr2b.get("imports", [])}
    rows = []
    for p in purchases:
        books_tax = money(p["cgst"] + p["sgst"] + p["igst"])
        base = {"source": "GSTR-2B", "reference": p["invoice_no"], "supplier_gstin": p["supplier_gstin"],
                "category": p["category"], "books_cgst": p["cgst"], "books_sgst": p["sgst"], "books_igst": p["igst"]}
        if p["category"] in blocked:
            rows.append({**base, "status": "INELIGIBLE_17_5", "eligible_cgst": Decimal("0"), "eligible_sgst": Decimal("0"),
                         "eligible_igst": Decimal("0"), "blocked_tax": books_tax,
                         "reason": f"Section 17(5) category {p['category']} (CA to confirm)"})
            continue
        hit = b2b_index.get((p["supplier_gstin"], p["invoice_no"]))
        if hit is None:
            rows.append({**base, "status": "MISSING_IN_2B", "eligible_cgst": Decimal("0"), "eligible_sgst": Decimal("0"),
                         "eligible_igst": Decimal("0"), "blocked_tax": Decimal("0"),
                         "reason": "vendor has not filed this invoice in GSTR-1: hold ITC and follow up"})
            continue
        twob = {"cgst": num(hit["cgst"]), "sgst": num(hit["sgst"]), "igst": num(hit["igst"])}
        variance = money(books_tax - (twob["cgst"] + twob["sgst"] + twob["igst"]))
        if abs(variance) > tol:
            rows.append({**base, "status": "AMOUNT_MISMATCH", "variance_inr": variance, "eligible_cgst": Decimal("0"),
                         "eligible_sgst": Decimal("0"), "eligible_igst": Decimal("0"), "blocked_tax": Decimal("0"),
                         "reason": f"tax variance {variance} exceeds {tol} (CA review)"})
        else:
            rows.append({**base, "status": "MATCHED_ELIGIBLE", "variance_inr": variance, "eligible_cgst": twob["cgst"],
                         "eligible_sgst": twob["sgst"], "eligible_igst": twob["igst"], "blocked_tax": Decimal("0"),
                         "reason": "matched to GSTR-2B within tolerance"})
    for b in boes:
        boe_no = b["boe_number"]
        base = {"source": "ICEGATE_BOE", "reference": boe_no or f"shipment {b['shipment_id']}", "supplier_gstin": "CUSTOMS",
                "category": "import_igst", "books_cgst": Decimal("0"), "books_sgst": Decimal("0"), "books_igst": b["igst_itc"]}
        if not boe_no or boe_no.upper().startswith("PENDING"):
            rows.append({**base, "status": "MISSING_IN_2B", "eligible_cgst": Decimal("0"), "eligible_sgst": Decimal("0"),
                         "eligible_igst": Decimal("0"), "blocked_tax": Decimal("0"),
                         "reason": "BoE number not yet filed by the CHA (PENDING_CHA_FILING): hold ITC"})
            continue
        hit = imports_index.get(boe_no)
        if hit is None:
            rows.append({**base, "status": "MISSING_IN_2B", "eligible_cgst": Decimal("0"), "eligible_sgst": Decimal("0"),
                         "eligible_igst": Decimal("0"), "blocked_tax": Decimal("0"),
                         "reason": "BoE not present in the GSTR-2B import section"})
            continue
        twob_igst = num(hit["igst"])
        variance = money(b["igst_itc"] - twob_igst)
        if abs(variance) > tol:
            rows.append({**base, "status": "AMOUNT_MISMATCH", "variance_inr": variance, "eligible_cgst": Decimal("0"),
                         "eligible_sgst": Decimal("0"), "eligible_igst": Decimal("0"), "blocked_tax": Decimal("0"),
                         "reason": f"BoE IGST variance {variance} exceeds {tol} (CA review)"})
        else:
            rows.append({**base, "status": "MATCHED_ELIGIBLE", "variance_inr": variance, "eligible_cgst": Decimal("0"),
                         "eligible_sgst": Decimal("0"), "eligible_igst": twob_igst, "blocked_tax": Decimal("0"),
                         "reason": "BoE IGST matched in GSTR-2B within tolerance"})
    summary = {}
    for status in ("MATCHED_ELIGIBLE", "MISSING_IN_2B", "AMOUNT_MISMATCH", "INELIGIBLE_17_5"):
        summary[status] = {"count": sum(1 for r in rows if r["status"] == status)}
    eligible = {h: money(sum(r[f"eligible_{h}"] for r in rows)) for h in ("igst", "cgst", "sgst")}
    blocked = money(sum(r["blocked_tax"] for r in rows))
    held = money(sum(r["books_igst"] + r["books_cgst"] + r["books_sgst"] for r in rows
                     if r["status"] in ("MISSING_IN_2B", "AMOUNT_MISMATCH")))
    return {"rows": rows, "summary": summary, "eligible_itc_inr": eligible, "blocked_17_5_inr": blocked,
            "held_tax_inr": held}


# ---------- GSTR-3B ----------
def settle(liability: dict, itc: dict) -> dict:
    """Simplified offset order. Same-head first; then IGST liability from CGST and SGST credit;
    then CGST and SGST liability from IGST credit. CA to confirm against the statute before any payment."""
    rem_l = {h: money(liability.get(h, 0)) for h in ("igst", "cgst", "sgst")}
    rem_i = {h: money(itc.get(h, 0)) for h in ("igst", "cgst", "sgst")}
    used = {h: Decimal("0") for h in ("igst", "cgst", "sgst")}

    def apply(lh, ih):
        amount = min(rem_l[lh], rem_i[ih])
        if amount > 0:
            rem_l[lh] -= amount
            rem_i[ih] -= amount
            used[lh] += amount
        return amount

    for h in ("igst", "cgst", "sgst"):
        apply(h, h)
    apply("igst", "cgst")
    apply("igst", "sgst")
    apply("cgst", "igst")
    apply("sgst", "igst")
    return {"remaining_liability": rem_l, "itc_used": used, "remaining_itc": rem_i}


def build_gstr3b(gstr1: dict, deltas: dict, itc_recon: dict, cash_ledger: dict, tcs: dict) -> dict:
    outward_t = gstr1["totals"]
    liab = {}
    for h in ("igst", "cgst", "sgst"):
        liab[h] = money(sum(gstr1["totals"][t][h] for t in ("table4_b2b", "table5_b2c_large", "table7_b2c_small",
                                                            "table6a_exports")) + Decimal(deltas["tax_delta_inr"][h]))
    liab["cess"] = money(sum(gstr1["totals"][t]["cess"] for t in ("table4_b2b", "table5_b2c_large", "table7_b2c_small")))
    eligible = itc_recon["eligible_itc_inr"]
    s = settle(liab, eligible)
    ledger = {h: money(cash_ledger.get(h, 0)) for h in HEADS}
    tcs_head = cash_ledger.get("tcs_claimed_head", "IGST").lower()
    tcs_claimed = money(cash_ledger.get("tcs_claimed_inr", 0))
    ledger[tcs_head] += tcs_claimed
    per_head, payable_total = {}, Decimal("0")
    for h in ("igst", "cgst", "sgst"):
        cash_used = min(s["remaining_liability"][h], ledger[h])
        payable = money(s["remaining_liability"][h] - cash_used)
        payable_total += payable
        per_head[h.upper()] = {"liability": liab[h], "itc_used": money(s["itc_used"][h]),
                               "cash_ledger_used": money(cash_used), "payable_cash": payable}
    cess_payable = money(liab["cess"] - min(liab["cess"], ledger["cess"]))
    per_head["CESS"] = {"liability": liab["cess"], "itc_used": Decimal("0"), "cash_ledger_used": Decimal("0"),
                        "payable_cash": cess_payable}
    payable_total += cess_payable
    notes = ["Interest, late fee and TDS-style reversals are not computed.",
             "TCS (Section 52) is credited to the cash ledger under the head in gst_rules.json; CA to confirm the head.",
             "Table 3.1(b) carries zero-rated exports; exports with IGST paid are included in liability. CA to confirm table placement.",
             "ITC shown is only MATCHED_ELIGIBLE. MISSING_IN_2B and AMOUNT_MISMATCH rows are held and not claimed."]
    if tcs["total_expected_inr"] != tcs_claimed:
        notes.append(f"TCS claimed in cash ledger ({tcs_claimed}) differs from expected ({tcs['total_expected_inr']}): review")
    return {
        "table_3_1": {"a_domestic_outward_taxable": money(outward_t["table4_b2b"]["taxable"] + outward_t["table5_b2c_large"]["taxable"]
                                                          + outward_t["table7_b2c_small"]["taxable"]),
                      "a_tax": {h: liab[h] for h in ("igst", "cgst", "sgst", "cess")},
                      "b_zero_rated_exports_taxable": money(outward_t["table6a_exports"]["taxable"])},
        "table_4": {"a_itc_available_eligible": eligible, "b_ineligible_17_5": {"tax_inr": itc_recon["blocked_17_5_inr"]},
                    "held_not_claimed_tax_inr": itc_recon["held_tax_inr"]},
        "table_6_1": {"per_head": per_head, "total_pmt06_payable_inr": money(payable_total)},
        "gstr1a_deltas_applied": deltas["tax_delta_inr"], "notes": notes,
    }


def render_md(period: str, gstr3b: dict) -> str:
    lines = [f"> **{CA_WARNING}**", "", f"# GSTR-3B draft: {period}", "", f"Status: `{STATUS}`  ·  `ca_verified: false`", ""]
    lines += ["## Table 3.1", "", f"- (a) domestic outward taxable value: {gstr3b['table_3_1']['a_domestic_outward_taxable']}",
              f"- (b) zero-rated exports taxable value: {gstr3b['table_3_1']['b_zero_rated_exports_taxable']}",
              f"- Liability: IGST {gstr3b['table_3_1']['a_tax']['igst']}, CGST {gstr3b['table_3_1']['a_tax']['cgst']}, "
              f"SGST {gstr3b['table_3_1']['a_tax']['sgst']}, Cess {gstr3b['table_3_1']['a_tax']['cess']}", "",
              "## Table 4 (ITC)", "", f"- 4(A) eligible: {gstr3b['table_4']['a_itc_available_eligible']}",
              f"- 4(B) ineligible under 17(5): {gstr3b['table_4']['b_ineligible_17_5']['tax_inr']}",
              f"- Held, not claimed: {gstr3b['table_4']['held_not_claimed_tax_inr']}", "",
              "## Table 6.1 (PMT-06 cash payable)", "", "| Head | Liability | ITC used | Cash ledger used | Payable |", "|---|---|---|---|---|"]
    for head, v in gstr3b["table_6_1"]["per_head"].items():
        lines.append(f"| {head} | {v['liability']} | {v['itc_used']} | {v['cash_ledger_used']} | {v['payable_cash']} |")
    lines += ["", f"**Net cash payable (INR): {gstr3b['table_6_1']['total_pmt06_payable_inr']}**", "", "## Notes", ""]
    lines += [f"- {n}" for n in gstr3b["notes"]]
    return "\n".join(lines) + "\n"


# ---------- output ----------
def write_json(path: Path, obj) -> None:
    assert_not_ca_signed(obj)
    path.write_text(json.dumps(jsonable(obj), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_csv(path: Path, rows: list[dict]) -> None:
    fields: list[str] = []
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: jsonable(v) for k, v in r.items()})


def assert_not_ca_signed(obj) -> None:
    if isinstance(obj, dict):
        if obj.get("ca_verified") is True:
            raise GstError("ca_verified true is never written by this compiler (D9)")
        for v in obj.values():
            assert_not_ca_signed(v)
    elif isinstance(obj, list):
        for v in obj:
            assert_not_ca_signed(v)


def load_import_boes(import_dir: Path, period: str) -> list[dict]:
    out = []
    for path in sorted(import_dir.glob("import_costing_*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        boe = rec.get("bill_of_entry") or {}
        boe_date = str(boe.get("boe_date", ""))
        if not (boe_date.startswith(period) or boe_date.upper().startswith("PENDING")):
            continue
        out.append({"shipment_id": rec.get("shipment_id", path.stem), "boe_number": str(boe.get("boe_number", "")).strip(),
                    "igst_itc": num(boe.get("igst_itc_inr", 0))})
    return out


def run_period(period: str, *, input_dir: Path, import_dir: Path, snapshot_dir: Path, output_dir: Path,
               rules: dict) -> dict:
    validate_period(period)
    yyyymm = period.replace("-", "")
    sales_rows = [normalise_sale(r) for r in read_csv(input_dir / f"sales_invoices_{period}.csv")
                  if r["invoice_date"].startswith(period)]
    valid, exceptions = split_sales(sales_rows, rules)
    gstr1 = build_gstr1(valid, exceptions, rules)
    gstr1["period"] = period
    tcs = build_tcs(valid, read_csv(input_dir / f"tcs_statement_{period}.csv"), rules)
    snap_path = snapshot_dir / f"gstr1_filed_{yyyymm}.json"
    snapshot = json.loads(snap_path.read_text(encoding="utf-8")) if snap_path.exists() else None
    amend = build_gstr1a(sales_rows, snapshot)
    purchases = [{**r, "cgst": num(r["cgst"]), "sgst": num(r["sgst"]), "igst": num(r["igst"]), "taxable_value": num(r["taxable_value"])}
                 for r in read_csv(input_dir / f"purchase_invoices_{period}.csv")
                 if r["invoice_date"].startswith(period)]
    gstr2b = json.loads((input_dir / f"gstr2b_{period}.json").read_text(encoding="utf-8"))
    boes = load_import_boes(import_dir, period)
    itc = build_itc_recon(purchases, gstr2b, boes, rules)
    cash = json.loads((input_dir / f"cash_ledger_{period}.json").read_text(encoding="utf-8"))
    gstr3b = build_gstr3b(gstr1, amend, itc, cash, tcs)

    output_dir.mkdir(parents=True, exist_ok=True)
    head = {"period": period, "status": STATUS, "ca_verified": False, "warning": CA_WARNING,
            "source": str(input_dir.relative_to(REPO_ROOT)) if input_dir.is_relative_to(REPO_ROOT) else "external input folder"}
    g1 = {**head, "gstr": "GSTR-1", "tables": gstr1["tables"], "totals": gstr1["totals"],
          "exceptions_excluded": gstr1["exceptions_excluded"], "tcs_marketplace": tcs}
    write_json(output_dir / f"gstr1_summary_{yyyymm}.json", g1)
    write_csv(output_dir / f"gstr1_summary_{yyyymm}.csv", [{"table": t, **row} for t, rows in gstr1["tables"].items() for row in rows]
              + [{"table": "exception", **e} for e in exceptions] + [{"table": "tcs", **t} for t in tcs["rows"]])
    g1a = {**head, "gstr": "GSTR-1A", **amend}
    write_json(output_dir / f"gstr1a_amendments_{yyyymm}.json", g1a)
    write_csv(output_dir / f"gstr1a_amendments_{yyyymm}.csv", amend["deltas"] or [{"delta_type": "NONE", "reason": amend["reason"]}])
    write_csv(output_dir / f"gstr2b_itc_recon_{yyyymm}.csv", itc["rows"])
    g3 = {**head, "gstr": "GSTR-3B", **gstr3b}
    write_json(output_dir / f"gstr3b_draft_{yyyymm}.json", g3)
    (output_dir / f"gstr3b_draft_{yyyymm}.md").write_text(render_md(period, gstr3b), encoding="utf-8")
    manifest = {**head, "files": sorted(p.name for p in output_dir.iterdir() if p.name != "packet_manifest.json"),
                "gstr1a_required": amend["gstr1a_required"], "itc_summary": itc["summary"],
                "pmt06_payable_inr": gstr3b["table_6_1"]["total_pmt06_payable_inr"],
                "sales_exceptions": len(exceptions), "live_effect": "none"}
    write_json(output_dir / "packet_manifest.json", manifest)
    return {"output_dir": output_dir, "manifest": manifest, "gstr1": g1, "gstr1a": g1a, "gstr2b": itc, "gstr3b": g3}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monthly GST filing packet (dry-run only; CA sign-off required).")
    parser.add_argument("--period", required=True, help="YYYY-MM, for example 2026-12")
    parser.add_argument("--dry-run", action="store_true", help="Fixtures or the input folder only (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: live ERP and portal reads are not built.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--import-dir", type=Path, default=None)
    parser.add_argument("--snapshot-dir", type=Path, default=SNAPSHOT_DIR)
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    period = validate_period(args.period)
    yyyymm = period.replace("-", "")
    out_dir = args.output_dir or (STAGING_ROOT / f"gst_packet_{yyyymm}")
    result = run_period(period, input_dir=args.input_dir, import_dir=args.import_dir or args.input_dir,
                        snapshot_dir=args.snapshot_dir, output_dir=out_dir, rules=load_rules())
    print(json.dumps(jsonable({"status": STATUS, "ca_verified": False, "period": period, "packet": str(out_dir),
                      "gstr1a_required": result["manifest"]["gstr1a_required"],
                      "itc": result["manifest"]["itc_summary"], "pmt06_payable_inr": result["manifest"]["pmt06_payable_inr"],
                      "warning": CA_WARNING}), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
