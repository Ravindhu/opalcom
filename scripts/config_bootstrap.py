#!/usr/bin/env python3
"""Master onboarding CSVs -> packaging BOM and company legal config (CLAUDE.md §2A, D9). Dry-run unless --apply.

Input folder (default data/imports/onboarding/, git-ignored):
  master_sku_bom.csv   sku_code,box_item,box_qty,bubble_item,bubble_qty,label_item,label_qty,packed_weight_g
  packaging_stock.csv  item,on_hand_qty
  company_profile.csv  field,value   (importer_name, address, customer_care, gstin, iec, lut_arn, ad_code)

With --apply, each section is written only if it validates with zero errors:
  data/packaging_bom.json                 bom, stock, packed_weight_g and verified: true
  scripts/config/import_customs_rules.json importer.name, address, customer_care, gstin
  scripts/config/export_rules.json         exporter.legal_name, address, gstin, iec and lut.lut_arn, lut.ad_code

The input folder must not be the committed fixture folder: fixture values are fake and must never reach live config.
A verified BOM or filled profile does not mean CA sign-off. The scorecard keeps D9 items as AWAITING_CA_SIGNOFF.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from approval_store import atomic_write_json
from common import REPO_ROOT

FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "onboarding"
DEFAULT_INPUT = REPO_ROOT / "data" / "imports" / "onboarding"
PROFILE_FIELDS = ("importer_name", "address", "customer_care", "gstin", "iec", "lut_arn", "ad_code")
PATTERNS = {
    "gstin": re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"),
    "iec": re.compile(r"^[A-Z0-9]{10}$"),
    "lut_arn": re.compile(r"^AD[0-9A-Z]{13}$"),
    "ad_code": re.compile(r"^\d{7}$"),
}
PLACEHOLDER_PREFIXES = ("[REPLACE", "TODO", "CHANGE_ME")
ROLES = ("box", "bubble", "label")
EXIT_REFUSED = 3


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Paths:
    bom: Path = REPO_ROOT / "data" / "packaging_bom.json"
    import_rules: Path = REPO_ROOT / "scripts" / "config" / "import_customs_rules.json"
    export_rules: Path = REPO_ROOT / "scripts" / "config" / "export_rules.json"
    rate_cards: Path = REPO_ROOT / "data" / "rate_cards"
    automation_rules: Path = REPO_ROOT / "scripts" / "config" / "automation_rules.json"


RATE_CARD_FILES = ("amazon_fees.json", "flipkart_fees.json", "meesho_fees.json", "courier_rates.json")


def read_rows(path: Path, required: tuple[str, ...]) -> list[dict]:
    if not path.exists():
        raise ConfigError(f"missing input file {path.name}")
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in required if c not in (reader.fieldnames or [])]
        if missing:
            raise ConfigError(f"{path.name} is missing columns: {missing}")
        return [{k: (v or "").strip() for k, v in r.items() if k} for r in reader]


def _positive(raw: str, label: str, errors: list[str]) -> Decimal | None:
    try:
        value = Decimal(str(raw).strip())
    except InvalidOperation:
        errors.append(f"{label}: not a number ({raw!r})")
        return None
    if value <= 0:
        errors.append(f"{label}: must be above zero")
        return None
    return value


def build_bom(sku_rows: list[dict], stock_rows: list[dict]) -> tuple[dict, list[str]]:
    errors: list[str] = []
    stock: dict[str, str] = {}
    for r in stock_rows:
        item = r.get("item", "")
        if not item:
            errors.append("packaging_stock.csv has a row with a blank item")
            continue
        try:
            qty = Decimal(r.get("on_hand_qty", ""))
        except InvalidOperation:
            errors.append(f"stock {item}: on_hand_qty is not a number")
            continue
        if qty < 0:
            errors.append(f"stock {item}: on_hand_qty cannot be negative")
            continue
        stock[item] = str(qty)
    bom: dict[str, list[dict]] = {}
    weights: dict[str, str] = {}
    for r in sku_rows:
        sku = r.get("sku_code", "")
        if not sku:
            errors.append("master_sku_bom.csv has a row with a blank sku_code")
            continue
        if sku in bom:
            errors.append(f"{sku}: duplicate row")
            continue
        lines = []
        for role in ROLES:
            item = r.get(f"{role}_item", "")
            if not item:
                errors.append(f"{sku}: {role}_item is blank")
                continue
            qty = _positive(r.get(f"{role}_qty", ""), f"{sku} {role}_qty", errors)
            if item not in stock:
                errors.append(f"{sku}: {role} item {item!r} has no row in packaging_stock.csv")
            if qty is not None:
                lines.append({"item": item, "qty_per_unit": str(qty)})
        weight = _positive(r.get("packed_weight_g", ""), f"{sku} packed_weight_g", errors)
        if weight is not None:
            weights[sku] = str(weight)
        bom[sku] = lines
    if not bom:
        errors.append("master_sku_bom.csv has no SKU rows")
    return {"bom": bom, "stock": stock, "packed_weight_g": weights}, errors


def _is_blank_or_placeholder(value: str) -> bool:
    return not value or value.upper().startswith(PLACEHOLDER_PREFIXES)


def build_profile(rows: list[dict]) -> tuple[dict, list[str]]:
    errors: list[str] = []
    values: dict[str, str] = {}
    for r in rows:
        field, value = r.get("field", ""), r.get("value", "")
        if not field:
            continue
        if field not in PROFILE_FIELDS:
            errors.append(f"unknown field {field!r} in company_profile.csv")
            continue
        values[field] = value
    for field in PROFILE_FIELDS:
        value = values.get(field, "")
        if _is_blank_or_placeholder(value):
            errors.append(f"{field} is blank or a placeholder")
        elif field in PATTERNS and not PATTERNS[field].match(value):
            errors.append(f"{field} has an invalid format")
    return values, errors


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_config(path: Path, mutate) -> None:
    data = _load_json(path)
    mutate(data)
    atomic_write_json(path, data)


def scorecard(paths: Paths, bom_ok: bool, profile_ok: bool, input_present: bool, applied: bool) -> list[dict]:
    rows = []
    if not bom_ok:
        bom_row = ("AWAITING_INPUT", "run with complete onboarding CSVs")
    elif applied:
        bom_row = ("VERIFIED", "written to data/packaging_bom.json")
    else:
        bom_row = ("READY_TO_APPLY", "complete; run with --apply to write it")
    rows.append({"item": "packaging BOM (data/packaging_bom.json)", "status": bom_row[0], "detail": bom_row[1]})
    import_ca = bool(_load_json(paths.import_rules).get("ca_verified"))
    export_ca = bool(_load_json(paths.export_rules).get("ca_verified"))
    for label, ok, ca in (("import profile (import_customs_rules.json)", profile_ok, import_ca),
                          ("export profile (export_rules.json)", profile_ok, export_ca)):
        if not ok:
            status, detail = "AWAITING_INPUT", "company_profile.csv is incomplete or invalid"
        elif not ca and not applied:
            status, detail = "READY_TO_APPLY", "valid; run with --apply to write it, then CA must sign off (D9)"
        elif not ca:
            status, detail = "AWAITING_CA_SIGNOFF", "data filled; CA must sign off (D9)"
        else:
            status, detail = "VERIFIED", "data filled and CA signed off"
        rows.append({"item": label, "status": status, "detail": detail})
    for name in RATE_CARD_FILES:
        data = _load_json(paths.rate_cards / name)
        verified = bool(data.get("verified"))
        rows.append({"item": f"rate card ({name})",
                     "status": "VERIFIED" if verified else "AWAITING_RATE_SLABS",
                     "detail": "owner-reviewed rates" if verified else "placeholder rates; replace from the marketplace or carrier sheet"})
    auto_ca = bool(_load_json(paths.automation_rules).get("ca_verified"))
    rows.append({"item": "automation thresholds (automation_rules.json)",
                 "status": "VERIFIED" if auto_ca else "AWAITING_CA_SIGNOFF",
                 "detail": "CA signed off" if auto_ca else "thresholds await owner and CA review (D9)"})
    if not input_present:
        rows.insert(0, {"item": "onboarding CSVs", "status": "AWAITING_INPUT",
                        "detail": "no onboarding folder found; nothing was read"})
    return rows


def bootstrap(input_dir: Path, *, apply: bool, paths: Paths = Paths()) -> dict:
    if apply and input_dir.resolve() == FIXTURE_DIR.resolve():
        raise ConfigError("refusing --apply on the fixture folder: fixture values are fake and must not reach live config")
    present = input_dir.exists()
    bom_ok = profile_ok = False
    errors = {"bom": [], "profile": []}
    written: list[str] = []
    if present:
        sku_rows = read_rows(input_dir / "master_sku_bom.csv", ("sku_code", "box_item", "box_qty", "bubble_item",
                                                             "bubble_qty", "label_item", "label_qty", "packed_weight_g"))
        stock_rows = read_rows(input_dir / "packaging_stock.csv", ("item", "on_hand_qty"))
        bom_doc, bom_errors = build_bom(sku_rows, stock_rows)
        errors["bom"] = bom_errors
        bom_ok = not bom_errors
        profile_rows = read_rows(input_dir / "company_profile.csv", ("field", "value"))
        profile, profile_errors = build_profile(profile_rows)
        errors["profile"] = profile_errors
        profile_ok = not profile_errors
        if apply:
            if bom_ok:
                atomic_write_json(paths.bom, {"_note": "Written by config_bootstrap from the onboarding CSVs.",
                                              "verified": True, **bom_doc})
                written.append(str(paths.bom))
            if profile_ok:
                _write_config(paths.import_rules, lambda d: d["importer"].update(
                    {"name": profile["importer_name"], "address": profile["address"],
                     "customer_care": profile["customer_care"], "gstin": profile["gstin"]}))
                written.append(str(paths.import_rules))

                def _export(d: dict) -> None:
                    d["exporter"].update({"legal_name": profile["importer_name"], "address": profile["address"],
                                          "gstin": profile["gstin"], "iec": profile["iec"]})
                    d["lut"].update({"lut_arn": profile["lut_arn"], "ad_code": profile["ad_code"]})
                _write_config(paths.export_rules, _export)
                written.append(str(paths.export_rules))
    return {"input_dir": str(input_dir), "input_present": present, "apply": apply, "bom_verified": bom_ok,
            "profile_complete": profile_ok, "errors": errors, "written": written,
            "scorecard": scorecard(paths, bom_ok, profile_ok, present, applied=apply)}


def print_scorecard(result: dict) -> None:
    mode = "APPLIED" if result["apply"] else "DRY-RUN (nothing written)"
    print(f"Config bootstrap: {mode}")
    for row in result["scorecard"]:
        print(f"  {row['status']:<20} {row['item']:<44} {row['detail']}")
    for section, items in result["errors"].items():
        for err in items:
            print(f"  ERROR [{section}] {err}")
    if result["written"]:
        print("Written: " + ", ".join(result["written"]))
    print("Do not commit real company values. Commit code and fixtures only.")


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Onboarding CSVs to packaging BOM and company config. Dry-run unless --apply.")
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--apply", action="store_true", help="Write validated sections to the live config files.")
    args = parser.parse_args(argv)
    try:
        result = bootstrap(args.input_dir, apply=args.apply)
    except (ConfigError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    print_scorecard(result)
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
