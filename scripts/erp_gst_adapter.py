"""ERPNext v15 + Frappe India Compliance adapter. Maps exported Sales Invoice, Purchase Invoice, Payment Entry and
Customs Bill of Entry records into the internal GST packet shapes. Dry-run only.

STATUS: ALL doctype names, field names and value formats below are UNVERIFIED against the live or staging ERP. They are
the expected names from the project request and the India Compliance app. Nothing is confirmed until the owner signs off a
staging schema check and the CA reviews the mappings. The live HTTP path stays refused (exit 3) until then.

Mapping (see also doc/agent/ERP_GST_FIELD_MAPPINGS.md):
  Sales Invoice          name -> invoice_no | posting_date -> invoice_date | customer_gstin -> buyer_gstin
                         place_of_supply "33-Tamil Nadu" -> place code 33, checked against the state table
                         gst_category Overseas -> channel export | ecommerce_gstin set -> channel marketplace_erp
                         is_reverse_charge -> reverse_charge flag | is_return 1 -> credit note (return_against = original)
                         items[].gst_hsn_code -> hsn | taxes[].account_head IGST/CGST/SGST -> tax heads
  Purchase Invoice       name -> invoice_no | supplier_gstin | is_reverse_charge | ineligibility_reason -> blocked category
                         items[].item_group -> category | taxes[] -> tax heads
  Payment Entry          name -> payment_ref | posting_date -> txn_date | paid_amount -> credit_inr | reference_no -> utr
  Customs Bill of Entry  name -> shipment_id | boe_number | posting_date -> boe_date | igst_amount -> igst_itc
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gst_filing_prep as gfp  # noqa: E402
from gst_filing_prep import CA_WARNING, STATUS, money, write_csv, write_json  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "erp"
STAGING_ROOT = REPO_ROOT / "data" / "staging_approvals"
SCHEMA_VERIFIED = False  # flip only after a staging schema check is signed off by the owner and the CA
EXIT_REFUSED = 3
PLACE_RE = re.compile(r"^(\d{2})-(.+)$")
TAX_HEADS = ("IGST", "CGST", "SGST")
INELIGIBLE = {"Ineligible As Per Section 17(5)": "section_17_5_ineligible",
              "ITC Restricted Due To PoS": "ineligible_pos",
              "Ineligible Other": "ineligible_other"}
LIVE_REFUSAL = ("live ERPNext reads are refused. The schema is UNVERIFIED (SCHEMA_VERIFIED = False). This adapter runs on "
                "fixture exports only (use --dry-run).")


class AdapterError(ValueError):
    pass


def parse_place(value: str, state_codes: dict) -> tuple[str, list[str]]:
    """'33-Tamil Nadu' -> ('33', []). Name and code must agree with the state table, or a warning is returned."""
    match = PLACE_RE.match((value or "").strip())
    if not match:
        raise AdapterError(f"place_of_supply {value!r} is not in the 'NN-State Name' format")
    code, name = match.group(1), match.group(2).strip()
    warnings = []
    if name in state_codes and state_codes[name] != code:
        warnings.append(f"PLACE_NAME_CODE_MISMATCH: {name} is {state_codes[name]} in the state table, export says {code}")
    if name not in state_codes:
        warnings.append(f"PLACE_NAME_UNKNOWN: {name!r} is not in the state table")
    return code, warnings


def tax_heads(taxes: list[dict]) -> dict:
    heads = {h: Decimal("0") for h in TAX_HEADS}
    for row in taxes or []:
        head = str(row.get("account_head", "")).split(" - ")[0].strip().upper()
        if head not in heads:
            raise AdapterError(f"unknown tax account head {row.get('account_head')!r}")
        heads[head] += money(row.get("tax_amount", 0))
    return heads


def _gstin_warning(gstin: str, code: str) -> list[str]:
    gstin = (gstin or "").strip().upper()
    if gstin and gstin[:2] != code:
        return [f"GSTIN_STATE_MISMATCH: GSTIN starts {gstin[:2]} but place of supply is {code}"]
    return []


def adapt_sales_invoice(rec: dict, rules: dict) -> dict:
    code, warnings = parse_place(rec["place_of_supply"], rules["state_codes"])
    warnings += _gstin_warning(rec.get("customer_gstin", ""), code)
    taxable = sum((money(i["base_net_amount"]) for i in rec.get("items", [])), Decimal("0"))
    heads = tax_heads(rec.get("taxes", []))
    sign = -1 if int(rec.get("is_return", 0)) else 1
    if sign < 0:
        taxable, heads = -taxable, {h: -v for h, v in heads.items()}
    category = rec.get("gst_category", "")
    if category == "Overseas":
        channel = "export"
    elif rec.get("ecommerce_gstin"):
        channel = "marketplace_erp"
    else:
        channel = "webshop"
    if int(rec.get("is_reverse_charge", 0)):
        warnings.append("REVERSE_CHARGE_ON_SALE: outward reverse charge is not handled by this packet (CA to route)")
    return {"invoice_no": rec["name"], "invoice_date": rec["posting_date"], "channel": channel,
            "supplier_gstin": rec["company_gstin"], "place_of_supply": code, "buyer_gstin": rec.get("customer_gstin", ""),
            "hsn": (rec.get("items") or [{}])[0].get("gst_hsn_code", ""), "qty": sum(int(i.get("qty", 0)) for i in rec.get("items", [])),
            "taxable_value": money(taxable), "gst_rate": str((rec.get("items") or [{}])[0].get("gst_rate", "")),
            "cgst": money(heads["CGST"]), "sgst": money(heads["SGST"]), "igst": money(heads["IGST"]), "cess": "0.00",
            "is_credit_note": "yes" if sign < 0 else "no", "original_invoice_no": rec.get("return_against", ""),
            "gst_mode": rec.get("gst_mode", ""), "invoice_value": money(rec.get("grand_total", 0)) * sign,
            "warnings": warnings}


def adapt_purchase_invoice(rec: dict) -> dict:
    reason = rec.get("ineligibility_reason", "") or ""
    if reason and reason not in INELIGIBLE:
        raise AdapterError(f"unknown ineligibility_reason {reason!r}")
    items = rec.get("items", [])
    category = INELIGIBLE.get(reason) or str((items[0] if items else {}).get("item_group", "general")).strip().lower().replace(" ", "_")
    heads = tax_heads(rec.get("taxes", []))
    taxable = sum((money(i["base_net_amount"]) for i in items), Decimal("0"))
    return {"invoice_no": rec["name"], "invoice_date": rec["posting_date"], "supplier_gstin": rec["supplier_gstin"],
            "category": category, "taxable_value": money(taxable), "cgst": money(heads["CGST"]),
            "sgst": money(heads["SGST"]), "igst": money(heads["IGST"]),
            "reverse_charge": bool(int(rec.get("is_reverse_charge", 0)))}


def adapt_payment_entry(rec: dict) -> dict:
    return {"payment_ref": rec["name"], "txn_date": rec["posting_date"], "credit_inr": money(rec["paid_amount"]),
            "utr": str(rec.get("reference_no", "")).strip(), "mode": rec.get("mode_of_payment", "")}


def adapt_bill_of_entry(rec: dict) -> dict:
    return {"shipment_id": rec["name"], "boe_number": str(rec.get("boe_number", "")).strip(),
            "boe_date": rec.get("posting_date", ""), "igst_itc": money(rec.get("igst_amount", 0))}


def run_dry(input_dir: Path, output_dir: Path, rules: dict) -> dict:
    def load(name):
        return json.loads((input_dir / name).read_text(encoding="utf-8"))
    sales = [adapt_sales_invoice(r, rules) for r in load("sales_invoices.json")]
    purchases = [adapt_purchase_invoice(r) for r in load("purchase_invoices.json")]
    payments = [adapt_payment_entry(r) for r in load("payment_entries.json")]
    boes = [adapt_bill_of_entry(r) for r in load("bills_of_entry.json")]
    warnings = [{"invoice_no": s["invoice_no"], "warning": w} for s in sales for w in s["warnings"]]
    output_dir.mkdir(parents=True, exist_ok=True)
    head = {"status": STATUS, "ca_verified": False, "warning": CA_WARNING, "schema_verified": SCHEMA_VERIFIED,
            "live_effect": "none"}
    summary = {**head, "sales": len(sales), "purchases": len(purchases), "payments": len(payments), "boes": len(boes),
               "warnings": warnings, "purchases_reverse_charge": sum(1 for p in purchases if p["reverse_charge"])}
    write_csv(output_dir / "erp_sales_mapped.csv", [{k: v for k, v in s.items() if k != "warnings"} for s in sales])
    write_csv(output_dir / "erp_purchases_mapped.csv", purchases)
    write_csv(output_dir / "erp_payments_mapped.csv", payments)
    write_csv(output_dir / "erp_boes_mapped.csv", boes)
    write_json(output_dir / "erp_adapter_summary.json", summary)
    return summary


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ERPNext / India Compliance adapter (dry-run only; schema unverified).")
    parser.add_argument("--dry-run", action="store_true", help="Fixture exports only (the default).")
    parser.add_argument("--live", action="store_true", help="Refused until the staging schema is verified and live client built.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--output-dir", type=Path, default=STAGING_ROOT / "erp_adapter")
    args = parser.parse_args(argv)
    if args.live:
        reason = LIVE_REFUSAL if not SCHEMA_VERIFIED else "live client not built in this release"
        print(json.dumps({"status": "REFUSED", "reason": reason}, indent=2))
        return EXIT_REFUSED
    summary = run_dry(args.input_dir, args.output_dir, gfp.load_rules())
    print(json.dumps(gfp.jsonable({k: summary[k] for k in ("status", "ca_verified", "schema_verified", "sales",
                                                          "purchases", "payments", "boes")}), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
