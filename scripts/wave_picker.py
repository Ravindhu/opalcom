"""Warehouse wave-picker and Packaging BOM deductor (build spec §3).

Groups open ERPNext Sales Orders by courier cutoff slot, writes one picklist per slot, and stages a
Material Issue for the packaging each order consumes. It never posts a stock movement. Every Material Issue
is a PENDING proposal, which waits for explicit approval (D8).

Slots: AMAZON_EASYSHIP, FLIPKART_EKART, MEESHO_PICKUP, WEBSHOP_SHIPROCKET.

Sources
- --input CSV (default in dry-run: scripts/tests/fixtures/open_sales_orders_sample.csv). Columns in SOURCE_COLUMNS.
- --source erp reads Sales Orders from ERPNext (read-only). The custom slot field name is UNVERIFIED against the
  live ERP (custom_courier_slot). Packaging stock comes from --bom (the ERP Bin read is not built yet).

Edge cases handled
- partial quantities: open qty = qty - delivered_qty; fully delivered lines are skipped
- cancelled, closed or draft orders (docstatus != 1 or status Cancelled/Closed) are skipped and reported
- a SKU with no BOM mapping blocks its order (BLOCKED_MISSING_BOM), and nothing is issued for it
- insufficient packaging stock blocks the order (BLOCKED_INSUFFICIENT_PACKAGING); stock is allocated in
  deterministic order, so the outcome is repeatable
- an unknown slot is reported and never picked
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

from approval_store import safe_name, stage_pending
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from erpnext_client import ErpClient, ErpError

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "tests" / "fixtures"
DEFAULT_INPUT = FIXTURES / "open_sales_orders_sample.csv"
DEFAULT_BOM = FIXTURES / "packaging_bom_sample.json"
SLOTS = ("AMAZON_EASYSHIP", "FLIPKART_EKART", "MEESHO_PICKUP", "WEBSHOP_SHIPROCKET")
SOURCE_COLUMNS = ["so_no", "channel", "courier_slot", "sku_code", "qty", "delivered_qty", "status", "docstatus"]
PICKLIST_COLUMNS = ["slot", "so_no", "channel", "sku_code", "open_qty", "decision", "reason"]
EXIT_REFUSED = 3
CLOSED_STATUSES = {"cancelled", "closed"}


class WaveError(RuntimeError):
    pass


def to_dec(value: object, field: str) -> Decimal:
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise WaveError(f"{field} is not a number: {value!r}") from None


def load_bom(path: Path) -> tuple[dict, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    bom = {sku: [(line["item"], to_dec(line["qty_per_unit"], f"{sku} qty_per_unit")) for line in lines]
           for sku, lines in data.get("bom", {}).items()}
    stock = {item: to_dec(qty, f"stock {item}") for item, qty in data.get("stock", {}).items()}
    return bom, stock


def read_orders_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in SOURCE_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise WaveError(f"{path.name} is missing columns: {missing}")
        return [dict(r) for r in reader if (r.get("so_no") or "").strip()]


def fetch_erp_orders(client: ErpClient) -> list[dict]:
    """Read open Sales Orders and their items (read-only). Field names are unverified against the live ERP."""
    headers = client.get_list("Sales Order", filters=[["docstatus", "=", 1], ["status", "not in", ["Closed", "Cancelled"]]],
                              fields=["name", "status", "docstatus", "custom_courier_slot", "custom_channel"], limit=200)
    rows = []
    for head in headers:
        doc = client.get_doc("Sales Order", head["name"])
        if doc is None:
            continue
        for item in doc.get("items", []):
            rows.append({"so_no": doc["name"], "channel": doc.get("custom_channel", ""),
                         "courier_slot": doc.get("custom_courier_slot", ""), "sku_code": item.get("item_code", ""),
                         "qty": item.get("qty", 0), "delivered_qty": item.get("delivered_qty", 0),
                         "status": doc.get("status", ""), "docstatus": doc.get("docstatus", 1)})
    return rows


def plan_wave(orders: list[dict], bom: dict, stock: dict) -> dict:
    """Pure planning step: no I/O. Returns picklist rows, packaging issues and blocked orders."""
    orders_by_so: dict[str, list[dict]] = defaultdict(list)
    for row in orders:
        orders_by_so[(row["courier_slot"].strip(), row["so_no"].strip())].append(row)

    picklist, issues_by_slot = [], defaultdict(list)
    remaining = dict(stock)
    blocked, skipped = [], []
    for (slot, so_no) in sorted(orders_by_so):
        lines = orders_by_so[(slot, so_no)]
        if slot not in SLOTS:
            blocked.append({"so_no": so_no, "slot": slot, "reason": "UNKNOWN_SLOT"})
            for ln in lines:
                picklist.append(_row(slot, so_no, ln, 0, "BLOCKED", "UNKNOWN_SLOT"))
            continue
        open_lines, reasons = [], []
        for ln in lines:
            status = (ln.get("status") or "").strip().lower()
            if str(ln.get("docstatus", "")).strip() != "1" or status in CLOSED_STATUSES:
                skipped.append({"so_no": so_no, "sku_code": ln["sku_code"], "reason": "CANCELLED_OR_CLOSED"})
                picklist.append(_row(slot, so_no, ln, 0, "SKIPPED", "CANCELLED_OR_CLOSED"))
                continue
            open_qty = to_dec(ln["qty"], f"{so_no} qty") - to_dec(ln.get("delivered_qty") or 0, f"{so_no} delivered_qty")
            if open_qty <= 0:
                skipped.append({"so_no": so_no, "sku_code": ln["sku_code"], "reason": "FULLY_DELIVERED"})
                picklist.append(_row(slot, so_no, ln, 0, "SKIPPED", "FULLY_DELIVERED"))
                continue
            if ln["sku_code"] not in bom:
                reasons.append(("BLOCKED_MISSING_BOM", ln["sku_code"]))
            open_lines.append((ln, open_qty))
        if reasons:
            blocked.append({"so_no": so_no, "slot": slot, "reason": "BLOCKED_MISSING_BOM", "sku_code": reasons[0][1]})
            for ln, qty in open_lines:
                picklist.append(_row(slot, so_no, ln, qty, "BLOCKED", "BLOCKED_MISSING_BOM"))
            continue
        need: dict[str, Decimal] = defaultdict(Decimal)
        for ln, qty in open_lines:
            for item, per_unit in bom[ln["sku_code"]]:
                need[item] += per_unit * qty
        short = [item for item, qty in need.items() if remaining.get(item, Decimal(0)) < qty]
        if short:
            blocked.append({"so_no": so_no, "slot": slot, "reason": "BLOCKED_INSUFFICIENT_PACKAGING", "items": sorted(short)})
            for ln, qty in open_lines:
                picklist.append(_row(slot, so_no, ln, qty, "BLOCKED", "BLOCKED_INSUFFICIENT_PACKAGING"))
            continue
        for item, qty in need.items():
            remaining[item] = remaining[item] - qty
            issues_by_slot[slot].append({"item": item, "qty": str(qty), "so_no": so_no})
        for ln, qty in open_lines:
            picklist.append(_row(slot, so_no, ln, qty, "PICK", ""))
    return {"picklist": picklist, "issues_by_slot": dict(issues_by_slot), "blocked": blocked,
            "skipped": skipped, "stock_after": {k: str(v) for k, v in sorted(remaining.items())}}


def _row(slot: str, so_no: str, ln: dict, qty: Decimal | int, decision: str, reason: str) -> dict:
    return {"slot": slot, "so_no": so_no, "channel": ln.get("channel", ""), "sku_code": ln["sku_code"],
            "open_qty": str(qty), "decision": decision, "reason": reason}


def write_outputs(plan: dict, staging_dir: Path, stamp: str, dry_run: bool) -> dict:
    staging_dir.mkdir(parents=True, exist_ok=True)
    written = []
    by_slot = defaultdict(list)
    for row in plan["picklist"]:
        by_slot[row["slot"]].append(row)
    for slot, rows in sorted(by_slot.items()):
        if slot not in SLOTS:
            continue
        path = staging_dir / safe_name(f"wave_picklist_{stamp}_{slot}.csv", "picklist")
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=PICKLIST_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        written.append(str(path))
    issue_files = []
    for slot, items in sorted(plan["issues_by_slot"].items()):
        payload = {
            "doctype": "Stock Entry", "stock_entry_type": "Material Issue", "slot": slot, "posting_date": stamp,
            "items": [{"item_code": i["item"], "qty": i["qty"], "source_order": i["so_no"]} for i in items],
            "field_names_verified": False, "dry_run": dry_run,
        }
        path = stage_pending(staging_dir, f"stock_entry_material_issue_{stamp}_{slot}.json", "packaging_material_issue", payload)
        issue_files.append(str(path))
    return {"picklist_files": written, "material_issue_files": issue_files}


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Wave-picker: slot picklists and Packaging BOM material issues (PENDING, never posted).")
    parser.add_argument("--input", type=Path, help="Open Sales Orders CSV. Default in dry-run: committed fixture.")
    parser.add_argument("--source", choices=("csv", "erp"), default="csv", help="erp reads open Sales Orders from ERPNext (read-only).")
    parser.add_argument("--bom", type=Path, default=DEFAULT_BOM, help="Packaging BOM and stock JSON.")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--stamp", help="YYYYMMDD used in file names. Default: today (IST).")
    parser.add_argument("--dry-run", action="store_true", help="Dry run. Outputs stay PENDING either way.")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        bom, stock = load_bom(args.bom)
        if args.source == "erp":
            orders = fetch_erp_orders(ErpClient.from_env())
        else:
            orders = read_orders_csv(args.input or DEFAULT_INPUT)
        stamp = args.stamp or now_ist().strftime("%Y%m%d")
        if not stamp.isdigit() or len(stamp) != 8:
            raise WaveError("--stamp must be YYYYMMDD")
        plan = plan_wave(orders, bom, stock)
        files = write_outputs(plan, args.staging_dir, stamp, args.dry_run)
    except (WaveError, ErpError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    report = {
        "status": "PENDING", "dry_run": args.dry_run, "orders_read": len(orders), "stamp": stamp,
        "picks": sum(1 for r in plan["picklist"] if r["decision"] == "PICK"),
        "blocked": plan["blocked"], "skipped": plan["skipped"], "stock_after_staging": plan["stock_after"],
        **files,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
