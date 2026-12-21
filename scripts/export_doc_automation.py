"""Export paperwork automation: CHA handover packet, shipping bill / e-BRC parser and CA-ready RFD-01 draft.

Modes
  cha-packet   CHA and customs handover packet: commercial invoice (JSON and Markdown), carton-wise packing list,
               and a line-by-line CHA checklist with regulatory flags.
  parse-doc    ICEGATE Shipping Bill / LEO and DGFT e-BRC / bank FIRC field extraction. Deterministic rules first.
               The Haiku fallback is opt-in, gated and logged.
  rfd01-draft  CA-ready GST RFD-01 Statement 3 and GSTR-1 Table 6A draft CSVs, joined to parsed documents.

Rules: repo-relative paths. Every output is PENDING (D8). Nothing is filed with ICEGATE, DGFT, the GST portal or
ERPNext from this script. CA sign-off (D9) is required before any GST portal upload.
The AI fallback is the only external call. It needs a real ANTHROPIC_API_KEY, a complete price entry for
claude-haiku-5-5, a governor state of OK, and the explicit --ai-fallback flag. Each call is logged with log_ai_usage.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ai_cost_governor import DEFAULT_CONFIG as GOV_CONFIG
from ai_cost_governor import DEFAULT_USAGE_LOG
from ai_cost_governor import status as governor_status
from common import DEFAULT_STAGING_DIR, REPO_ROOT, TWO_PLACES, load_env, now_ist, payload_hash
from export_calculator import MANIFEST_COLUMNS, RULES_PATH, ExportError, group, load_rules, money, num, process_export, read_rows
from log_ai_usage import record_call

FIXTURES = REPO_ROOT / "scripts" / "tests" / "fixtures"
PRICING_PATH = REPO_ROOT / "scripts" / "config" / "ai_pricing.json"
RFD_FIXTURE = FIXTURES / "rfd01_export_ledger_sample.csv"
HAIKU = "claude-haiku-5-5"
API_URL = "https://api.anthropic.com/v1/messages"
EXIT_REFUSED = 3
CURRENCIES = ("USD", "EUR", "GBP", "AED")
GST_PORTAL_BANNER = (
    "DRAFT FOR CA REVIEW (D9). ca_verified: false. Do not upload to the GST portal until the Chartered "
    "Accountant has signed off. Export types and eligible ITC are structural drafts."
)
GSTIN_RE = re.compile(r"^\d{2}[A-Z0-9]{13}$")

# Document field specs: name -> (label regex, kind). Kinds: text, date, amount, currency.
SHIPPING_BILL_FIELDS = {
    "shipping_bill_no": (r"Shipping\s+Bill\s+(?:No\.?|Number)", "text"),
    "shipping_bill_date": (r"Shipping\s+Bill\s+Date", "date"),
    "port_code": (r"Port\s+Code", "text"),
    "leo_date": (r"LEO\s+Date", "date"),
    "fob_value_inr": (r"FOB\s+Value\s*\(\s*INR\s*\)", "amount"),
    "fob_value_foreign": (r"FOB\s+Value\s*\(\s*Foreign\s*\)", "amount"),
    "currency": (r"Currency", "currency"),
    "invoice_no": (r"Invoice\s+(?:No\.?|Number)", "text"),
    "rodtep_amount_inr": (r"RoDTEP\s+Amount\s*\(\s*INR\s*\)", "amount"),
    "dbk_amount_inr": (r"DBK\s+Amount\s*\(\s*INR\s*\)", "amount"),
}
SHIPPING_BILL_REQUIRED = ["shipping_bill_no", "shipping_bill_date", "port_code", "fob_value_foreign", "currency", "invoice_no"]
EBRC_FIELDS = {
    "ebrc_no": (r"e-?BRC\s+(?:No\.?|Number)", "text"),
    "ebrc_date": (r"e-?BRC\s+Date", "date"),
    "bank_name": (r"Bank\s+Name", "text"),
    "ifsc_ad_code": (r"IFSC\s*/\s*AD\s+Code|AD\s+Code", "text"),
    "shipping_bill_no": (r"Shipping\s+Bill\s+(?:No\.?|Number)", "text"),
    "realized_amount_foreign": (r"Realized\s+Amount\s*\(\s*Foreign\s*\)", "amount"),
    "realization_date": (r"Realization\s+Date", "date"),
    "currency": (r"Currency", "currency"),
}
EBRC_REQUIRED = ["ebrc_no", "ebrc_date", "shipping_bill_no", "realized_amount_foreign", "realization_date", "currency"]
DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y", "%d %b %Y")
COSTING_LINE_KEYS = [
    "sku_code", "product_name", "hsn_code", "qty", "target_price_foreign", "gross_fob_inr", "rodtep_pct", "dbk_pct",
    "unit_weight_kg", "unit_cbm", "export_packaging_unit_inr", "compliance_status", "margin_status", "triggers", "shipping_bill",
]
COSTING_TOP_KEYS = ["export_id", "export_model", "incoterm", "gst_mode", "currency", "buyer_or_destination_fc", "destination_country", "lines"]
RFD_COLUMNS = [
    "GSTIN", "Invoice No", "Invoice Date", "Invoice Value INR", "Export Type", "Port Code", "Shipping Bill No",
    "Shipping Bill Date", "EGM Ref", "e-BRC No", "e-BRC Date", "Realized Foreign Currency", "Eligible Unutilized ITC INR",
]
TABLE6A_COLUMNS = [
    "Export Type", "Invoice Number", "Invoice Date", "Invoice Value", "Port Code", "Shipping Bill Number",
    "Shipping Bill Date", "Rate", "Taxable Value", "Integrated Tax", "Cess",
]
PACKET_CHECKLIST_COLUMNS = [
    "export_id", "sku_code", "hsn_code", "product_name", "qty", "currency", "fob_value_foreign", "fob_value_inr",
    "rodtep_pct", "dbk_pct", "compliance_status", "regulatory_flags", "required_action", "margin_status",
    "packet_included", "exclusion_reason", "port_code", "shipping_bill_no",
]


# ---------- shared helpers ----------

def _label_value(text: str, label: str) -> str | None:
    match = re.search(rf"(?im)^\s*(?:{label})\s*[:\-]\s*(.+?)\s*$", text)
    return match.group(1).strip() if match else None


def normalise(kind: str, raw: str | None) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    if kind == "date":
        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(raw.strip(), fmt).date().isoformat(), None
            except ValueError:
                continue
        return None, f"unreadable date: {raw}"
    if kind == "amount":
        cleaned = re.sub(r"[^0-9.\-]", "", raw)
        try:
            return str(Decimal(cleaned).quantize(TWO_PLACES)), None
        except InvalidOperation:
            return None, f"unreadable amount: {raw}"
    if kind == "currency":
        match = re.search(r"\b(USD|EUR|GBP|AED)\b", raw.upper())
        return (match.group(1), None) if match else (None, f"unsupported currency: {raw}")
    return raw.strip(), None


def extract_fields(text: str, spec: dict) -> tuple[dict, list[str]]:
    fields, issues = {}, []
    for name, (label, kind) in spec.items():
        value, problem = normalise(kind, _label_value(text, label))
        fields[name] = value
        if problem:
            issues.append(f"{name}: {problem}")
    return fields, issues


def detect_doc_type(text: str) -> str:
    if re.search(r"e-?BRC|\bFIRC\b", text, re.IGNORECASE):
        return "ebrc"
    if re.search(r"shipping\s+bill", text, re.IGNORECASE):
        return "shipping-bill"
    raise ExportError("cannot tell the document type; pass --doc-type shipping-bill or ebrc")


def read_text(path: Path) -> str:
    if not path.exists():
        raise ExportError(f"file not found: {path.name}")
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise ExportError("pypdf is not installed: install the pinned requirement or pass a .txt export") from None
        reader = PdfReader(str(path))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    return path.read_text(encoding="utf-8")


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


# ---------- Mode A: CHA handover packet ----------

def load_costing(input_path: Path, export_id: str | None, rules: dict, haircut: Decimal) -> dict:
    if input_path.suffix.lower() == ".json":
        data = json.loads(input_path.read_text(encoding="utf-8"))
        missing = [k for k in COSTING_TOP_KEYS if k not in data]
        if missing:
            raise ExportError(f"costing JSON is missing {missing}; re-run export_calculator.py --mode quote to refresh it")
        for line in data["lines"]:
            absent = [k for k in COSTING_LINE_KEYS if k not in line]
            if absent:
                raise ExportError(f"costing JSON line {line.get('sku_code', '?')} is missing {absent}; re-run export_calculator.py --mode quote")
        if export_id and data["export_id"] != export_id:
            raise ExportError(f"costing JSON is for {data['export_id']}, not {export_id}")
        return data
    groups = group(read_rows(input_path, MANIFEST_COLUMNS))
    if not groups:
        raise ExportError("no export rows found")
    if export_id is None:
        if len(groups) != 1:
            raise ExportError(f"{input_path.name} holds {len(groups)} exports; pass --export-id ({sorted(groups)})")
        export_id = next(iter(groups))
    if export_id not in groups:
        raise ExportError(f"export {export_id} is not in {input_path.name}")
    return process_export(export_id, groups[export_id], rules, haircut)


def packing_rows(lines: list[dict], cfg: dict) -> tuple[list[dict], list[str]]:
    tare = Decimal(str(cfg["carton_tare_kg"]))
    max_gross = Decimal(str(cfg["max_carton_gross_kg"]))
    rows, warnings, carton_no = [], [], 0
    for line in lines:
        sku, qty = line["sku_code"], int(line["qty"])
        unit_w = Decimal(str(line["unit_weight_kg"]))
        unit_cbm = Decimal(str(line["unit_cbm"]))
        if unit_w <= 0:
            raise ExportError(f"{sku}: unit_weight_kg must be above zero to build the packing list")
        per_carton = int((max_gross - tare) // unit_w)
        if per_carton < 1:
            per_carton = 1
            warnings.append(f"{sku}: one unit exceeds the carton weight limit; packed one per carton")
        remaining = qty
        while remaining > 0:
            q = min(per_carton, remaining)
            remaining -= q
            carton_no += 1
            net = (q * unit_w).quantize(Decimal("0.001"))
            gross = (net + tare).quantize(Decimal("0.001"))
            cbm = (q * unit_cbm).quantize(Decimal("0.0001"))
            rows.append({"carton_no": carton_no, "sku_code": sku, "hsn_code": line["hsn_code"], "qty": q,
                         "net_weight_kg": str(net), "gross_weight_kg": str(gross), "product_cbm_m3": str(cbm)})
    total_net = sum((Decimal(r["net_weight_kg"]) for r in rows), Decimal(0))
    total_gross = sum((Decimal(r["gross_weight_kg"]) for r in rows), Decimal(0))
    total_cbm = sum((Decimal(r["product_cbm_m3"]) for r in rows), Decimal(0))
    rows.append({"carton_no": "TOTAL", "sku_code": "", "hsn_code": "", "qty": sum(r["qty"] for r in rows if r["carton_no"] != "TOTAL"),
                 "net_weight_kg": str(total_net), "gross_weight_kg": str(total_gross), "product_cbm_m3": str(total_cbm)})
    return rows, warnings


def required_actions_for(triggers: list[dict], rules: dict) -> str:
    return "; ".join(rules["required_actions"][t["regime"]] for t in triggers if t["regime"] in rules["required_actions"])


def render_invoice_md(inv: dict) -> str:
    ex, cs = inv["exporter"], inv["consignee"]
    lines = [
        f"# Commercial Invoice (DRAFT, {inv['status']}, ca_verified: false)", "",
        f"**Export ID:** {inv['export_id']}  |  **Invoice No:** {inv['invoice_no']}  |  **Invoice Date:** {inv['invoice_date']}", "",
        "## Exporter", f"- Legal name: {ex['legal_name']}", f"- Address: {ex['address']}",
        f"- IEC: {ex['iec']}", f"- GSTIN: {ex['gstin']}", f"- AD Code: {inv['ad_code']}", "",
        "## Consignee", f"- Name: {cs['name']}", f"- Country: {cs['country']}", f"- Address: {cs['address']}", "",
        f"**Incoterm:** {inv['incoterm']}  |  **Currency:** {inv['currency']}  |  "
        f"**Country of origin:** {inv['country_of_origin']}  |  **Port:** {inv['port_code']}", "",
        "## Lines", "| Sl | SKU | Description | HSN | Qty | Unit price | Amount |", "|---|---|---|---|---|---|---|",
    ]
    for ln in inv["lines"]:
        lines.append(f"| {ln['sl_no']} | {ln['sku_code']} | {ln['description']} | {ln['hsn_code']} | {ln['qty']} | "
                     f"{ln['unit_price_foreign']} | {ln['amount_foreign']} |")
    lines += [f"| | | **Total** | | {inv['total_qty']} | | {inv['total_value_foreign']} |", "", "## Declarations"]
    lines += [f"- {d}" for d in inv["declarations"]]
    lines += ["", "## Blockers"] + ([f"- {b}" for b in inv["blockers"]] or ["- None"])
    lines += ["", "## Excluded from this packet"] + ([f"- {e['sku_code']}: {', '.join(e['reasons'])}" for e in inv["excluded"]] or ["- None"])
    return "\n".join(lines) + "\n"


def build_cha_packet(costing: dict, rules: dict, out_dir: Path, dry_run: bool) -> dict:
    eid = costing["export_id"]
    exporter, packing_cfg = rules["exporter"], rules["packing"]
    blockers, excluded, included, checklist = [], [], [], []
    if costing["gst_mode"] == "LUT_ZERO_RATED" and rules["lut"]["lut_arn"] == "TODO_LUT_ARN":
        blockers.append("LUT ARN is still TODO_LUT_ARN: a zero-rated shipment cannot be declared to the CHA until the LUT ARN is entered in scripts/config/export_rules.json.")
    for line in costing["lines"]:
        reasons = []
        if line["compliance_status"] == "HOLD":
            reasons.append("regulatory HOLD")
        if line["margin_status"] != "PASS":
            reasons.append("margin below floor")
        if reasons:
            excluded.append({"sku_code": line["sku_code"], "reasons": reasons})
        else:
            included.append(line)
        flags = [t["regime"] for t in line["triggers"]]
        qty = int(line["qty"])
        price = Decimal(str(line["target_price_foreign"]))
        checklist.append({
            "export_id": eid, "sku_code": line["sku_code"], "hsn_code": line["hsn_code"], "product_name": line["product_name"],
            "qty": qty, "currency": costing["currency"], "fob_value_foreign": str(money(qty * price)),
            "fob_value_inr": line["gross_fob_inr"], "rodtep_pct": line["rodtep_pct"], "dbk_pct": line["dbk_pct"],
            "compliance_status": line["compliance_status"], "regulatory_flags": ", ".join(flags),
            "required_action": required_actions_for(line["triggers"], rules), "margin_status": line["margin_status"],
            "packet_included": "NO" if reasons else "YES", "exclusion_reason": "; ".join(reasons),
            "port_code": line["shipping_bill"]["port_code"], "shipping_bill_no": "PENDING_FILING",
        })
    if any(line["compliance_status"] == "HOLD" for line in costing["lines"]):
        blockers.append("One or more SKUs are on regulatory HOLD (SCOMET / DGFT). They are excluded here and must not ship until cleared.")
    if not included:
        raise ExportError(f"export {eid}: no SKUs are packet-ready (all on HOLD or below the margin floor)")

    inv_lines, total_qty, total_value = [], 0, Decimal(0)
    for n, line in enumerate(included, 1):
        qty = int(line["qty"])
        price = Decimal(str(line["target_price_foreign"]))
        amount = money(qty * price)
        inv_lines.append({"sl_no": n, "sku_code": line["sku_code"], "description": line["product_name"], "hsn_code": line["hsn_code"],
                          "qty": qty, "unit_price_foreign": str(price), "amount_foreign": str(amount)})
        total_qty += qty
        total_value += amount
    declarations = [
        "Goods are of Indian origin.",
        f"Supply is meant for export under Letter of Undertaking (LUT) without payment of integrated tax. LUT ARN: {rules['lut']['lut_arn']}.",
        f"Exporter AD code: {rules['lut']['ad_code']}. IEC and GSTIN to be verified by the CA before filing.",
    ]
    invoice = {
        "document": "COMMERCIAL_INVOICE", "export_id": eid, "status": "PENDING", "approved_by": None, "ca_verified": False,
        "invoice_no": f"INVOICE_NO_TO_CONFIRM ({eid})", "invoice_date": "TO_CONFIRM", "exporter": exporter, "ad_code": rules["lut"]["ad_code"],
        "consignee": {"name": costing["buyer_or_destination_fc"], "country": costing["destination_country"], "address": "[REPLACE_CONSIGNEE_ADDRESS]"},
        "incoterm": costing["incoterm"], "currency": costing["currency"], "country_of_origin": "INDIA",
        "port_code": included[0]["shipping_bill"]["port_code"], "lines": inv_lines,
        "total_qty": total_qty, "total_value_foreign": str(money(total_value)), "declarations": declarations,
        "blockers": blockers, "excluded": excluded, "ready_to_send": not blockers and not excluded,
    }

    packing, pack_warnings = packing_rows(included, packing_cfg)
    files = [out_dir / f"commercial_invoice_{eid}.json", out_dir / f"commercial_invoice_{eid}.md",
             out_dir / f"packing_list_{eid}.csv", out_dir / f"cha_checklist_{eid}.csv"]
    write_json(files[0], invoice)
    out_dir.mkdir(parents=True, exist_ok=True)
    files[1].write_text(render_invoice_md(invoice), encoding="utf-8")
    write_csv(files[2], ["carton_no", "sku_code", "hsn_code", "qty", "net_weight_kg", "gross_weight_kg", "product_cbm_m3"], packing)
    write_csv(files[3], PACKET_CHECKLIST_COLUMNS, checklist)
    return {
        "mode": "cha-packet", "export_id": eid, "status": "PENDING", "dry_run": dry_run,
        "ready_to_send": invoice["ready_to_send"], "blockers": blockers, "excluded": excluded,
        "packing_warnings": pack_warnings, "total_value_foreign": invoice["total_value_foreign"],
        "carton_count": sum(1 for r in packing if r["carton_no"] != "TOTAL"),
        "files": [str(f) for f in files], "out_dir": str(out_dir),
    }


# ---------- Mode B: Shipping bill / e-BRC parser ----------

def ai_gate(today: date, usage_path: Path, config_path: Path, pricing_path: Path) -> tuple[str, dict]:
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key or key.upper().startswith("CHANGE_ME"):
        raise ExportError("ANTHROPIC_API_KEY is blank or a placeholder; live AI fallback refused")
    pricing = json.loads(pricing_path.read_text(encoding="utf-8")) if pricing_path.exists() else {}
    price = pricing.get("models", {}).get(HAIKU, {})
    if pricing.get("usd_inr") in (None, "") or any(price.get(k) in (None, "") for k in ("input_usd_per_mtok", "output_usd_per_mtok")):
        raise ExportError(f"AI pricing for {HAIKU} is incomplete in ai_pricing.json; live AI fallback refused")
    gov = governor_status(today, usage_path, config_path)
    if gov["state"] != "OK":
        raise ExportError(f"AI cost governor state is {gov['state']}; non-critical live parsing halted")
    return key, pricing


def call_haiku_extract(text: str, fields: list[str], api_key: str) -> tuple[dict, int, int]:
    prompt = ("Extract the fields below from the export document. Reply with one JSON object using exactly these keys. "
              "Use null when a value is absent. No commentary.\nFields: " + ", ".join(fields) + "\n\nDocument:\n" + text[:12000])
    body = json.dumps({"model": HAIKU, "max_tokens": 400, "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
    request = urllib.request.Request(API_URL, data=body, method="POST", headers={
        "x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ExportError(f"model call failed: {type(exc).__name__}") from None
    match = re.search(r"\{.*\}", payload["content"][0]["text"], re.DOTALL)
    if not match:
        raise ExportError("model reply contained no JSON object")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        raise ExportError("model reply JSON could not be parsed") from None
    usage = payload.get("usage", {})
    return data, int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))


def haiku_cost_inr(input_tokens: int, output_tokens: int, pricing: dict) -> Decimal:
    price = pricing["models"][HAIKU]
    usd = (Decimal(input_tokens) * Decimal(str(price["input_usd_per_mtok"]))
           + Decimal(output_tokens) * Decimal(str(price["output_usd_per_mtok"]))) / Decimal(1_000_000)
    return (usd * Decimal(str(pricing["usd_inr"]))).quantize(TWO_PLACES)


def erp_update_payload(doc_type: str, fields: dict) -> dict:
    if doc_type == "shipping-bill":
        payload = {"doctype": "Sales Invoice", "match": {"invoice_no": fields.get("invoice_no")},
                   "values": {"custom_shipping_bill_no": fields.get("shipping_bill_no"), "custom_shipping_bill_date": fields.get("shipping_bill_date"),
                              "custom_port_code": fields.get("port_code"), "custom_leo_date": fields.get("leo_date"),
                              "custom_rodtep_amount_inr": fields.get("rodtep_amount_inr"), "custom_dbk_amount_inr": fields.get("dbk_amount_inr")}}
    else:
        payload = {"doctype": "Sales Invoice", "match": {"custom_shipping_bill_no": fields.get("shipping_bill_no")},
                   "values": {"custom_ebrc_no": fields.get("ebrc_no"), "custom_ebrc_date": fields.get("ebrc_date"),
                              "custom_realized_amount_foreign": fields.get("realized_amount_foreign"),
                              "custom_realization_date": fields.get("realization_date"), "custom_bank_name": fields.get("bank_name")}}
    payload.update({"status": "PENDING", "approved_by": None, "field_names_verified": False})
    return payload


def parse_document(path: Path, doc_type: str | None, doc_id: str | None, ai_fallback: bool, dry_run: bool,
                   staging_dir: Path, usage_path: Path, config_path: Path, pricing_path: Path, today: date) -> dict:
    text = read_text(path)
    dtype = doc_type or detect_doc_type(text)
    if dtype not in ("shipping-bill", "ebrc"):
        raise ExportError("doc type must be shipping-bill or ebrc")
    spec = SHIPPING_BILL_FIELDS if dtype == "shipping-bill" else EBRC_FIELDS
    required = SHIPPING_BILL_REQUIRED if dtype == "shipping-bill" else EBRC_REQUIRED
    fields, issues = extract_fields(text, spec)
    sources = {k: "rule" for k, v in fields.items() if v is not None}
    missing = [k for k in required if not fields.get(k)]

    ai_note = None
    if missing and ai_fallback:
        if dry_run:
            ai_note = "AI fallback not run in dry-run; required fields remain NEEDS_REVIEW"
        else:
            key, pricing = ai_gate(today, usage_path, config_path, pricing_path)
            data, in_tok, out_tok = call_haiku_extract(text, missing, key)
            for k in missing:
                kind = spec[k][1]
                value, problem = normalise(kind, None if data.get(k) is None else str(data.get(k)))
                if value is not None:
                    fields[k] = value
                    sources[k] = "ai"
                elif problem:
                    issues.append(f"ai {k}: {problem}")
            record_call(model=HAIKU, input_tokens=in_tok, output_tokens=out_tok,
                        cost_inr=haiku_cost_inr(in_tok, out_tok, pricing), usage_path=usage_path, config_path=config_path)
            ai_note = f"AI fallback used for {len(missing)} field(s) and logged"
            missing = [k for k in required if not fields.get(k)]
    elif missing:
        ai_note = "AI fallback not requested (pass --ai-fallback to use it)"

    doc_id = doc_id or re.sub(r"[^A-Za-z0-9_\-]", "_", path.stem)
    extraction = "OK" if not missing and not issues else "NEEDS_REVIEW"
    out = {
        "status": "PENDING", "approval_status": "PENDING", "approved_by": None, "doc_id": doc_id, "doc_type": dtype,
        "source_file": path.name, "extraction_status": extraction, "fields": fields, "field_sources": sources,
        "missing_required": missing, "issues": issues, "ai_fallback": ai_note, "dry_run": dry_run,
        "erp_update_payload": erp_update_payload(dtype, fields), "generated_at": now_ist().isoformat(),
        "content_hash": payload_hash(fields),
    }
    out_path = staging_dir / f"export_doc_parsed_{doc_id}.json"
    write_json(out_path, out)
    return {"mode": "parse-doc", "doc_id": doc_id, "doc_type": dtype, "status": "PENDING", "extraction_status": extraction,
            "fields": fields, "missing_required": missing, "issues": issues, "ai_fallback": ai_note,
            "written_to": str(out_path)}


# ---------- Mode C: RFD-01 Statement 3 and GSTR-1 Table 6A draft ----------

def load_parsed_index(parsed_dir: Path | None) -> tuple[dict, dict]:
    shipping, ebrc = {}, {}
    if parsed_dir is None or not parsed_dir.is_dir():
        return shipping, ebrc
    for p in sorted(parsed_dir.glob("export_doc_parsed_*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        fields = data.get("fields", {})
        if data.get("doc_type") == "shipping-bill" and fields.get("shipping_bill_no"):
            shipping[fields["shipping_bill_no"]] = fields
        if data.get("doc_type") == "ebrc" and fields.get("ebrc_no"):
            ebrc[fields["ebrc_no"]] = fields
    return shipping, ebrc


def _fill(current: str, parsed, label: str, inv: str, issues: list[str]) -> str:
    if not parsed:
        return current
    if not current:
        return str(parsed)
    if str(parsed) != current:
        issues.append(f"{inv}: {label} differs between ledger ({current}) and parsed document ({parsed})")
    return current


def build_statement(ledger: list[dict], shipping_index: dict, ebrc_index: dict, period: str) -> tuple[list[dict], list[dict], list[str], list[dict]]:
    statement, table6a, issues, excluded = [], [], [], []
    for r in ledger:
        inv = str(r["invoice_no"]).strip()
        inv_date = str(r["invoice_date"]).strip()
        try:
            d = date.fromisoformat(inv_date)
        except ValueError:
            issues.append(f"{inv}: invoice_date must be YYYY-MM-DD")
            continue
        if d.strftime("%Y%m") != period:
            excluded.append({"invoice_no": inv, "reason": f"invoice date {inv_date} is outside period {period}"})
            continue
        gstin = str(r["gstin"]).strip()
        if not GSTIN_RE.match(gstin):
            issues.append(f"{inv}: GSTIN format is invalid")
        mode = str(r["gst_mode"]).strip()
        if mode not in ("LUT_ZERO_RATED", "WITH_IGST"):
            issues.append(f"{inv}: gst_mode must be LUT_ZERO_RATED or WITH_IGST")
            continue
        export_type = "WOPAY" if mode == "LUT_ZERO_RATED" else "WPAY"
        value = money(num(r["invoice_value_inr"], f"{inv} invoice_value_inr", positive=True))
        port = str(r.get("port_code") or "").strip()
        sb_no = str(r.get("shipping_bill_no") or "").strip()
        sb_date = str(r.get("shipping_bill_date") or "").strip()
        egm = str(r.get("egm_ref") or "").strip()
        ebrc_no = str(r.get("ebrc_no") or "").strip()
        ebrc_date = str(r.get("ebrc_date") or "").strip()
        realized = str(r.get("realized_amount_foreign") or "").strip()
        currency = str(r.get("currency") or "").strip()
        if sb_no and sb_no in shipping_index:
            sb = shipping_index[sb_no]
            port = _fill(port, sb.get("port_code"), "port_code", inv, issues)
            sb_date = _fill(sb_date, sb.get("shipping_bill_date"), "shipping_bill_date", inv, issues)
        if ebrc_no and ebrc_no in ebrc_index:
            eb = ebrc_index[ebrc_no]
            ebrc_date = _fill(ebrc_date, eb.get("ebrc_date"), "ebrc_date", inv, issues)
            if realized and eb.get("realized_amount_foreign") and Decimal(realized) != Decimal(eb["realized_amount_foreign"]):
                issues.append(f"{inv}: realized amount differs between ledger ({realized}) and e-BRC ({eb['realized_amount_foreign']})")
        if export_type == "WOPAY" and not sb_no:
            issues.append(f"{inv}: WOPAY row has no shipping_bill_no")
        if export_type == "WOPAY" and not ebrc_no:
            issues.append(f"{inv}: WOPAY row has no e-BRC number")
        itc = "0.00" if export_type == "WPAY" else str(money(num(r.get("eligible_unutilised_itc_inr") or "0", f"{inv} eligible_unutilised_itc_inr")))
        realized_str = f"{currency} {money(realized)}" if realized else ""
        row = {"GSTIN": gstin, "Invoice No": inv, "Invoice Date": inv_date, "Invoice Value INR": str(value),
               "Export Type": export_type, "Port Code": port, "Shipping Bill No": sb_no, "Shipping Bill Date": sb_date,
               "EGM Ref": egm, "e-BRC No": ebrc_no, "e-BRC Date": ebrc_date, "Realized Foreign Currency": realized_str,
               "Eligible Unutilized ITC INR": itc}
        statement.append(row)
        table6a.append({"Export Type": export_type, "Invoice Number": inv, "Invoice Date": inv_date, "Invoice Value": str(value),
                        "Port Code": port, "Shipping Bill Number": sb_no, "Shipping Bill Date": sb_date, "Rate": "0",
                        "Taxable Value": str(value), "Integrated Tax": "0.00" if export_type == "WOPAY" else "TO_CONFIRM", "Cess": "0.00"})
    return statement, table6a, issues, excluded


def build_rfd01(ledger_path: Path, parsed_dir: Path | None, period: str, staging_dir: Path, dry_run: bool) -> dict:
    if not re.fullmatch(r"\d{4}(0[1-9]|1[0-2])", period):
        raise ExportError("--period must be YYYYMM with a month from 01 to 12")
    ledger = read_rows(ledger_path, ["invoice_no", "invoice_date", "gstin", "invoice_value_inr", "gst_mode"])
    shipping_index, ebrc_index = load_parsed_index(parsed_dir)
    statement, table6a, issues, excluded = build_statement(ledger, shipping_index, ebrc_index, period)
    s_path = staging_dir / f"rfd01_statement3_{period}.csv"
    t_path = staging_dir / f"gstr1_table6a_{period}.csv"
    m_path = staging_dir / f"rfd01_statement3_{period}.meta.json"
    write_csv(s_path, RFD_COLUMNS, statement)
    write_csv(t_path, TABLE6A_COLUMNS, table6a)
    total_value = sum((Decimal(r["Invoice Value INR"]) for r in statement), Decimal(0))
    total_itc = sum((Decimal(r["Eligible Unutilized ITC INR"]) for r in statement if r["Export Type"] == "WOPAY"), Decimal(0))
    meta = {
        "status": "PENDING", "approved_by": None, "ca_verified": False, "banner": GST_PORTAL_BANNER, "period": period,
        "row_count": len(statement), "total_invoice_value_inr": str(money(total_value)),
        "total_eligible_itc_inr": str(money(total_itc)), "issues": issues, "excluded": excluded,
        "parsed_documents_used": {"shipping_bills": len(shipping_index), "ebrcs": len(ebrc_index)},
        "dry_run": dry_run, "generated_at": now_ist().isoformat(), "content_hash": payload_hash(statement),
    }
    write_json(m_path, meta)
    return {"mode": "rfd01-draft", "period": period, "status": "PENDING", "ca_verified": False, "banner": GST_PORTAL_BANNER,
            "row_count": len(statement), "issues": issues, "excluded": excluded,
            "files": [str(s_path), str(t_path), str(m_path)]}


# ---------- CLI ----------

def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Export paperwork automation: CHA packet, shipping bill / e-BRC parser, RFD-01 draft (PENDING outputs).")
    parser.add_argument("--mode", choices=("cha-packet", "parse-doc", "rfd01-draft"), required=True)
    parser.add_argument("--input", type=Path, help="cha-packet: manifest CSV or costing JSON. rfd01-draft: ledger CSV (dry-run default: committed fixture).")
    parser.add_argument("--export-id", help="cha-packet: export to build when the input holds several.")
    parser.add_argument("--fx-haircut", type=float, default=None, help="cha-packet manifest input: FX haircut percent (0-5).")
    parser.add_argument("--file", type=Path, help="parse-doc: shipping bill or e-BRC as .txt or .pdf.")
    parser.add_argument("--doc-type", choices=("shipping-bill", "ebrc"), help="parse-doc: skip auto-detection.")
    parser.add_argument("--doc-id", help="parse-doc: output id. Default: file stem.")
    parser.add_argument("--ai-fallback", action="store_true", help="parse-doc: allow the Haiku fallback for missing required fields (live only).")
    parser.add_argument("--parsed-dir", type=Path, help="rfd01-draft: folder of export_doc_parsed_*.json to join. Default: staging folder.")
    parser.add_argument("--period", help="rfd01-draft: statement month YYYYMM. Default: current month (IST).")
    parser.add_argument("--dry-run", action="store_true", help="Local-only outputs; the AI fallback is skipped in dry-run.")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--rules", type=Path, default=RULES_PATH)
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        rules, warnings = load_rules(args.rules)
        if args.mode == "cha-packet":
            if args.input is None:
                raise ExportError("cha-packet needs --input (manifest CSV or costing JSON)")
            haircut = Decimal(str(args.fx_haircut)) if args.fx_haircut is not None else Decimal(str(rules["default_fx_haircut_pct"]))
            if not 0 <= haircut <= 5:
                raise ExportError("--fx-haircut must be between 0 and 5 percent")
            costing = load_costing(args.input, args.export_id, rules, haircut)
            out_dir = args.staging_dir / f"cha_packet_{costing['export_id']}"
            result = build_cha_packet(costing, rules, out_dir, args.dry_run)
        elif args.mode == "parse-doc":
            if args.file is None:
                raise ExportError("parse-doc needs --file <shipping bill or e-BRC .txt / .pdf>")
            result = parse_document(args.file, args.doc_type, args.doc_id, args.ai_fallback, args.dry_run,
                                    args.staging_dir, DEFAULT_USAGE_LOG, GOV_CONFIG, PRICING_PATH, now_ist().date())
        else:
            ledger = args.input or (RFD_FIXTURE if args.dry_run else None)
            if ledger is None:
                raise ExportError("rfd01-draft needs --input <ledger CSV> outside dry-run")
            period = args.period or now_ist().strftime("%Y%m")
            parsed_dir = args.parsed_dir or args.staging_dir
            result = build_rfd01(ledger, parsed_dir, period, args.staging_dir, args.dry_run)
        result["dry_run"] = args.dry_run
        result["rules_warnings"] = warnings
    except (ExportError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    if warnings:
        print("WARNING: " + "; ".join(warnings), file=sys.stderr)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
