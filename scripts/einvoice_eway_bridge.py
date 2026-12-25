"""E-Invoice (IRN) and E-Way Bill validation bridge, plus a GSTR-2B normalizer hook (dry-run).

STRUCTURAL TEMPLATE. The payload key names follow the published IRP and E-Way Bill schema shape. They are NOT checked
against a live GSP sandbox or the ERPNext India Compliance doctypes. SCHEMA_VERIFIED is False. Every output is
ca_verified false (D9). The CA confirms the applicability threshold, the E-Way Bill rules and the GSTR-2B layout.

Dry-run only. Nothing is submitted to the IRP, the E-Way Bill portal or GSTN, and nothing is written to ERPNext.
--live exits 3 (CLAUDE.md §2A, D8, D9).

Checks:
  IRN (B2B and export supply types from config): invoice number, date, seller GSTIN, buyer GSTIN for B2B, HSN (4, 6 or 8
    digits), taxable value above zero, total at least taxable value.
  E-Way Bill: consignment value strictly above the configured threshold (INR 50,000) needs Part-A (distance, transporter ID
    or vehicle number). A value of exactly INR 50,000 does not trigger it.
  GSTR-2B normalizer: parses the GSTN offline JSON (parse_gstr2b.parse_official) or accepts an already-normalised
    document. Rows with a malformed supplier GSTIN are dropped from b2b and listed under invalid_rows. The output has no
    "data" key, so gst_filing_prep.py uses it as is.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402
from parse_gstr2b import parse_official  # noqa: E402

SCHEMA_VERIFIED = False
EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live submission is not built: nothing is sent to the IRP, the E-Way Bill portal, GSTN or ERPNext (CLAUDE.md §2A, D8, D9)."
RULES_PATH = REPO_ROOT / "scripts" / "config" / "advanced_scaling_rules.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "advanced" / "einvoice"
GSTR2B_FIXTURE = REPO_ROOT / "scripts" / "tests" / "fixtures" / "gst" / "gstr2b_official_2026-12.json"
STAGING_ROOT = DEFAULT_STAGING_DIR
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]$")
HSN_RE = re.compile(r"^\d{4}(\d{2}|\d{4})?$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class BridgeError(RuntimeError):
    pass


def load_rules(path: Path = RULES_PATH) -> dict:
    d = json.loads(path.read_text(encoding="utf-8"))
    if d.get("ca_verified") is not False:
        raise BridgeError("advanced_scaling_rules.json must keep ca_verified false (D9)")
    return {"ewb_threshold": Decimal(d["einvoice"]["ewb_threshold_inr"]),
            "irn_types": set(d["einvoice"]["supply_types"]),
            "unverified": d["einvoice"]["unverified_items"]}


def dmy(iso: str) -> str:
    y, m, dd = iso.split("-")
    return f"{dd}/{m}/{y}"


def validate_invoice(r: dict, rules: dict) -> dict:
    supply = r["supply_type"].strip()
    out = {"invoice_no": r["invoice_no"].strip(), "supply_type": supply, "irn": {}, "ewb": {}}
    if supply not in rules["irn_types"]:
        out["irn"] = {"status": "IRN_NOT_REQUIRED", "missing": [], "note": "supply type outside the IRN list in config"}
    else:
        missing = []
        if not out["invoice_no"] or len(out["invoice_no"]) > 16:
            missing.append("invoice_no")
        if not DATE_RE.match(r["invoice_date"]):
            missing.append("invoice_date")
        if not GSTIN_RE.fullmatch(r["seller_gstin"].strip()):
            missing.append("seller_gstin")
        buyer = r.get("buyer_gstin", "").strip()
        if supply == "B2B" and not GSTIN_RE.fullmatch(buyer):
            missing.append("buyer_gstin")
        if not HSN_RE.fullmatch(r["hsn"].strip()):
            missing.append("hsn")
        taxable, total = Decimal(r["taxable_value"]), Decimal(r["total_value"])
        if taxable <= 0:
            missing.append("taxable_value")
        if total < taxable:
            missing.append("total_value")
        out["irn"] = {"status": "IRN_FIELDS_MISSING" if missing else "IRN_VALID_NOT_SUBMITTED", "missing": missing}
        if not missing:
            out["irn"]["payload"] = {
                "_schema": "UNVERIFIED subset of the IRP request shape; not checked against a GSP sandbox",
                "_submit": "NOT_SUBMITTED", "Version": "1.1",
                "TranDtls": {"TaxSch": "GST", "SupTyp": supply, "RegRev": "N"},
                "DocDtls": {"Typ": "INV", "No": out["invoice_no"], "Dt": dmy(r["invoice_date"])},
                "SellerDtls": {"Gstin": r["seller_gstin"].strip()},
                "BuyerDtls": {"Gstin": buyer or "URP", "Pos": r["place_of_supply"].strip()},
                "ValDtls": {"AssVal": str(taxable), "TotInvVal": str(total)},
                "ItemList": [{"HsnCd": r["hsn"].strip(), "AssAmt": str(taxable)}],
            }
    consignment = Decimal(r["consignment_value_inr"])
    if consignment <= rules["ewb_threshold"]:
        out["ewb"] = {"status": "EWB_NOT_REQUIRED", "missing": [],
                      "note": f"consignment value not above INR {rules['ewb_threshold']}"}
    else:
        missing = []
        distance = r.get("distance_km", "").strip()
        if not distance or int(distance) <= 0:
            missing.append("distance_km")
        if not r.get("transporter_id", "").strip() and not r.get("vehicle_no", "").strip():
            missing.append("transporter_id_or_vehicle_no")
        out["ewb"] = {"status": "EWB_FIELDS_MISSING" if missing else "EWB_VALID_NOT_SUBMITTED", "missing": missing}
        if not missing:
            out["ewb"]["payload"] = {
                "_schema": "UNVERIFIED Part-A shape; Part-B vehicle fields per CA", "_submit": "NOT_SUBMITTED",
                "supplyType": "O", "docType": "INV", "docNo": out["invoice_no"], "docDate": dmy(r["invoice_date"]),
                "fromGstin": r["seller_gstin"].strip(), "toGstin": buyer or "URP",
                "totInvValue": str(total), "transDistance": distance,
                "transporterId": r.get("transporter_id", "").strip(), "vehicleNo": r.get("vehicle_no", "").strip(),
            }
    return out


def normalise_gstr2b(doc: dict) -> dict:
    parsed = parse_official(doc) if "data" in doc else doc
    valid, invalid = [], []
    for row in parsed.get("b2b", []):
        if GSTIN_RE.fullmatch(str(row.get("ctin", "")).strip()):
            valid.append(row)
        else:
            invalid.append({"ctin": row.get("ctin", ""), "inum": row.get("inum", ""), "reason": "CTIN_FORMAT"})
    return {**parsed, "b2b": valid, "invalid_rows": invalid, "ca_verified": False, "schema_verified": SCHEMA_VERIFIED,
            "normalised_by": "einvoice_eway_bridge.normalise_gstr2b"}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E-Invoice and E-Way Bill validation bridge (dry-run; D8, D9).")
    parser.add_argument("--dry-run", action="store_true", help="Validate and stage PENDING output (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: no IRP, E-Way Bill or GSTN submission.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--gstr2b", type=Path, default=None, help="Optional GSTR-2B JSON to normalise for gst_filing_prep.")
    parser.add_argument("--period", default=None, help="YYYY-MM, used in the normalised file name.")
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    rules = load_rules()
    args.out_root.mkdir(parents=True, exist_ok=True)
    result = {"status": STATUS}
    if args.gstr2b:
        if not args.period or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", args.period):
            raise BridgeError("--gstr2b needs --period YYYY-MM")
        normalised = normalise_gstr2b(json.loads(args.gstr2b.read_text(encoding="utf-8")))
        path = args.out_root / f"gstr2b_{args.period}.json"  # same name gst_filing_prep reads: gstr2b_<period>.json
        write_json(path, normalised)
        result |= {"gstr2b_normalised": str(path), "b2b_rows": len(normalised["b2b"]),
                   "invalid_rows": len(normalised["invalid_rows"])}
    invoices = [validate_invoice(r, rules) for r in read_csv(args.input_dir / "invoices.csv")]
    packet = {"packet": "einvoice_ewb", "as_of": as_of.isoformat(), "status": STATUS, "ca_verified": False,
              "schema_verified": SCHEMA_VERIFIED, "mode": "dry-run", "live_effect": "none",
              "warnings": ["D9: applicability thresholds, E-Way Bill rules and schema are CA items.",
                           "Nothing is submitted. Each IRN or E-Way Bill needs promoter approval (D8).",
                           *rules["unverified"]],
              "invoices": invoices}
    path = args.out_root / f"einvoice_ewb_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    result |= {"packet": str(path), "invoices": len(invoices), "ca_verified": False, "schema_verified": SCHEMA_VERIFIED}
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
