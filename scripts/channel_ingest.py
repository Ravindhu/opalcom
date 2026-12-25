"""Normalise marketplace order exports (CSV or XLSX) into a PENDING ORDER_IMPORT proposal.

Shared by sync_meesho_csv.py and sync_flipkart_csv.py. Column names come from
scripts/config/channel_mappings.json. Mappings marked "verified": false are
provisional and must be checked against a real export before live use
(doc/agent/API.md §4.2–4.3).
"""
from __future__ import annotations

import argparse
import csv
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from common import DEFAULT_STAGING_DIR, new_run_id, parse_money, write_pending_proposal

HERE = Path(__file__).resolve().parent
DEFAULT_MAPPINGS = HERE / "config" / "channel_mappings.json"
DATE_FORMATS = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%Y-%m-%d %H:%M:%S",
    "%d/%m/%Y %H:%M",
)


@dataclass
class IngestResult:
    orders: list[dict] = field(default_factory=list)
    exceptions: list[dict] = field(default_factory=list)
    duplicates_skipped: int = 0


def load_table(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Return (header, rows) for a CSV or XLSX file. Header and values are stripped."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            header = [h.strip() for h in (reader.fieldnames or [])]
            rows = [
                {k.strip(): (v or "").strip() for k, v in row.items() if k}
                for row in reader
            ]
        return header, rows
    if suffix in {".xlsx", ".xlsm"}:
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise RuntimeError("XLSX input needs openpyxl: pip install openpyxl") from exc
        sheet = load_workbook(path, read_only=True, data_only=True).worksheets[0]
        values = sheet.iter_rows(values_only=True)
        header = [str(h).strip() if h is not None else "" for h in next(values)]
        rows = [
            {h: ("" if v is None else str(v).strip()) for h, v in zip(header, raw) if h}
            for raw in values
        ]
        return [h for h in header if h], rows
    raise ValueError(f"Unsupported input type {suffix!r}; use .csv or .xlsx")


def parse_order_date(text: str) -> date:
    cleaned = (text or "").strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"order_date not recognised: {text!r}")


def staged_keys(staging_dir: Path, channel: str) -> set[tuple[str, str]]:
    """Cross-run idempotency (FR-07). The (channel_order_id, sku) pairs already in an ORDER_IMPORT proposal for this
    channel that is still PENDING or APPROVED. A REJECTED proposal does not count: nothing was imported from it,
    so the same file may be uploaded again."""
    seen: set[tuple[str, str]] = set()
    if not staging_dir.exists():
        return seen
    for path in staging_dir.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("action_type") != "ORDER_IMPORT" or record.get("status") == "REJECTED":
            continue
        payload = record.get("payload") or {}
        if payload.get("channel") != channel:
            continue
        for order in payload.get("orders", []):
            seen.add((order["channel_order_id"], order["sku"]))
    return seen


def normalise(rows: list[dict[str, str]], mapping: dict, channel: str) -> IngestResult:
    """Validate and de-duplicate rows. Duplicate key is (channel_order_id, sku)."""
    req = mapping["required"]
    optional = mapping.get("optional", {})
    result = IngestResult()
    seen: dict[tuple[str, str], dict] = {}

    for line_no, row in enumerate(rows, start=2):  # line 1 is the header
        try:
            order_id = row.get(req["channel_order_id"], "").strip()
            sku = row.get(req["sku"], "").strip()
            if not order_id or not sku:
                raise ValueError("channel_order_id and sku are required")
            qty_text = row.get(req["quantity"], "").strip()
            try:
                quantity = int(qty_text)
            except ValueError:
                raise ValueError(f"quantity is not an integer: {qty_text!r}") from None
            if quantity <= 0:
                raise ValueError(f"quantity must be positive, got {quantity}")
            amount = parse_money(row.get(req["amount"]), "amount")
            order_date = parse_order_date(row.get(req["order_date"], ""))
        except ValueError as exc:
            result.exceptions.append({"line_no": line_no, "reason": str(exc)})
            continue

        record = {
            "channel": channel,
            "channel_order_id": order_id,
            "sku": sku,
            "quantity": quantity,
            "amount": str(amount),
            "order_date": order_date.isoformat(),
        }
        for field_name, column in optional.items():
            if column in row:
                record[field_name] = row[column].strip()

        key = (order_id, sku)
        if key in seen:
            if seen[key] == record:
                result.duplicates_skipped += 1
            else:
                result.exceptions.append(
                    {
                        "line_no": line_no,
                        "order_id": order_id,
                        "sku": sku,
                        "reason": "conflicting duplicate for order and SKU; first row kept",
                    }
                )
            continue
        seen[key] = record
        result.orders.append({**record, "line_no": line_no})
    return result


def run(channel: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=f"Ingest a {channel} order export as a PENDING proposal.")
    parser.add_argument("--input", required=True, type=Path, help="CSV or XLSX export")
    parser.add_argument("--mappings", type=Path, default=DEFAULT_MAPPINGS)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument(
        "--live",
        action="store_true",
        help="Not implemented in the MVP build; the script refuses to run with this flag.",
    )
    args = parser.parse_args(argv)

    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": "live mode is not implemented in the MVP build (CLAUDE.md §2A)"}, indent=2))
        return 3

    mapping = json.loads(args.mappings.read_text(encoding="utf-8"))[channel]
    header, rows = load_table(args.input)
    missing = [col for col in mapping["required"].values() if col not in header]
    if missing:
        print(json.dumps({"status": "REJECTED", "reason": "missing required columns", "missing_columns": missing, "found_columns": header}, indent=2, ensure_ascii=False))
        return 2

    result = normalise(rows, mapping, channel)
    valid = list(result.orders)
    already = staged_keys(args.staging_dir, channel)
    fresh = [o for o in valid if (o["channel_order_id"], o["sku"]) not in already]
    result.orders = fresh
    run_id = new_run_id(f"{channel}-orders")
    if fresh:
        status = "PENDING"
    elif valid:
        status = "NOTHING_NEW"  # every valid line was already staged by an earlier run
    else:
        status = "NO_VALID_ROWS"
    summary: dict = {
        "run_id": run_id,
        "channel": channel,
        "input": args.input.name,
        "rows_read": len(rows),
        "orders_valid": len(fresh),
        "duplicates_skipped": result.duplicates_skipped,
        "already_staged_skipped": len(valid) - len(fresh),
        "exceptions": result.exceptions,
        "status": status,
    }
    if not mapping.get("verified", False):
        summary["warning"] = "column mapping is provisional; verify against a real export before live use"
    if result.orders:
        proposal = write_pending_proposal(
            name="order_import",
            action_type="ORDER_IMPORT",
            payload={"channel": channel, "mapping_verified": bool(mapping.get("verified", False)), "orders": result.orders},
            run_id=run_id,
            staging_dir=args.staging_dir,
            dry_run=True,
        )
        summary["proposal_file"] = str(proposal)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0
