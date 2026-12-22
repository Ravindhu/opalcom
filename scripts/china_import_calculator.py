"""China import landed-cost, Bill of Entry and regulatory guard calculator.

Reads shipment manifests (CSV or JSON) from data/imports/shipments/ and, for each shipment, writes one PENDING costing
file: data/staging_approvals/import_costing_<SHIPMENT_ID>.json. Nothing is filed with customs, paid, received or posted
to ERPNext from this script. The Landed Cost Voucher payload is a draft for the promoter to review.

Formulas (structural template; duty rates and treatments need CA and CHA sign-off, D9):
  FX effective        = spot INR rate x (1 + default_fx_buffer_pct / 100)
  Freight, insurance  = shipment totals (foreign), allocated per line:
                          freight and CHA/local by CBM (or weight if no CBM), insurance by FOB value
  CIF (foreign)       = FOB + allocated freight + allocated insurance
  Assessable value    = CIF x FX effective x (1 + landing_charge_pct / 100)          [landing charge 0 by default]
  BCD                 = Assessable value x bcd_pct                                    [non-creditable, COGS]
  SWS                 = BCD x sws_pct_of_bcd                                          [non-creditable, COGS]
  Customs IGST        = (Assessable value + BCD + SWS) x igst_pct                     [creditable ITC, NOT COGS]
  True landed (line)  = Assessable value + BCD + SWS + CHA/local
  True landed (unit)  = True landed (line) / qty

Every allocation is reconciled back to its shipment total; any difference is a hard failure.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from approval_store import safe_name
from common import DEFAULT_STAGING_DIR, REPO_ROOT, TWO_PLACES, load_env, now_ist, payload_hash

SHIPMENT_DIR = REPO_ROOT / "data" / "imports" / "shipments"
from config_util import load_company_profile, overlay_import_rules  # noqa: E402
RULES_PATH = REPO_ROOT / "scripts" / "config" / "import_customs_rules.json"
MANIFEST_COLUMNS = [
    "shipment_id", "supplier_name", "incoterm", "currency", "fx_rate_inr", "freight_total_foreign",
    "insurance_total_foreign", "cha_and_local_inr", "sku_code", "product_name", "hsn_code", "qty",
    "unit_fob_foreign", "unit_weight_kg", "unit_cbm", "bcd_pct", "igst_pct",
]
SHIPMENT_FIELDS = ["supplier_name", "incoterm", "currency", "fx_rate_inr", "freight_total_foreign",
                   "insurance_total_foreign", "cha_and_local_inr"]
ALLOWED_CURRENCIES = {"USD", "CNY"}
ALLOWED_INCOTERMS = {"FOB", "EXW"}
RECON_TOLERANCE = Decimal("0.01")
EXIT_REFUSED = 3


class ImportError_(RuntimeError):
    pass


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def dec(value, field: str) -> Decimal:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise ImportError_(f"{field} is not a number: {value!r}") from None
    if d < 0:
        raise ImportError_(f"{field} must not be negative")
    return d


def load_rules(path: Path) -> tuple[dict, list[str]]:
    rules = overlay_import_rules(json.loads(path.read_text(encoding="utf-8")), load_company_profile())
    warnings = []
    if rules.get("ca_verified") is not True:
        warnings.append("import rules are CA-UNVERIFIED (ca_verified: false): duty, SWS, IGST ITC and landing-charge treatment need CA and CHA sign-off (D9)")
    return rules, warnings


def read_manifest(path: Path) -> list[dict]:
    if path.suffix.lower() == ".json":
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ImportError_(f"{path.name}: JSON manifest must be a list of rows")
    else:
        with path.open(encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            missing = [c for c in MANIFEST_COLUMNS if c not in (reader.fieldnames or [])]
            if missing:
                raise ImportError_(f"{path.name} is missing columns: {missing}")
            rows = list(reader)
    return [r for r in rows if str(r.get("shipment_id", "")).strip()]


def group_shipments(rows: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(str(r["shipment_id"]).strip(), []).append(r)
    return groups


def allocate(total: Decimal, basis: list[Decimal]) -> list[Decimal]:
    """Split total by basis; the last line takes the rounding remainder so the parts sum exactly to total."""
    weight_sum = sum(basis, Decimal(0))
    if weight_sum <= 0:
        raise ImportError_("allocation basis is zero for every line")
    parts = [money(total * b / weight_sum) for b in basis[:-1]]
    parts.append(money(total) - sum(parts, Decimal(0)))
    return parts


def check_shipment_header(sid: str, lines: list[dict]) -> dict:
    head = {}
    for field in SHIPMENT_FIELDS:
        values = {str(r.get(field, "")).strip() for r in lines}
        if len(values) != 1:
            raise ImportError_(f"shipment {sid}: {field} differs between rows ({sorted(values)})")
        head[field] = values.pop()
    if head["currency"] not in ALLOWED_CURRENCIES:
        raise ImportError_(f"shipment {sid}: currency must be USD or CNY, got {head['currency']!r}")
    if head["incoterm"] not in ALLOWED_INCOTERMS:
        raise ImportError_(f"shipment {sid}: incoterm must be FOB or EXW, got {head['incoterm']!r}")
    head["fx_rate_inr"] = dec(head["fx_rate_inr"], "fx_rate_inr")
    head["freight_total_foreign"] = dec(head["freight_total_foreign"], "freight_total_foreign")
    head["insurance_total_foreign"] = dec(head["insurance_total_foreign"], "insurance_total_foreign")
    head["cha_and_local_inr"] = dec(head["cha_and_local_inr"], "cha_and_local_inr")
    if head["fx_rate_inr"] <= 0:
        raise ImportError_(f"shipment {sid}: fx_rate_inr must be positive")
    return head


def _has_word(haystack: str, phrase: str) -> bool:
    """Whole-word match on letters, so 'pp' does not fire on 'shipping' and 'tea' does not fire on 'steam'.
    Digits are not boundaries, so 'g pack' still matches '100g Pack'."""
    pattern = r"(?<![a-z])" + re.escape(phrase.lower().strip()) + r"(?![a-z])"
    return re.search(pattern, haystack) is not None


def match_watchlists(text: str, rules: dict) -> list[dict]:
    flags = []
    haystack = text.lower()
    for regime, spec in rules["watchlists"].items():
        if any(_has_word(haystack, x) for x in spec.get("exclude_if", [])):
            continue
        for word in spec.get("keywords", []):
            if _has_word(haystack, word):
                flags.append({"regime": regime, "matched_keyword": word.strip()})
                break
    return flags


REQUIRED_ACTIONS = {
    "BIS": "BIS (CRS/ISI) check before dispatch and at customs; CA/CHA to confirm applicability",
    "WPC": "WPC approval or ETA for the radio device; CA/CHA to confirm",
    "FSSAI": "FSSAI import clearance for the food product; CA/CHA to confirm",
    "CPCB_EPR": "CPCB EPR registration for plastic packaging or e-waste; CA/CHA to confirm",
    "LMPC": "Legal Metrology pre-shipment label artwork sent to the factory before dispatch",
}


def lmpc_label(sku: str, product: str, importer: dict, extra: dict) -> dict:
    fields = {
        "importer_name": importer.get("name"),
        "importer_address": importer.get("address"),
        "month_year_of_import": extra.get("month_year_of_import") or "TO_CONFIRM_ON_ARRIVAL",
        "net_quantity": extra.get("net_quantity_label") or "TO_CONFIRM",
        "mrp_inr": extra.get("mrp_inr") or "TO_CONFIRM",
        "customer_care": importer.get("customer_care"),
    }
    missing = [k for k, v in fields.items() if not v or str(v).startswith(("[REPLACE", "TO_CONFIRM"))]
    block = "\n".join([
        f"Product: {product} (SKU {sku})",
        f"Importer: {fields['importer_name']}",
        f"Address: {fields['importer_address']}",
        f"Month/Year of import: {fields['month_year_of_import']}",
        f"Net quantity: {fields['net_quantity']}",
        f"MRP: Rs {fields['mrp_inr']} (inclusive of all taxes)",
        f"Customer care: {fields['customer_care']}",
    ])
    return {"fields": fields, "missing_fields": missing, "label_text": block, "status": "INCOMPLETE" if missing else "READY"}


def process_shipment(sid: str, lines: list[dict], rules: dict, dry_run: bool) -> dict:
    head = check_shipment_header(sid, lines)
    buffer = Decimal(str(rules["default_fx_buffer_pct"])) / 100
    landing = Decimal(str(rules["landing_charge_pct"])) / 100
    sws_rate = Decimal(str(rules["sws_pct_of_bcd"])) / 100
    fx_eff = head["fx_rate_inr"] * (1 + buffer)

    parsed = []
    for r in lines:
        qty = dec(r["qty"], f"{r['sku_code']} qty")
        if qty <= 0 or qty != qty.to_integral_value():
            raise ImportError_(f"{r['sku_code']}: qty must be a whole number above zero")
        cbm = dec(r["unit_cbm"], f"{r['sku_code']} unit_cbm")
        wt = dec(r["unit_weight_kg"], f"{r['sku_code']} unit_weight_kg")
        parsed.append({
            "sku_code": str(r["sku_code"]).strip(), "product_name": str(r["product_name"]).strip(),
            "hsn_code": str(r["hsn_code"]).strip(), "qty": qty,
            "fob_foreign": qty * dec(r["unit_fob_foreign"], f"{r['sku_code']} unit_fob_foreign"),
            "cbm_total": qty * cbm, "wt_total": qty * wt,
            "bcd_pct": dec(r["bcd_pct"], f"{r['sku_code']} bcd_pct"),
            "igst_pct": dec(r["igst_pct"], f"{r['sku_code']} igst_pct"),
            "is_bulk": str(r.get("is_bulk_b2b", "")).strip().lower() in {"1", "true", "yes", "y"},
            "extra": {"net_quantity_label": r.get("net_quantity_label"), "mrp_inr": r.get("mrp_inr")},
        })

    # Freight and CHA/local follow CBM (weight if no CBM given); insurance follows FOB value.
    use_cbm = sum((p["cbm_total"] for p in parsed), Decimal(0)) > 0
    handling_basis = [p["cbm_total"] if use_cbm else p["wt_total"] for p in parsed]
    fob_basis = [p["fob_foreign"] for p in parsed]
    freight = allocate(head["freight_total_foreign"], handling_basis)
    insurance = allocate(head["insurance_total_foreign"], fob_basis)
    cha = allocate(head["cha_and_local_inr"], handling_basis)

    importer = rules["importer"]
    lines_out, totals = [], {k: Decimal(0) for k in ("fob_inr", "freight_inr", "insurance_inr", "cha_inr", "bcd_inr", "sws_inr", "igst_itc_inr", "assessable_inr", "true_landed_inr")}
    compliance, lcv_items = [], []
    for p, fr, ins, ch in zip(parsed, freight, insurance, cha):
        fob_inr = money(p["fob_foreign"] * fx_eff)
        fr_inr = money(fr * fx_eff)
        ins_inr = money(ins * fx_eff)
        cif_inr = fob_inr + fr_inr + ins_inr
        av = money(cif_inr * (1 + landing))
        bcd = money(av * p["bcd_pct"] / 100)
        sws = money(bcd * sws_rate)
        igst = money((av + bcd + sws) * p["igst_pct"] / 100)
        true_line = money(av + bcd + sws + ch)
        unit = money(true_line / p["qty"])
        lines_out.append({
            "sku_code": p["sku_code"], "product_name": p["product_name"], "hsn_code": p["hsn_code"],
            "qty": int(p["qty"]), "fob_inr": fob_inr, "freight_inr": fr_inr, "insurance_inr": ins_inr,
            "cif_inr": cif_inr, "assessable_value_inr": av, "bcd_inr": bcd, "sws_inr": sws,
            "cha_and_local_inr": money(ch), "true_landed_line_inr": true_line,
            "unit_true_landed_cost_inr": unit, "customs_igst_itc_inr": igst,
            "cogs_excludes": "customs IGST (creditable ITC)",
        })
        for k, v in (("fob_inr", fob_inr), ("freight_inr", fr_inr), ("insurance_inr", ins_inr), ("cha_inr", money(ch)),
                     ("bcd_inr", bcd), ("sws_inr", sws), ("igst_itc_inr", igst), ("assessable_inr", av),
                     ("true_landed_inr", true_line)):
            totals[k] += v
        flags = match_watchlists(f"{p['product_name']} {p['hsn_code']}", rules)
        lmpc_spec = rules["watchlists"].get("LMPC", {})
        if lmpc_spec.get("default_for_consumer_retail") and not p["is_bulk"] and not any(f["regime"] == "LMPC" for f in flags):
            flags.append({"regime": "LMPC", "matched_keyword": "default: consumer retail (not flagged bulk/B2B)"})
        actions = [REQUIRED_ACTIONS[f["regime"]] for f in flags if f["regime"] in REQUIRED_ACTIONS]
        lmpc = None
        if any(f["regime"] == "LMPC" for f in flags):
            lmpc = lmpc_label(p["sku_code"], p["product_name"], importer, p["extra"])
        compliance.append({
            "sku_code": p["sku_code"], "triggers": flags, "status": "REVIEW" if flags else "CLEAR",
            "required_actions": actions, "lmpc_label": lmpc,
        })
        lcv_items.append({"item_code": p["sku_code"], "qty": int(p["qty"]), "landed_cost_inr": str(true_line)})

    reconciliation = {
        "freight_diff_inr": str(money(sum(freight, Decimal(0)) - head["freight_total_foreign"])),
        "insurance_diff_foreign": str(money(sum(insurance, Decimal(0)) - head["insurance_total_foreign"])),
        "cha_diff_inr": str(money(sum(cha, Decimal(0)) - head["cha_and_local_inr"])),
    }
    ok = all(abs(Decimal(v)) <= RECON_TOLERANCE for v in reconciliation.values())
    if not ok:
        raise ImportError_(f"shipment {sid}: allocation does not reconcile: {reconciliation}")
    reconciliation["ok"] = True

    boe = {
        "port_code": rules.get("default_port_code") or "TO_CONFIRM",
        "boe_number": "PENDING_CHA_FILING", "boe_date": "PENDING_CHA_FILING",
        "assessable_value_inr": str(money(totals["assessable_inr"])),
        "igst_itc_inr": str(money(totals["igst_itc_inr"])),
        "gstr_2b_match": "Match Customs IGST against GSTR-2B after the BoE is filed (CA to confirm)",
        "status": "PENDING_CHA_FILING",
    }
    lcv = {
        "doctype": "Landed Cost Voucher", "status": "PENDING", "distribute_charges_based_on": "Amount",
        "taxes": [
            {"description": "Customs BCD (non-creditable)", "amount": str(money(totals["bcd_inr"]))},
            {"description": "Customs SWS (non-creditable)", "amount": str(money(totals["sws_inr"]))},
            {"description": "Freight (foreign, converted)", "amount": str(money(totals["freight_inr"]))},
            {"description": "Insurance (foreign, converted)", "amount": str(money(totals["insurance_inr"]))},
            {"description": "CHA and local charges", "amount": str(money(totals["cha_inr"]))},
        ],
        "items": lcv_items,
        "note": "Field names and the distribution option are UNVERIFIED against the live ERP. Purchase Receipt links come from ERPNext. Customs IGST is excluded (ITC).",
    }
    shipment_warnings = []
    if head["incoterm"] == "EXW":
        shipment_warnings.append("EXW: origin pickup and export clearance costs are not in the manifest; add them before costing is final")
    return {
        "shipment_id": sid, "supplier_name": head["supplier_name"], "incoterm": head["incoterm"],
        "warnings": shipment_warnings,
        "currency": head["currency"], "fx_spot_inr": str(head["fx_rate_inr"]), "fx_effective_inr": str(fx_eff.quantize(Decimal("0.0001"))),
        "fx_buffer_pct_used": str(rules["default_fx_buffer_pct"]),
        "status": "PENDING", "approved_by": None, "dry_run": dry_run, "generated_at": now_ist().isoformat(),
        "allocation_basis": "CBM" if use_cbm else "weight",
        "totals": {k: str(money(v)) for k, v in totals.items()},
        "reconciliation": reconciliation, "lines": lines_out,
        "bill_of_entry": boe, "compliance": compliance, "landed_cost_voucher": lcv,
        "margin_simulator_input": [{"candidate_id": l["sku_code"], "supplier_landed_cost_inr": str(l["unit_true_landed_cost_inr"])} for l in lines_out],
        "content_hash": payload_hash(lines_out),
    }


def run_manifests(paths: list[Path], rules: dict, staging_dir: Path, dry_run: bool) -> dict:
    rows = []
    for p in paths:
        rows += read_manifest(p)
    if not rows:
        raise ImportError_("no shipment rows found")
    results = []
    for sid, lines in group_shipments(rows).items():
        result = process_shipment(sid, lines, rules, dry_run)
        staging_dir.mkdir(parents=True, exist_ok=True)
        (staging_dir / f"import_costing_{sid}.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        results.append({"shipment_id": sid, "status": "PENDING", "lines": len(lines),
                        "true_landed_inr": result["totals"]["true_landed_inr"], "igst_itc_inr": result["totals"]["igst_itc_inr"],
                        "compliance_review_skus": [c["sku_code"] for c in result["compliance"] if c["status"] == "REVIEW"],
                        "lmpc_incomplete_skus": [c["sku_code"] for c in result["compliance"] if c["lmpc_label"] and c["lmpc_label"]["status"] == "INCOMPLETE"],
                        "written_to": str(staging_dir / f"import_costing_{sid}.json")})
    return {"status": "PENDING", "dry_run": dry_run, "shipments": results}


def is_pi_output(path: Path) -> bool:
    return path.name.startswith("pi_")


def discover(path: Path | None) -> list[Path]:
    """Manifests only. Parsed proforma outputs (pi_<ID>.csv) are not manifests and are skipped."""
    if path is None:
        files = sorted(SHIPMENT_DIR.glob("*.csv")) + sorted(SHIPMENT_DIR.glob("*.json")) if SHIPMENT_DIR.is_dir() else []
    elif path.is_dir():
        files = sorted(path.glob("*.csv")) + sorted(path.glob("*.json"))
    else:
        return [path]
    return [f for f in files if not is_pi_output(f)]


# ---------- Proforma invoice parsing (--parse-pi) ----------

PI_LINE = re.compile(
    r"^\s*([A-Za-z0-9._-]+)\s*\|\s*([^|]+?)\s*\|\s*(\d{4,8})\s*\|\s*(\d+)\s*\|\s*(\d+(?:\.\d+)?)\s*\|\s*(\d+(?:\.\d+)?)\s*\|\s*(\d+(?:\.\d+)?)\s*$"
)
PI_ID_RE = re.compile(r"(?im)^\s*Proforma Invoice No\s*[:\-]\s*([A-Za-z0-9._/-]+)\s*$")
PI_CCY_RE = re.compile(r"(?im)^\s*Currency\s*[:\-]\s*(USD|CNY|RMB)\s*$")
PI_TABLE_LIKE = re.compile(r"\|[^|]*\|[^|]*\|")
PI_COLUMNS = ["pi_id", "sku_code", "product_name", "hsn_code", "qty", "currency", "unit_fob_foreign",
              "unit_weight_kg", "unit_cbm", "source"]


def validate_pi_row(row: dict) -> list[str]:
    issues = []
    sku = row.get("sku_code", "?")
    try:
        if int(row["qty"]) <= 0:
            issues.append(f"{sku}: qty must be above zero")
    except (KeyError, TypeError, ValueError):
        issues.append(f"{sku}: qty is not a whole number")
    for field in ("unit_fob_foreign", "unit_weight_kg"):
        try:
            if Decimal(str(row[field])) <= 0:
                issues.append(f"{sku}: {field} must be above zero")
        except (KeyError, InvalidOperation, TypeError):
            issues.append(f"{sku}: {field} is missing or not a number")
    try:
        if Decimal(str(row.get("unit_cbm", ""))) < 0:
            issues.append(f"{sku}: unit_cbm cannot be negative")
    except InvalidOperation:
        issues.append(f"{sku}: unit_cbm is not a number")
    return issues


def parse_pi_text(text: str) -> dict:
    """Deterministic parse. Table rows the rule cannot read are returned as unparsed for the optional AI fallback."""
    id_m, ccy_m = PI_ID_RE.search(text), PI_CCY_RE.search(text)
    rows, unparsed, issues = [], [], []
    for line in text.splitlines():
        m = PI_LINE.match(line)
        if m:
            sku, name, hsn, qty, price, weight, cbm = m.groups()
            rows.append({"sku_code": sku, "product_name": name.strip(), "hsn_code": hsn, "qty": int(qty),
                         "unit_fob_foreign": price, "unit_weight_kg": weight, "unit_cbm": cbm, "source": "rule"})
        elif PI_TABLE_LIKE.search(line) and not line.lstrip().upper().startswith("SKU"):
            unparsed.append(line.strip())
    seen = set()
    for row in rows:
        if row["sku_code"] in seen:
            issues.append(f"{row['sku_code']}: duplicate SKU line in the proforma")
        seen.add(row["sku_code"])
        issues += validate_pi_row(row)
    currency = None
    if ccy_m:
        currency = "CNY" if ccy_m.group(1).upper() in ("CNY", "RMB") else ccy_m.group(1).upper()
    return {
        "pi_id": id_m.group(1) if id_m else None, "currency": currency, "rows": rows,
        "unparsed_table_lines": unparsed, "issues": issues,
    }


def ai_pi_rows(unparsed: list[str], *, dry_run: bool, allow_ai: bool, today) -> tuple[list[dict], str | None]:
    """Model fallback for table lines the rule could not read. Gated, logged, and never run in dry-run."""
    if not unparsed:
        return [], None
    if not allow_ai:
        return [], "table lines were not parsed; pass --ai-fallback to use the model"
    if dry_run:
        return [], "AI fallback not run in dry-run"
    import ai_fallback  # noqa: PLC0415 - imported only when the model is actually needed
    try:
        key, pricing = ai_fallback.gate(today)
    except ai_fallback.AiFallbackError as exc:
        raise ImportError_(str(exc)) from None
    prompt = ('Extract product lines from these proforma invoice table rows. Reply with JSON {"lines": [{"sku_code", '
              '"product_name", "hsn_code", "qty", "unit_fob_foreign", "unit_weight_kg", "unit_cbm"}]}. Use numbers, no units.\n'
              + "\n".join(unparsed[:200]))
    try:
        data = ai_fallback.logged_call(prompt, key, pricing)
    except ai_fallback.AiFallbackError as exc:
        raise ImportError_(str(exc)) from None
    rows = []
    for item in data.get("lines", []) if isinstance(data, dict) else []:
        if isinstance(item, dict):
            rows.append({**{k: str(item.get(k, "")) for k in ("sku_code", "product_name", "hsn_code", "unit_fob_foreign",
                                                              "unit_weight_kg", "unit_cbm")},
                         "qty": item.get("qty", ""), "source": "ai"})
    return rows, None


def run_parse_pi(path: Path, *, dry_run: bool, allow_ai: bool, output_dir: Path, today) -> dict:
    if not path.is_file():
        raise ImportError_(f"proforma file not found: {path.name}")
    if path.suffix.lower() not in (".txt", ".pdf"):
        raise ImportError_("proforma must be a .txt or .pdf file")
    text = read_pi_text(path)
    parsed = parse_pi_text(text)
    ai_rows, ai_note = ai_pi_rows(parsed["unparsed_table_lines"], dry_run=dry_run, allow_ai=allow_ai, today=today)
    for row in ai_rows:
        parsed["issues"] += validate_pi_row(row)
    rows = parsed["rows"] + ai_rows
    if not parsed["pi_id"]:
        raise ImportError_("proforma invoice number not found (expected a line 'Proforma Invoice No: ...')")
    if parsed["currency"] is None:
        raise ImportError_("currency not found or not USD / CNY; refusing to guess the price currency")
    if not rows:
        raise ImportError_("no product lines could be parsed")
    out_path = output_dir / safe_name(f"pi_{parsed['pi_id']}.csv", "proforma id")
    output_dir.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=PI_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "pi_id": parsed["pi_id"], "currency": parsed["currency"]})
    return {
        "mode": "parse-pi", "status": "PENDING", "pi_id": parsed["pi_id"], "currency": parsed["currency"],
        "lines_parsed": len(rows), "lines_from_ai": len(ai_rows), "unparsed_table_lines": len(parsed["unparsed_table_lines"]),
        "ai_note": ai_note, "issues": parsed["issues"], "written_to": str(out_path), "dry_run": dry_run,
        "content_hash": payload_hash(rows),
    }


# ---------- LMPC sticker PDFs (--generate-lmpc-pdf) ----------

def read_pi_text(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader  # noqa: PLC0415
        except ImportError:
            raise ImportError_("pypdf is not installed; pass a .txt proforma or install the pinned requirements") from None
        return "\n".join((page.extract_text() or "") for page in PdfReader(str(path)).pages)
    return path.read_text(encoding="utf-8")


def generate_lmpc(input_path: Path, rules: dict, out_dir: Path, extras: dict) -> dict:
    if not input_path.is_file():
        raise ImportError_(f"label input not found: {input_path.name}")
    with input_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        needed = {"sku_code", "product_name"}
        if not needed <= set(reader.fieldnames or []):
            raise ImportError_(f"label input needs columns {sorted(needed)}")
        products = {}
        for row in reader:
            products.setdefault(row["sku_code"].strip(), row["product_name"].strip())
    rendered, skipped = [], []
    for sku, product in products.items():
        label = lmpc_label(sku, product, rules["importer"], extras.get(sku, {}))
        if label["status"] != "READY":
            skipped.append({"sku_code": sku, "reason": "INCOMPLETE", "missing_fields": label["missing_fields"]})
            continue
        try:
            import lmpc_pdf  # noqa: PLC0415
            target = out_dir / safe_name(f"{sku}_lmpc.pdf", "SKU")
            rendered.append({"sku_code": sku, **lmpc_pdf.render(target, label["label_text"])})
        except (ValueError, OSError) as exc:
            skipped.append({"sku_code": sku, "reason": type(exc).__name__, "detail": str(exc)[:160]})
    return {
        "mode": "generate-lmpc-pdf", "status": "PENDING", "ca_verified": False,
        "rendered": rendered, "skipped": skipped,
        "pdf_count": sum(1 for r in rendered if r.get("pdf_produced")),
        "note": "Labels are drafts until the importer details and CA review are complete (D9).",
    }


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="China import landed cost, BoE fields, LMPC stickers and proforma parsing (PENDING outputs).")
    parser.add_argument("--input", type=Path, help="Manifest CSV/JSON or folder. Default: data/imports/shipments/. With --generate-lmpc-pdf: a CSV with sku_code, product_name.")
    parser.add_argument("--dry-run", action="store_true", help="Dry run (outputs are PENDING either way; nothing is filed or posted).")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--rules", type=Path, default=RULES_PATH)
    parser.add_argument("--fx-buffer", type=float, default=None,
                        help="Override FX buffer percent, e.g. 0 for the exact ICEGATE BoE rate. Default: rules file (1.5).")
    parser.add_argument("--parse-pi", type=Path, help="Parse a Chinese proforma invoice (.txt or .pdf) into data/imports/shipments/pi_<ID>.csv.")
    parser.add_argument("--ai-fallback", action="store_true", help="--parse-pi: use claude-haiku-5-5 for unparsed table lines (live only, governed, logged).")
    parser.add_argument("--pi-output-dir", type=Path, default=SHIPMENT_DIR)
    parser.add_argument("--generate-lmpc-pdf", action="store_true", help="Render 100 mm x 50 mm LMPC stickers for READY SKUs.")
    parser.add_argument("--label-extras", type=Path, help="JSON: {SKU: {net_quantity_label, mrp_inr, month_year_of_import}}.")
    parser.add_argument("--lmpc-dir", type=Path, default=DEFAULT_STAGING_DIR / "lmpc_labels")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        rules, warnings = load_rules(args.rules)
        if args.parse_pi:
            result = run_parse_pi(args.parse_pi, dry_run=args.dry_run, allow_ai=args.ai_fallback,
                                  output_dir=args.pi_output_dir, today=now_ist().date())
        elif args.generate_lmpc_pdf:
            if args.input is None:
                raise ImportError_("--generate-lmpc-pdf needs --input (CSV with sku_code, product_name)")
            extras = json.loads(args.label_extras.read_text(encoding="utf-8")) if args.label_extras else {}
            result = generate_lmpc(args.input, rules, args.lmpc_dir, extras)
        else:
            if args.fx_buffer is not None:
                if not 0 <= args.fx_buffer <= 10:
                    raise ImportError_("--fx-buffer must be between 0 and 10 percent")
                rules = {**rules, "default_fx_buffer_pct": args.fx_buffer}
            paths = discover(args.input)
            if not paths:
                raise ImportError_("no manifest files found")
            result = run_manifests(paths, rules, args.staging_dir, args.dry_run)
        result["warnings"] = warnings
    except (ImportError_, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    if warnings:
        print("WARNING: " + "; ".join(warnings), file=sys.stderr)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
