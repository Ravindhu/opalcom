"""India export pricing, zero-rated GST (LUT / IGST) and FEMA realization module.

Mode quote:      export manifest for B2B_CARGO, AMAZON_GLOBAL_FBA and B2C_COURIER_CSBV.
                 Per SKU: net INR realization, export margin against the model's floor, GST refund / ITC tracking,
                 shipping bill fields, and a PENDING ERPNext payload draft.
Mode fema-audit: foreign-currency receivables. Ages each open item against the RBI realization window and checks
                 e-BRC and FIRC proof.

Structural template (D9): LUT, RoDTEP, Duty Drawback, IGST refund basis, FEMA windows and watchlists need CA and CHA
sign-off. Every output is PENDING (D8). Nothing is filed with customs or the bank, posted to ERPNext or sent to a
marketplace from this script. Live mode is not built and is refused.

Formulas:
  Gross FOB INR     = qty x target_unit_price_foreign x fx_rate_inr
  Net INR realization = Gross FOB INR x (1 - fx_haircut_pct / 100)
  RoDTEP / DBK INR  = Gross FOB INR x rate %          (rates are placeholders until CA/CHA confirm)
  Total cost        = ex-factory + export packaging + allocated freight + allocated insurance + allocated CHA/port
  Core margin %     = (Net INR realization - Total cost) / Net INR realization           (excludes incentives)
  Total margin %    = (Net INR realization + RoDTEP + DBK - Total cost) / Net INR realization (includes incentives)
  Floor decision    = Core margin % ALWAYS (owner decision 2026-12-21). RoDTEP and DBK are upside, reported in Total margin % only.
  Freight, CHA      = allocated by CBM x qty (weight x qty if no CBM), insurance by gross value
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from china_import_calculator import ImportError_ as CalcError
from china_import_calculator import allocate, match_watchlists
from common import DEFAULT_STAGING_DIR, REPO_ROOT, TWO_PLACES, load_env, now_ist, payload_hash

from config_util import load_company_profile, overlay_export_rules  # noqa: E402
RULES_PATH = REPO_ROOT / "scripts" / "config" / "export_rules.json"
EXPORT_DIR = REPO_ROOT / "data" / "imports" / "exports"
MODELS = ("B2B_CARGO", "AMAZON_GLOBAL_FBA", "B2C_COURIER_CSBV")
INCOTERMS = ("EXW", "FOB", "CIF", "DDP")
GST_MODES = ("LUT_ZERO_RATED", "WITH_IGST")
CURRENCIES = ("USD", "EUR", "GBP", "AED")
TODO_LUT_ARN = "TODO_LUT_ARN"
RECON_TOLERANCE = Decimal("0.01")
EXIT_REFUSED = 3

MANIFEST_COLUMNS = [
    "export_id", "export_model", "buyer_or_destination_fc", "destination_country", "incoterm", "gst_mode",
    "currency", "fx_rate_inr", "freight_total_foreign", "insurance_total_foreign", "cha_and_port_inr", "sku_code",
    "product_name", "hsn_code", "qty", "ex_factory_cost_inr", "export_packaging_inr", "unit_weight_kg", "unit_cbm",
    "target_unit_price_foreign", "rodtep_pct", "dbk_pct", "domestic_itc_paid_inr",
]
HEADER_FIELDS = [
    "export_model", "buyer_or_destination_fc", "destination_country", "incoterm", "gst_mode", "currency",
    "fx_rate_inr", "freight_total_foreign", "insurance_total_foreign", "cha_and_port_inr",
]
RECEIVABLE_COLUMNS = [
    "invoice_id", "export_model", "buyer", "destination_country", "currency", "invoice_amount_foreign",
    "realized_amount_foreign", "shipment_date", "ebrc_no", "firc_no",
]


class ExportError(CalcError):
    pass


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def pct_of(part: Decimal, base: Decimal) -> Decimal:
    return (part / base * 100).quantize(TWO_PLACES, rounding=ROUND_HALF_UP) if base > 0 else Decimal("0.00")


def num(value, field: str, *, positive: bool = False) -> Decimal:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise ExportError(f"{field} is not a number: {value!r}") from None
    if d < 0 or (positive and d == 0):
        raise ExportError(f"{field} must be {'above zero' if positive else 'zero or more'}")
    return d


def load_rules(path: Path) -> tuple[dict, list[str]]:
    rules = overlay_export_rules(json.loads(path.read_text(encoding="utf-8")), load_company_profile())
    warnings = []
    if rules.get("ca_verified") is not True:
        warnings.append("export rules are CA-UNVERIFIED (ca_verified: false): LUT, RoDTEP, Duty Drawback, IGST refund basis, FEMA windows and watchlists need CA and CHA sign-off (D9)")
    return rules, warnings


def read_rows(path: Path, columns: list[str]) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in columns if c not in (reader.fieldnames or [])]
        if missing:
            raise ExportError(f"{path.name} is missing columns: {missing}")
        return [r for r in reader if str(r.get(columns[0], "")).strip()]


def group(rows: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(str(r["export_id"]).strip(), []).append(r)
    return groups


def check_header(eid: str, lines: list[dict], rules: dict) -> tuple[dict, list[str], list[str]]:
    head = {}
    for field in HEADER_FIELDS:
        values = {str(r.get(field, "")).strip() for r in lines}
        if len(values) != 1:
            raise ExportError(f"export {eid}: {field} differs between rows ({sorted(values)})")
        head[field] = values.pop()
    if head["export_model"] not in MODELS:
        raise ExportError(f"export {eid}: export_model must be one of {MODELS}, got {head['export_model']!r}")
    if head["incoterm"] not in INCOTERMS:
        raise ExportError(f"export {eid}: incoterm must be one of {INCOTERMS}, got {head['incoterm']!r}")
    if head["gst_mode"] not in GST_MODES:
        raise ExportError(f"export {eid}: gst_mode must be one of {GST_MODES}, got {head['gst_mode']!r}")
    if head["currency"] not in CURRENCIES:
        raise ExportError(f"export {eid}: currency must be one of {CURRENCIES}, got {head['currency']!r}")
    head["fx_rate_inr"] = num(head["fx_rate_inr"], f"export {eid} fx_rate_inr", positive=True)
    head["freight_total_foreign"] = num(head["freight_total_foreign"], f"export {eid} freight_total_foreign")
    head["insurance_total_foreign"] = num(head["insurance_total_foreign"], f"export {eid} insurance_total_foreign")
    head["cha_and_port_inr"] = num(head["cha_and_port_inr"], f"export {eid} cha_and_port_inr")

    warnings, compliance = [], []
    if head["incoterm"] == "DDP":
        warnings.append("DDP: the seller bears destination duties and delivery. Those costs are not in this costing. CA review required.")
    elif head["incoterm"] == "CIF":
        warnings.append("CIF: freight and insurance are seller costs and are included in this costing.")
    elif head["incoterm"] == "EXW":
        warnings.append("EXW: the buyer normally arranges freight. Confirm the freight total is seller-paid before relying on this margin.")
    if head["gst_mode"] == "LUT_ZERO_RATED" and rules["lut"]["lut_arn"] == TODO_LUT_ARN:
        compliance.append("PROMINENT: LUT_ZERO_RATED but lut_arn is still TODO_LUT_ARN. Do not raise zero-rated export invoices until the LUT is filed and its ARN is entered in scripts/config/export_rules.json (CA to confirm).")
    return head, warnings, compliance


def process_export(eid: str, lines: list[dict], rules: dict, haircut_pct: Decimal) -> dict:
    head, warnings, compliance_warnings = check_header(eid, lines, rules)
    model, gst_mode = head["export_model"], head["gst_mode"]
    fx = head["fx_rate_inr"]
    factor = Decimal(1) - haircut_pct / Decimal(100)
    floor = Decimal(str(rules["margin_floor_pct"][model]))
    rodtep_default = Decimal(str(rules["incentives"]["rodtep"]["default_pct"]))
    dbk_default = Decimal(str(rules["incentives"]["duty_drawback"]["default_pct"]))
    # The floor always applies to core margin (owner decision 2026-12-21). RoDTEP and DBK are upside only.

    rows = []
    for r in lines:
        sku = str(r["sku_code"]).strip()
        qty_d = num(r["qty"], f"{sku} qty", positive=True)
        if qty_d != qty_d.to_integral_value():
            raise ExportError(f"{sku}: qty must be a whole number")
        qty = int(qty_d)
        price = num(r["target_unit_price_foreign"], f"{sku} target_unit_price_foreign", positive=True)
        ex_unit = num(r["ex_factory_cost_inr"], f"{sku} ex_factory_cost_inr")
        pack_unit = num(r["export_packaging_inr"], f"{sku} export_packaging_inr")
        wt = num(r["unit_weight_kg"], f"{sku} unit_weight_kg")
        cbm = num(r["unit_cbm"], f"{sku} unit_cbm")
        rodtep_pct = num(r.get("rodtep_pct") or rodtep_default, f"{sku} rodtep_pct")
        dbk_pct = num(r.get("dbk_pct") or dbk_default, f"{sku} dbk_pct")
        itc = num(r["domestic_itc_paid_inr"], f"{sku} domestic_itc_paid_inr")
        gross_inr = money(qty * price * fx)
        rows.append({
            "sku": sku, "raw": r, "qty": qty, "price": price, "ex_unit": ex_unit, "pack_unit": pack_unit,
            "gross_inr": gross_inr, "net_inr": money(gross_inr * factor),
            "cbm_total": qty * cbm, "wt_total": qty * wt,
            "rodtep_pct": rodtep_pct, "dbk_pct": dbk_pct, "itc": money(itc),
        })

    freight_inr = money(head["freight_total_foreign"] * fx)
    ins_inr = money(head["insurance_total_foreign"] * fx)
    cha_inr = money(head["cha_and_port_inr"])
    use_cbm = sum((x["cbm_total"] for x in rows), Decimal(0)) > 0
    handling = [x["cbm_total"] if use_cbm else x["wt_total"] for x in rows]
    fr_alloc = allocate(freight_inr, handling)
    ins_alloc = allocate(ins_inr, [x["gross_inr"] for x in rows])
    cha_alloc = allocate(cha_inr, handling)

    total_gross = sum((x["gross_inr"] for x in rows), Decimal(0))
    if model == "B2C_COURIER_CSBV" and total_gross > Decimal(str(rules["courier_csbv_value_limit_inr"])):
        compliance_warnings.append(f"CSB-V value limit exceeded: export value {money(total_gross)} INR is above {rules['courier_csbv_value_limit_inr']}. Not a CSB-V candidate; CA/CHA to confirm the shipping bill type.")

    port_code = rules["port_codes"][rules["default_port_by_model"][model]]
    out_lines = []
    totals = {k: Decimal(0) for k in ("gross_fob_inr", "net_realization_inr", "rodtep_inr", "dbk_inr", "total_cost_inr", "margin_inr")}
    for x, f, i, c in zip(rows, fr_alloc, ins_alloc, cha_alloc):
        r = x["raw"]
        rodtep = money(x["gross_inr"] * x["rodtep_pct"] / 100)
        dbk = money(x["gross_inr"] * x["dbk_pct"] / 100)
        realization = x["net_inr"] + rodtep + dbk
        ex_total = money(x["qty"] * x["ex_unit"])
        pack_total = money(x["qty"] * x["pack_unit"])
        cost = ex_total + pack_total + f + i + c
        core_margin = money(x["net_inr"] - cost)
        total_margin = money(x["net_inr"] + rodtep + dbk - cost)
        core_pct = pct_of(core_margin, x["net_inr"])
        total_pct = pct_of(total_margin, x["net_inr"])
        margin = core_margin
        margin_pct = core_pct
        margin_status = "PASS" if margin_pct >= floor else "REJECTED_BELOW_FLOOR"

        if gst_mode == "LUT_ZERO_RATED":
            gst = {"mode": gst_mode, "rfd01_unutilised_itc_refund_inr": str(x["itc"]), "igst_refund_inr": "0.00"}
        else:
            igst_pct = Decimal(str(rules["export_igst_pct_for_with_igst"]["default_pct"]))
            gst = {"mode": gst_mode, "igst_refund_inr": str(money(x["gross_inr"] * igst_pct / 100)), "rfd01_unutilised_itc_refund_inr": "0.00"}

        flags = match_watchlists(f"{r['product_name']} {r['hsn_code']}", rules)
        hold = any(rules["watchlists"][fl["regime"]].get("hold") for fl in flags)
        compliance_status = "HOLD" if hold else ("REVIEW" if flags else "CLEAR")

        totals["gross_fob_inr"] += x["gross_inr"]
        totals["net_realization_inr"] += x["net_inr"]
        totals["rodtep_inr"] += rodtep
        totals["dbk_inr"] += dbk
        totals["total_cost_inr"] += cost
        totals["margin_inr"] += margin
        out_lines.append({
            "sku_code": x["sku"], "product_name": str(r["product_name"]).strip(), "hsn_code": str(r["hsn_code"]).strip(),
            "qty": x["qty"], "target_price_foreign": str(x["price"]),
            "gross_fob_inr": str(x["gross_inr"]), "net_realization_inr": str(x["net_inr"]),
            "rodtep_inr": str(rodtep), "dbk_inr": str(dbk), "realization_inr": str(money(realization)),
            "ex_factory_unit_inr": str(x["ex_unit"]), "ex_factory_inr": str(ex_total), "packaging_inr": str(pack_total),
            "freight_alloc_inr": str(f), "insurance_alloc_inr": str(i), "cha_alloc_inr": str(c),
            "total_cost_inr": str(money(cost)), "margin_inr": str(margin), "margin_pct": str(margin_pct),
            "core_margin_inr": str(core_margin), "core_margin_pct": str(core_pct),
            "total_margin_inr": str(total_margin), "total_margin_pct": str(total_pct),
            "margin_basis": "CORE_EXCLUDES_INCENTIVES",
            "margin_floor_pct": str(floor), "margin_status": margin_status,
            "gst": gst, "compliance_status": compliance_status, "triggers": flags,
            "shipping_bill": {"shipping_bill_no": "PENDING_FILING", "shipping_bill_date": "PENDING_FILING", "port_code": port_code},
            "unit_weight_kg": str(r["unit_weight_kg"]).strip(), "unit_cbm": str(r["unit_cbm"]).strip(),
            "export_packaging_unit_inr": str(x["pack_unit"]),
            "rodtep_pct": str(x["rodtep_pct"]), "dbk_pct": str(x["dbk_pct"]),
        })

    recon = {
        "freight_diff_inr": str(money(sum(fr_alloc, Decimal(0)) - freight_inr)),
        "insurance_diff_inr": str(money(sum(ins_alloc, Decimal(0)) - ins_inr)),
        "cha_diff_inr": str(money(sum(cha_alloc, Decimal(0)) - cha_inr)),
    }
    if not all(abs(Decimal(v)) <= RECON_TOLERANCE for v in recon.values()):
        raise ExportError(f"export {eid}: allocation does not reconcile: {recon}")
    recon["ok"] = True

    passing = [l for l in out_lines if l["margin_status"] == "PASS" and l["compliance_status"] != "HOLD"]
    excluded = [l["sku_code"] for l in out_lines if l not in passing]
    if model == "AMAZON_GLOBAL_FBA":
        erp_payload = {
            "doctype": "Stock Entry", "stock_entry_type": "Material Transfer",
            "to_warehouse": head["buyer_or_destination_fc"],
            "note": "Export of stock to an overseas FBA warehouse. This is a stock transfer, not a sale. No Sales Invoice until the marketplace sells the stock (CLAUDE.md 3A(1)).",
            "items": [{"item_code": l["sku_code"], "qty": l["qty"], "basic_rate": l["ex_factory_unit_inr"]} for l in passing],
        }
    else:
        erp_payload = {
            "doctype": "Sales Invoice", "customer": head["buyer_or_destination_fc"], "currency": head["currency"],
            "conversion_rate": str(fx), "custom_export_id": eid, "custom_gst_mode": gst_mode,
            "items": [{"item_code": l["sku_code"], "qty": l["qty"], "rate": l["target_price_foreign"]} for l in passing],
        }
    erp_payload.update({"status": "PENDING", "field_names_verified": False, "excluded_skus": excluded})

    margin_pcts = [Decimal(l["margin_pct"]) for l in out_lines]
    return {
        "export_id": eid, "export_model": model, "incoterm": head["incoterm"], "gst_mode": gst_mode,
        "buyer_or_destination_fc": head["buyer_or_destination_fc"], "destination_country": head["destination_country"],
        "currency": head["currency"], "fx_spot_inr": str(fx), "fx_haircut_pct_used": str(haircut_pct),
        "fx_effective_inr": str((fx * factor).quantize(Decimal("0.0001"))),
        "status": "PENDING", "approved_by": None, "generated_at": now_ist().isoformat(),
        "allocation_basis": "CBM" if use_cbm else "weight",
        "warnings": warnings, "compliance_warnings": compliance_warnings,
        "totals": {k: str(money(v)) for k, v in totals.items()},
        "min_margin_pct": str(min(margin_pcts)),
        "margin_floor_breaches": [l["sku_code"] for l in out_lines if l["margin_status"] != "PASS"],
        "hold_skus": [l["sku_code"] for l in out_lines if l["compliance_status"] == "HOLD"],
        "reconciliation": recon,
        "lines": out_lines,
        "gstr1_table_6a": {"table": "6A", "shipping_bill_no": "PENDING_FILING", "shipping_bill_date": "PENDING_FILING",
                           "port_code": port_code, "status": "PENDING_FILING",
                           "note": "Export readiness only. Filled after the shipping bill is issued (CA to confirm)."},
        "erp_payload": erp_payload,
        "content_hash": payload_hash(out_lines),
    }


def audit_receivables(rows: list[dict], rules: dict, as_of: date) -> dict:
    fema = rules["fema"]
    lead = int(fema["warning_lead_days"])
    std = int(fema["standard_realization_limit_days"])
    fba = int(fema["overseas_warehouse_limit_days"])
    fba_models = set(fema["overseas_warehouse_models"])
    items, settled = [], 0
    for r in rows:
        inv_id = str(r["invoice_id"]).strip()
        model = str(r["export_model"]).strip()
        if model not in MODELS:
            raise ExportError(f"{inv_id}: export_model must be one of {MODELS}")
        cur = str(r["currency"]).strip()
        if cur not in CURRENCIES:
            raise ExportError(f"{inv_id}: currency must be one of {CURRENCIES}")
        inv = num(r["invoice_amount_foreign"], f"{inv_id} invoice_amount_foreign", positive=True)
        realized = num(r.get("realized_amount_foreign") or "0", f"{inv_id} realized_amount_foreign")
        outstanding = inv - realized
        if outstanding <= 0:
            settled += 1
            continue
        try:
            shipped = date.fromisoformat(str(r["shipment_date"]).strip())
        except ValueError:
            raise ExportError(f"{inv_id}: shipment_date must be YYYY-MM-DD") from None
        age = (as_of - shipped).days
        limit = fba if model in fba_models else std
        warn = limit - lead  # 210 for standard exports, 390 for overseas warehouse stock
        flags = []
        if age >= warn:
            flags.append("AGE_WARNING")
        if age > limit:
            flags.append("BREACH_REALIZATION_WINDOW")
        ebrc = str(r.get("ebrc_no") or "").strip()
        firc = str(r.get("firc_no") or "").strip()
        if not ebrc:
            flags.append("MISSING_EBRC")
        if realized > 0 and not firc:
            flags.append("MISSING_FIRC")
        status = "ESCALATE_CA" if "BREACH_REALIZATION_WINDOW" in flags else ("ACTION" if flags else "OK")
        items.append({
            "invoice_id": inv_id, "export_model": model, "buyer": str(r.get("buyer", "")).strip(),
            "destination_country": str(r.get("destination_country", "")).strip(), "currency": cur,
            "outstanding_foreign": str(money(outstanding)), "shipment_date": shipped.isoformat(),
            "age_days": age, "window_limit_days": limit, "days_left": limit - age, "flags": flags, "status": status,
        })
    summary = {
        "open_items": len(items), "settled_skipped": settled,
        "breaches": sum(1 for i in items if "BREACH_REALIZATION_WINDOW" in i["flags"]),
        "age_warning": sum(1 for i in items if "AGE_WARNING" in i["flags"]),
        "missing_ebrc": sum(1 for i in items if "MISSING_EBRC" in i["flags"]),
        "missing_firc": sum(1 for i in items if "MISSING_FIRC" in i["flags"]),
    }
    return {"as_of": as_of.isoformat(), "items": items, "summary": summary}


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="India export pricing, LUT/IGST refund tracking and FEMA realization audit (PENDING outputs).")
    parser.add_argument("--mode", choices=("quote", "fema-audit"), required=True)
    parser.add_argument("--input", type=Path, help="quote: manifest CSV or folder (default data/imports/exports/). fema-audit: receivables CSV (required).")
    parser.add_argument("--dry-run", action="store_true", help="Required. Live mode is not built (D8).")
    parser.add_argument("--fx-haircut", type=float, default=None, help="Override FX haircut percent (0-5). Default: rules file (1.0).")
    parser.add_argument("--as-of", help="fema-audit reference date, YYYY-MM-DD. Default: today (IST).")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--rules", type=Path, default=RULES_PATH)
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        if not args.dry_run:
            raise ExportError("live mode is not built: ERPNext Sales Invoice / Stock Entry pushes and ERPNext receivable reads are not implemented. Use --dry-run (D8).")
        rules, warnings = load_rules(args.rules)
        if args.mode == "quote":
            if args.fx_haircut is not None:
                if not 0 <= args.fx_haircut <= 5:
                    raise ExportError("--fx-haircut must be between 0 and 5 percent")
                haircut = Decimal(str(args.fx_haircut))
            else:
                haircut = Decimal(str(rules["default_fx_haircut_pct"]))
            if args.input is None:
                paths = sorted(EXPORT_DIR.glob("*.csv")) if EXPORT_DIR.is_dir() else []
            else:
                paths = sorted(args.input.glob("*.csv")) if args.input.is_dir() else [args.input]
            if not paths:
                raise ExportError("no manifest files found")
            rows = []
            for p in paths:
                rows += read_rows(p, MANIFEST_COLUMNS)
            if not rows:
                raise ExportError("no export rows found")
            results = []
            for eid, lines in group(rows).items():
                out = process_export(eid, lines, rules, haircut)
                args.staging_dir.mkdir(parents=True, exist_ok=True)
                out_path = args.staging_dir / f"export_costing_{eid}.json"
                out_path.write_text(json.dumps(out, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
                results.append({
                    "export_id": eid, "export_model": out["export_model"], "status": "PENDING",
                    "lines": len(out["lines"]), "totals": out["totals"], "min_margin_pct": out["min_margin_pct"],
                    "margin_floor_breaches": out["margin_floor_breaches"], "hold_skus": out["hold_skus"],
                    "compliance_warnings": out["compliance_warnings"], "warnings": out["warnings"],
                    "written_to": str(out_path),
                })
            result = {"mode": "quote", "status": "PENDING", "dry_run": True, "exports": results}
        else:
            if args.input is None or args.input.is_dir():
                raise ExportError("fema-audit needs --input <receivables CSV>. ERPNext receivable reads are not built.")
            as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
            rows = read_rows(args.input, RECEIVABLE_COLUMNS)
            audit = audit_receivables(rows, rules, as_of)
            args.staging_dir.mkdir(parents=True, exist_ok=True)
            out_path = args.staging_dir / f"fema_audit_{as_of.isoformat()}.json"
            out = {"status": "PENDING", "approved_by": None, "generated_at": now_ist().isoformat(), **audit}
            out_path.write_text(json.dumps(out, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
            result = {"mode": "fema-audit", "status": "PENDING", "dry_run": True, "as_of": as_of.isoformat(),
                      "summary": audit["summary"], "written_to": str(out_path)}
        result["warnings"] = warnings
    except (CalcError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    if warnings:
        print("WARNING: " + "; ".join(warnings), file=sys.stderr)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
