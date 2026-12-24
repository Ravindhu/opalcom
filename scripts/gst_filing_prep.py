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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from parse_gstr2b import RECON_CLASS, parse_official  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPANY_PROFILE_PATH = REPO_ROOT / "data" / "company_profile.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "gst"
RULES_PATH = REPO_ROOT / "scripts" / "config" / "gst_rules.json"
STAGING_ROOT = REPO_ROOT / "data" / "staging_approvals"
SNAPSHOT_DIR = STAGING_ROOT / "gst_filed_snapshots"
TWO = Decimal("0.01")
HEADS = ("igst", "cgst", "sgst", "cess")
H3 = ("igst", "cgst", "sgst")
# Export GST modes: WPAY (IGST paid) and WOPAY (LUT, no IGST). The ERP and export calculator use the second names.
GST_MODE_ALIASES = {"WPAY": "WITH_IGST", "WITH_IGST": "WITH_IGST", "WOPAY": "LUT_ZERO_RATED", "LUT_ZERO_RATED": "LUT_ZERO_RATED"}
DOMESTIC_KEYS = ("table4_b2b", "table5_b2c_large", "table7_b2c_small", "table9b_domestic")
EXPORT_KEYS = ("table6a_exports", "table9b_export")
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
    is_cn = yes(r["is_credit_note"])
    note_type = r.get("note_type", "").strip().lower()
    note = "credit" if is_cn else ("debit" if note_type == "debit" else "invoice")
    raw_mode = r.get("gst_mode", "").strip().upper()
    return {
        "invoice_no": r["invoice_no"].strip(), "invoice_date": r["invoice_date"].strip(),
        "channel": r["channel"].strip(), "supplier_gstin": r["supplier_gstin"].strip(),
        "place": r["place_of_supply"].strip().zfill(2), "buyer_gstin": r["buyer_gstin"].strip(),
        "hsn": r["hsn"].strip(), "qty": int(Decimal(r["qty"].strip() or "0")),
        "rate": num(r["gst_rate"]), "taxable": num(r["taxable_value"]), "cgst": num(r["cgst"]), "sgst": num(r["sgst"]),
        "igst": num(r["igst"]), "cess": num(r["cess"]), "is_cn": is_cn, "note": note, "is_note": note != "invoice",
        "original": r.get("original_invoice_no", "").strip(), "gst_mode": GST_MODE_ALIASES.get(raw_mode, raw_mode),
        "sb_no": r.get("shipping_bill_no", "").strip(), "sb_date": r.get("shipping_bill_date", "").strip(),
        "port": r.get("port_code", "").strip(), "value": num(r["invoice_value"]),
    }


def tax_total(row: dict) -> Decimal:
    return row["cgst"] + row["sgst"] + row["igst"] + row["cess"]


def sale_exception(r: dict, rules: dict) -> str | None:
    if r["channel"] == "export":
        if r["gst_mode"] not in ("LUT_ZERO_RATED", "WITH_IGST"):
            return f"unknown export gst_mode {r['gst_mode']!r} (WPAY or WOPAY expected)"
        if r["gst_mode"] == "LUT_ZERO_RATED" and r["igst"] != 0:
            return "WOPAY (LUT zero-rated) export carries IGST"
        if r["gst_mode"] == "WITH_IGST" and r["igst"] == 0 and not r["is_note"]:
            return "WPAY export carries no IGST"
        if r["is_note"]:
            return None  # export notes route to Table 9B; the shipping bill belongs to the original invoice
        if not r["sb_no"] or not r["sb_date"]:
            return "export without shipping bill number or date (excluded until filed)"
        if r["port"] not in rules["port_codes"]:
            return f"port code {r['port'] or 'blank'} not in the allowed list"
        return None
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


def is_b2cl(r: dict, threshold: Decimal) -> bool:
    return (r["channel"] != "export" and not r["buyer_gstin"] and not r["is_note"]
            and r["supplier_gstin"][:2] != r["place"] and r["value"] > threshold)


def build_gstr1(valid: list[dict], exceptions: list[dict], rules: dict) -> dict:
    threshold = money(rules["b2c_large_threshold_inr"])
    by_no = {r["invoice_no"]: r for r in valid}
    b2b, b2cl, exports, notes = [], [], [], []
    b2cs: dict[tuple, dict] = {}
    hsn: dict[str, dict] = {}

    def line_of(r):
        return {"invoice_no": r["invoice_no"], "invoice_date": r["invoice_date"], "channel": r["channel"],
                "place_of_supply": r["place"], "rate": r["rate"], "hsn": r["hsn"], "qty": r["qty"],
                "taxable": r["taxable"], "cgst": r["cgst"], "sgst": r["sgst"], "igst": r["igst"], "cess": r["cess"]}

    for r in valid:
        line = line_of(r)
        if r["channel"] == "export":
            if r["is_note"]:
                notes.append({**line, "note_type": r["note"], "scope": "export", "original_invoice_no": r["original"]})
            else:
                exports.append({**line, "gst_mode": r["gst_mode"], "shipping_bill_no": r["sb_no"],
                                "shipping_bill_date": r["sb_date"], "port_code": r["port"]})
        elif r["buyer_gstin"]:
            if r["is_note"]:
                notes.append({**line, "note_type": r["note"], "scope": "b2b", "buyer_gstin": r["buyer_gstin"],
                              "original_invoice_no": r["original"]})
            else:
                b2b.append({**line, "buyer_gstin": r["buyer_gstin"]})
        elif r["is_note"]:
            orig = by_no.get(r["original"])
            if orig is None:
                exceptions.append({"invoice_no": r["invoice_no"], "channel": r["channel"],
                                   "reason": "B2C note original not found among this period's valid rows: CA to route",
                                   "taxable_inr": r["taxable"]})
                continue
            if is_b2cl(orig, threshold):
                notes.append({**line, "note_type": r["note"], "scope": "b2cl", "original_invoice_no": r["original"]})
            else:
                bucket = b2cs.setdefault((r["place"], r["rate"]), _blank_bucket())
                for k in ("taxable", "cgst", "sgst", "igst", "cess"):
                    bucket[k] += r[k]
                bucket["qty"] += r["qty"]
                bucket["credit_note_count" if r["note"] == "credit" else "invoice_count"] += 1
        elif is_b2cl(r, threshold):
            b2cl.append({**line, "invoice_value": r["value"]})
        else:
            bucket = b2cs.setdefault((r["place"], r["rate"]), _blank_bucket())
            for k in ("taxable", "cgst", "sgst", "igst", "cess"):
                bucket[k] += r[k]
            bucket["qty"] += r["qty"]
            bucket["invoice_count"] += 1
        h = hsn.setdefault(r["hsn"], _blank_bucket())
        for k in ("taxable", "cgst", "sgst", "igst", "cess"):
            h[k] += r[k]
        h["qty"] += r["qty"]
        h["invoice_count"] += 1
    table7 = [{"place_of_supply": p, "rate": rate, **b} for (p, rate), b in sorted(b2cs.items())]
    table12 = [{"hsn": code, **b} for code, b in sorted(hsn.items())]
    totals = {
        "table4_b2b": _sum(b2b), "table5_b2c_large": _sum(b2cl), "table7_b2c_small": _sum(table7),
        "table6a_exports": _sum(exports),
        "table9b_domestic": _sum([n for n in notes if n["scope"] != "export"]),
        "table9b_export": _sum([n for n in notes if n["scope"] == "export"]),
    }
    return {"period": None, "tables": {"4_b2b": b2b, "5_b2c_large": b2cl, "6a_exports": exports,
                                       "7_b2c_small": table7, "9b_credit_debit_notes": notes, "12_hsn": table12},
            "exceptions_excluded": exceptions, "totals": totals}


def _sum(rows: list[dict]) -> dict:
    out = {k: Decimal("0") for k in ("taxable", "cgst", "sgst", "igst", "cess")}
    for r in rows:
        for k in out:
            out[k] += r[k]
    return out


def build_tcs(valid: list[dict], statement: list[dict], rules: dict) -> dict:
    """Section 52 TCS. Expected heads: IGST on inter-state marketplace net taxable; CGST and SGST (half each) on
    intra-state. A statement row is credited to the cash ledger only when every head reconciles within tolerance."""
    rate = Decimal(rules["tcs_rate_pct"]) / Decimal("100")
    tol = money(rules["variance_tolerance_inr"])
    channels = set(rules["tcs_marketplace_channels"])
    net: dict[tuple, Decimal] = {}
    for r in valid:
        if r["channel"] in channels:
            key = (r["supplier_gstin"], r["channel"], r["supplier_gstin"][:2] != r["place"])
            net[key] = net.get(key, Decimal("0")) + r["taxable"]
    stated: dict[tuple, dict] = {}
    for s_row in statement:
        key = (s_row["supplier_gstin"].strip(), s_row["channel"].strip())
        stated[key] = {"igst": num(s_row["igst_tcs_inr"]), "cgst": num(s_row["cgst_tcs_inr"]), "sgst": num(s_row["sgst_tcs_inr"])}
    accepted = {h: Decimal("0") for h in H3}
    rows, total_exp, total_stated = [], Decimal("0"), Decimal("0")
    keys = sorted({(k[0], k[1]) for k in net} | set(stated))
    for sup, ch in keys:
        inter = money(net.get((sup, ch, True), Decimal("0")))
        intra = money(net.get((sup, ch, False), Decimal("0")))
        expected = {"igst": money(inter * rate)}
        intra_total = money(intra * rate)
        expected["cgst"] = money(intra_total / 2)
        expected["sgst"] = money(intra_total - expected["cgst"])
        got = stated.get((sup, ch), {h: Decimal("0") for h in H3})
        variance = {h: money(got[h] - expected[h]) for h in H3}
        ok = all(abs(v) <= tol for v in variance.values())
        if ok:
            for h in H3:
                accepted[h] += got[h]
        total_exp += sum(expected.values())
        total_stated += sum(got.values())
        rows.append({"supplier_gstin": sup, "channel": ch,
                     "net_taxable_inter_inr": inter, "net_taxable_intra_inr": intra,
                     "expected_igst_inr": expected["igst"], "expected_cgst_inr": expected["cgst"],
                     "expected_sgst_inr": expected["sgst"],
                     "statement_igst_inr": got["igst"], "statement_cgst_inr": got["cgst"], "statement_sgst_inr": got["sgst"],
                     "variance_igst_inr": variance["igst"], "variance_cgst_inr": variance["cgst"],
                     "variance_sgst_inr": variance["sgst"],
                     "status": "OK" if ok else "REVIEW", "credit_accepted": ok})
    return {"rows": rows, "accepted_credits_by_head": {h: money(accepted[h]) for h in H3},
            "total_expected_inr": money(total_exp), "total_per_statement_inr": money(total_stated)}


# ---------- GSTR-1A ----------
def _invoice_view(r: dict) -> dict:
    return {"buyer_gstin": r["buyer_gstin"], "taxable_value": str(r["taxable"]), "cgst": str(r["cgst"]),
            "sgst": str(r["sgst"]), "igst": str(r["igst"]), "shipping_bill_no": r["sb_no"],
            "is_credit_note": "yes" if r["is_cn"] else "no"}


def build_gstr1a(all_rows: list[dict], snapshot: dict | None) -> dict:
    zero = {h: "0.00" for h in H3}
    if snapshot is None:
        return {"gstr1a_required": False, "reason": "no GSTR-1 snapshot for this period", "deltas": [],
                "tax_delta_inr": dict(zero), "tax_delta_by_scope": {"domestic": dict(zero), "export": dict(zero)}}
    filed = {i["invoice_no"]: i for i in snapshot.get("invoices", [])}
    current = {r["invoice_no"]: r for r in all_rows}
    deltas = []
    by_scope = {sc: {h: Decimal("0") for h in H3} for sc in ("domestic", "export")}

    def add(kind, inv, field, was, now, scope):
        deltas.append({"invoice_no": inv, "delta_type": kind, "field": field, "filed_value": was, "current_value": now,
                       "scope": scope, "action": "CA_REVIEW"})

    for inv, r in current.items():
        scope = "export" if r["channel"] == "export" else "domestic"
        if inv not in filed:
            add("LATE_CREDIT_NOTE" if r["is_cn"] else "MISSED_INVOICE", inv, "invoice", "absent", "present", scope)
            for h in H3:
                by_scope[scope][h] += r[h]
            continue
        f = filed[inv]
        cur = _invoice_view(r)
        if cur["buyer_gstin"] != f["buyer_gstin"]:
            add("REVISED_B2B_GSTIN", inv, "buyer_gstin", f["buyer_gstin"], cur["buyer_gstin"], scope)
        if cur["shipping_bill_no"] != f.get("shipping_bill_no", ""):
            add("SHIPPING_BILL_UPDATE", inv, "shipping_bill_no", f.get("shipping_bill_no", ""), cur["shipping_bill_no"], scope)
        for field in ("taxable_value", "cgst", "sgst", "igst"):
            if Decimal(cur[field]) != Decimal(f[field]):
                add("VALUE_CHANGE", inv, field, f[field], cur[field], scope)
        for h in H3:
            by_scope[scope][h] += Decimal(cur[h]) - Decimal(f[h])
    for inv, f in filed.items():
        if inv not in current:
            scope = "export" if f.get("channel") == "export" else "domestic"
            add("REMOVED_FROM_LEDGER", inv, "invoice", "present", "absent", scope)
            for h in H3:
                by_scope[scope][h] -= Decimal(f[h])
    total = {h: money(by_scope["domestic"][h] + by_scope["export"][h]) for h in H3}
    return {"gstr1a_required": bool(deltas), "reason": "deltas found" if deltas else "zero deltas",
            "deltas": deltas, "tax_delta_inr": {h: str(total[h]) for h in H3},
            "tax_delta_by_scope": {sc: {h: str(money(v)) for h, v in by_scope[sc].items()} for sc in by_scope}}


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
    for row in rows:
        row["recon_class"] = RECON_CLASS[row["status"]]
    return {"rows": rows, "summary": summary, "eligible_itc_inr": eligible, "blocked_17_5_inr": blocked,
            "held_tax_inr": held}


# ---------- Foreign services / ads reverse charge (RCM, import of services) ----------
def _no_rcm() -> dict:
    return {"liability_igst": Decimal("0"), "itc_igst": Decimal("0"), "blocked_igst": Decimal("0")}


def build_rcm(rows: list[dict], rules: dict) -> dict:
    """Import of services under RCM (IGST). Tax is computed on the base INR value only; bank forex markup is excluded.
    RCM tax is always payable (GSTR-3B 3.1(d)). ITC (4A(2)) is blocked for invoices dated before GST registration.
    Rows whose type is not 'import' are excluded and listed."""
    reg = date.fromisoformat(rules["gst_registration_date"])
    out, excluded = [], []
    for r in rows:
        if r["type"].strip().lower() != "import":
            excluded.append({"invoice_no": r["invoice_no"], "reason": f"type {r['type']!r} is not import: not handled by RCM"})
            continue
        base = money(num(r["base_inr"]))
        rate = num(r["rate_pct"])
        igst = money(base * rate / Decimal("100"))
        pre = date.fromisoformat(r["invoice_date"].strip()) < reg
        out.append({"vendor": r["vendor"].strip(), "invoice_no": r["invoice_no"].strip(), "invoice_date": r["invoice_date"].strip(),
                    "service_type": r["service_type"].strip(), "currency": r["currency"].strip(),
                    "base_inr": base, "forex_markup_excluded_inr": money(num(r["forex_markup_inr"])),
                    "rate_pct": rate, "rcm_igst_inr": igst,
                    "status": "BLOCKED_PRE_REGISTRATION" if pre else "ELIGIBLE",
                    "eligible_igst_inr": Decimal("0") if pre else igst,
                    "blocked_igst_inr": igst if pre else Decimal("0"),
                    "reason": ("invoice dated before GST registration: liability paid, ITC blocked (CA to confirm)"
                               if pre else "RCM liability and ITC (4A(2)) in the same return")})
    return {"rows": out, "excluded": excluded,
            "liability_igst": money(sum(r["rcm_igst_inr"] for r in out)),
            "itc_igst": money(sum(r["eligible_igst_inr"] for r in out)),
            "blocked_igst": money(sum(r["blocked_igst_inr"] for r in out))}


# ---------- GSTR-3B ----------
def settle(liability: dict, credits: dict) -> dict:
    """Statutory offset order (Sec 49(5), 49A, 49B, Rule 88A). CGST and SGST never offset each other.
    1. IGST credit: IGST liability, then CGST liability, then SGST liability.
    2. CGST credit: CGST liability, then IGST liability.
    3. SGST/UTGST credit: SGST liability, then IGST liability.
    Each step only runs when the earlier steps are exhausted for that credit."""
    left = {h: money(liability.get(h, 0)) for h in H3}
    avail = {h: money(credits.get(h, 0)) for h in H3}
    used = {h: Decimal("0") for h in H3}
    trail = []

    def pay(liab_head: str, credit_head: str) -> None:
        amount = min(left[liab_head], avail[credit_head])
        if amount > 0:
            left[liab_head] -= amount
            avail[credit_head] -= amount
            used[liab_head] += amount
            trail.append({"liability": liab_head, "credit": credit_head, "amount": str(money(amount))})

    pay("igst", "igst")
    pay("cgst", "igst")
    pay("sgst", "igst")
    pay("cgst", "cgst")
    pay("igst", "cgst")
    pay("sgst", "sgst")
    pay("igst", "sgst")
    return {"remaining_liability": left, "itc_used": used, "remaining_credit": avail, "trail": trail}


def build_gstr3b(gstr1: dict, deltas: dict, itc_recon: dict, ledger: dict, tcs: dict, rcm: dict | None = None) -> dict:
    rcm = rcm or _no_rcm()
    t = gstr1["totals"]
    dom = {h: money(sum(t[k][h] for k in DOMESTIC_KEYS)) for h in HEADS}
    exp = {h: money(sum(t[k][h] for k in EXPORT_KEYS)) for h in HEADS}
    for h in H3:
        dom[h] = money(dom[h] + Decimal(deltas["tax_delta_by_scope"]["domestic"][h]))
        exp[h] = money(exp[h] + Decimal(deltas["tax_delta_by_scope"]["export"][h]))
    liab = {h: money(dom[h] + exp[h]) for h in HEADS}
    liab["igst"] = money(liab["igst"] + rcm["liability_igst"])
    eligible = {h: money(itc_recon["eligible_itc_inr"][h] + (rcm["itc_igst"] if h == "igst" else 0)) for h in H3}
    itc_pass = settle(liab, eligible)
    cash_balances = {h: money(ledger.get(h, 0)) for h in HEADS}
    cash_credits = {h: money(cash_balances[h] + tcs["accepted_credits_by_head"][h]) for h in H3}
    cash_pass = settle(itc_pass["remaining_liability"], cash_credits)
    per_head, payable_total = {}, Decimal("0")
    for h in H3:
        payable = money(cash_pass["remaining_liability"][h])
        payable_total += payable
        per_head[h.upper()] = {"liability": liab[h], "itc_used": money(itc_pass["itc_used"][h]),
                               "cash_ledger_used": money(cash_pass["itc_used"][h]), "payable_cash": payable}
    cess_payable = money(liab["cess"] - min(liab["cess"], cash_balances["cess"]))
    per_head["CESS"] = {"liability": liab["cess"], "itc_used": Decimal("0"),
                        "cash_ledger_used": money(min(liab["cess"], cash_balances["cess"])), "payable_cash": cess_payable}
    payable_total += cess_payable
    notes = [
        "Interest, late fee and any waiver for past periods are not computed. CA to confirm.",
        "Offset order follows Sec 49(5) and Rule 88A. The cash ledger uses the same order after ITC. CA to confirm.",
        "Table 3.1(a) carries domestic outward tax. Table 3.1(b) carries zero-rated exports, WPAY and WOPAY, with IGST paid.",
        "Credit notes: B2B, export and B2CL notes go to Table 9B. B2CS notes are netted in Table 7.",
        "TCS credits to the cash ledger under the heads in the TCS statement, only for rows that reconcile. REVIEW rows are not credited.",
        "ITC shown is only MATCHED_ELIGIBLE. MISSING_IN_2B and AMOUNT_MISMATCH rows are held and not claimed.",
        "RCM on foreign services is computed on the base INR value. Forex markup is excluded. 3.1(d) carries the liability, 4A(2) the eligible ITC. CA to confirm.",
        "Invoices dated before GST registration: RCM liability is paid, ITC is blocked. CA to confirm.",
    ]
    review = [r["supplier_gstin"] + "/" + r["channel"] for r in tcs["rows"] if not r["credit_accepted"]]
    if review:
        notes.append(f"TCS rows held for review (not credited): {', '.join(review)}")
    return {
        "table_3_1": {"a_domestic_outward_taxable": money(sum(t[k]["taxable"] for k in DOMESTIC_KEYS)),
                      "a_tax": {h: dom[h] for h in HEADS},
                      "b_zero_rated_exports_taxable": money(sum(t[k]["taxable"] for k in EXPORT_KEYS)),
                      "b_tax": {h: exp[h] for h in HEADS}, "d_reverse_charge_igst": rcm["liability_igst"]},
        "table_4": {"a_itc_available_eligible": eligible,
                    "a2_import_of_services_igst": rcm["itc_igst"],
                    "b_ineligible_17_5": {"tax_inr": itc_recon["blocked_17_5_inr"]},
                    "blocked_pre_registration_igst": rcm["blocked_igst"],
                    "held_not_claimed_tax_inr": itc_recon["held_tax_inr"]},
        "table_6_1": {"per_head": per_head, "total_pmt06_payable_inr": money(payable_total),
                      "offset_trail": {"itc": itc_pass["trail"], "cash_ledger": cash_pass["trail"]}},
        "gstr1a_deltas_applied": deltas["tax_delta_inr"], "gstr1a_deltas_by_scope": deltas["tax_delta_by_scope"],
        "notes": notes,
    }


def render_md(period: str, gstr3b: dict) -> str:
    lines = [f"> **{CA_WARNING}**", "", f"# GSTR-3B draft: {period}", "", f"Status: `{STATUS}`  ·  `ca_verified: false`", ""]
    lines += ["## Table 3.1", "", f"- (a) domestic outward taxable value: {gstr3b['table_3_1']['a_domestic_outward_taxable']}",
              f"- (b) zero-rated exports taxable value: {gstr3b['table_3_1']['b_zero_rated_exports_taxable']}",
              f"- Liability: IGST {gstr3b['table_3_1']['a_tax']['igst']}, CGST {gstr3b['table_3_1']['a_tax']['cgst']}, "
              f"SGST {gstr3b['table_3_1']['a_tax']['sgst']}, Cess {gstr3b['table_3_1']['a_tax']['cess']}", "",
              f"- (b) zero-rated exports tax paid (WPAY): IGST {gstr3b['table_3_1']['b_tax']['igst']}",
              f"- (d) inward supplies under reverse charge (RCM): IGST {gstr3b['table_3_1']['d_reverse_charge_igst']}", "",
              "## Table 4 (ITC)", "", f"- 4(A) eligible: {gstr3b['table_4']['a_itc_available_eligible']}",
              f"- 4(A)(2) import of services (RCM) eligible IGST: {gstr3b['table_4']['a2_import_of_services_igst']}",
              f"- 4(A)(2) blocked, pre-registration IGST: {gstr3b['table_4']['blocked_pre_registration_igst']}",
              f"- 4(B) ineligible under 17(5): {gstr3b['table_4']['b_ineligible_17_5']['tax_inr']}",
              f"- Held, not claimed: {gstr3b['table_4']['held_not_claimed_tax_inr']}", "",
              "## Table 6.1 (PMT-06 cash payable)", "", "| Head | Liability | ITC used | Cash ledger used | Payable |", "|---|---|---|---|---|"]
    for head, v in gstr3b["table_6_1"]["per_head"].items():
        lines.append(f"| {head} | {v['liability']} | {v['itc_used']} | {v['cash_ledger_used']} | {v['payable_cash']} |")
    lines += ["", f"**Net cash payable (INR): {gstr3b['table_6_1']['total_pmt06_payable_inr']}**", "", "## Notes", ""]
    lines += [f"- {n}" for n in gstr3b["notes"]]
    return "\n".join(lines) + "\n"


# ---------- filing-figures.md ----------
def render_filing_figures(period: str, gstr1: dict, amend: dict, itc: dict, gstr3b: dict, rcm: dict,
                          exceptions: list[dict], registration_note: str = "") -> str:
    t = gstr1["totals"]
    t31, t4, t61 = gstr3b["table_3_1"], gstr3b["table_4"], gstr3b["table_6_1"]
    L = ["# DRAFT — PENDING CA REVIEW", "", f"> {CA_WARNING}", "",
         f"**Period:** {period} · **Status:** `{STATUS}` · **ca_verified:** `false`", "",
         "All figures are INR. They come from fixtures or the input folder and are not a tax determination (D9).", "",
         "## GSTR-1 outward supplies", "", "| Table | Taxable | IGST | CGST | SGST | Cess |", "|---|---|---|---|---|---|"]
    for key, label in [("table4_b2b", "4 B2B"), ("table5_b2c_large", "5 B2C large"), ("table6a_exports", "6A exports"),
                       ("table7_b2c_small", "7 B2C small (net of credit notes)"), ("table9b_domestic", "9B domestic notes"),
                       ("table9b_export", "9B export notes")]:
        v = t[key]
        L.append(f"| {label} | {v['taxable']} | {v['igst']} | {v['cgst']} | {v['sgst']} | {v['cess']} |")
    L += ["", f"GSTR-1 exceptions excluded: {len(gstr1['exceptions_excluded'])}", "",
          "## GSTR-1A amendments", "",
          f"- Required: {'yes' if amend['gstr1a_required'] else 'no'} ({amend['reason']})",
          f"- Tax delta IGST {amend['tax_delta_inr']['igst']}, CGST {amend['tax_delta_inr']['cgst']}, SGST {amend['tax_delta_inr']['sgst']}", "",
          "## ITC reconciliation (GSTR-2B and BoE)", "", "| Status | Count |", "|---|---|"]
    for status, v in itc["summary"].items():
        L.append(f"| {status} | {v['count']} |")
    L += ["", f"- Eligible IGST {itc['eligible_itc_inr']['igst']}, CGST {itc['eligible_itc_inr']['cgst']}, SGST {itc['eligible_itc_inr']['sgst']}",
          f"- Blocked under 17(5): {itc['blocked_17_5_inr']}; held, not claimed: {itc['held_tax_inr']}",
          f"- Foreign services RCM: liability IGST {rcm['liability_igst']}, eligible ITC {rcm['itc_igst']}, "
          f"blocked (pre-registration) {rcm['blocked_igst']}",
          f"- {registration_note}" if registration_note else "", "",
          "## GSTR-3B draft", "",
          f"- 3.1(a) domestic outward taxable {t31['a_domestic_outward_taxable']}; tax IGST {t31['a_tax']['igst']}, "
          f"CGST {t31['a_tax']['cgst']}, SGST {t31['a_tax']['sgst']}",
          f"- 3.1(b) zero-rated exports taxable {t31['b_zero_rated_exports_taxable']}; tax IGST {t31['b_tax']['igst']}",
          f"- 3.1(d) reverse charge IGST {t31['d_reverse_charge_igst']}", "",
          "| Head | Liability | ITC used | Cash ledger used | Payable |", "|---|---|---|---|---|"]
    for head, v in t61["per_head"].items():
        L.append(f"| {head} | {v['liability']} | {v['itc_used']} | {v['cash_ledger_used']} | {v['payable_cash']} |")
    L += ["", f"**Net cash payable (PMT-06, INR): {t61['total_pmt06_payable_inr']}**", "", "## Open items for the CA", ""]
    L += [f"- {n}" for n in gstr3b["notes"]]
    if exceptions:
        L += ["", "## Sales exceptions (excluded)", ""] + [f"- {e['invoice_no']}: {e['reason']}" for e in exceptions]
    L += ["", "Manual portal steps (GSTR-1 on the 11th, GSTR-2B re-run on the 14th, GSTR-3B and PMT-06 on the 18th to 20th) are in "
          "`skills/gst-filing-manager/SKILL.md`. Nothing here is uploaded, filed or paid.", ""]
    return "\n".join(L)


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


def resolve_registration(rules: dict, *, source: str, profile_path: Path) -> tuple[str, str]:
    """GST registration date for RCM pre-registration blocking.
    source 'profile': read gst_registration_date from the git-ignored company profile. A file with no valid date is
    refused. An absent file is refused too, so a VPS with a missing profile never falls back silently.
    source 'fixture': use gst_rules.json. This is the explicit opt-in for fixture packets, tests and local dry runs."""
    if source == "fixture":
        return rules["gst_registration_date"], "FIXTURE (gst_rules.json; fixture source requested)"
    if profile_path.exists():
        value = str(json.loads(profile_path.read_text(encoding="utf-8")).get("gst_registration_date", "")).strip()
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise GstError("data/company_profile.json needs gst_registration_date as YYYY-MM-DD") from exc
        return value, "data/company_profile.json"
    raise GstError("data/company_profile.json is absent: pass --registration-source fixture for a fixture-only dry run")


def run_period(period: str, *, input_dir: Path, import_dir: Path, snapshot_dir: Path, output_dir: Path,
               rules: dict, registration_source: str = "fixture",
               profile_path: Path = COMPANY_PROFILE_PATH) -> dict:
    validate_period(period)
    reg_date, reg_source = resolve_registration(rules, source=registration_source, profile_path=profile_path)
    rules = {**rules, "gst_registration_date": reg_date}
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
    raw_2b = json.loads((input_dir / f"gstr2b_{period}.json").read_text(encoding="utf-8"))
    gstr2b = parse_official(raw_2b) if "data" in raw_2b else raw_2b
    boes = load_import_boes(import_dir, period)
    itc = build_itc_recon(purchases, gstr2b, boes, rules)
    ledger = json.loads((input_dir / f"cash_ledger_{period}.json").read_text(encoding="utf-8"))
    foreign_path = input_dir / f"foreign_services_{period}.csv"
    rcm = build_rcm([r for r in read_csv(foreign_path) if r["invoice_date"].startswith(period)], rules) \
        if foreign_path.exists() else {**_no_rcm(), "rows": [], "excluded": []}
    gstr3b = build_gstr3b(gstr1, amend, itc, ledger, tcs, rcm)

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
    write_csv(output_dir / f"foreign_rcm_{yyyymm}.csv", rcm["rows"] or [{"status": "NONE"}])
    g3 = {**head, "gstr": "GSTR-3B", **gstr3b}
    write_json(output_dir / f"gstr3b_draft_{yyyymm}.json", g3)
    (output_dir / f"gstr3b_draft_{yyyymm}.md").write_text(render_md(period, gstr3b), encoding="utf-8")
    (output_dir / "filing-figures.md").write_text(
        render_filing_figures(period, gstr1, amend, itc, gstr3b, rcm, exceptions,
                              registration_note=f"Registration date used for RCM blocking: {reg_date} (source: {reg_source})"),
        encoding="utf-8")
    manifest = {**head, "registration_date": reg_date, "registration_date_source": reg_source,
                "gstr2b_format": gstr2b.get("source_format", "INTERNAL_FIXTURE_SHAPE"), "files": sorted(p.name for p in output_dir.iterdir() if p.name != "packet_manifest.json"),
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
    parser.add_argument("--registration-source", choices=("profile", "fixture"), default="profile",
                        help="profile: read data/company_profile.json (fixture fallback only if absent). fixture: gst_rules.json.")
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    period = validate_period(args.period)
    yyyymm = period.replace("-", "")
    out_dir = args.output_dir or (STAGING_ROOT / f"gst_packet_{yyyymm}")
    result = run_period(period, input_dir=args.input_dir, import_dir=args.import_dir or args.input_dir,
                        snapshot_dir=args.snapshot_dir, output_dir=out_dir, rules=load_rules(),
                        registration_source=args.registration_source)
    print(json.dumps(jsonable({"status": STATUS, "ca_verified": False, "period": period, "packet": str(out_dir),
                      "gstr1a_required": result["manifest"]["gstr1a_required"],
                      "itc": result["manifest"]["itc_summary"], "pmt06_payable_inr": result["manifest"]["pmt06_payable_inr"],
                      "warning": CA_WARNING}), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
