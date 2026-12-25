"""Amazon SP-API order ingest adapter (roadmap M1, owner action O3). Dry-run by default; no network in this build.

Reads an SP-API Orders payload (fixture or a saved response), normalises FBA (AFN) and Merchant-Fulfilled (MFN, including
Easy Ship) order lines, and stages them as a PENDING ORDER_IMPORT proposal through channel_ingest.normalise.

Idempotency (FR-07): duplicates are skipped inside one file (channel_ingest.normalise). Lines already staged by an earlier
run are skipped too, keyed on (AmazonOrderId, SellerSKU). Canceled orders are not staged.

Live (--live): refused with exit 3 unless OPALCOM_LIVE_ENABLED=1 and AMAZON_SP_REFRESH_TOKEN, AMAZON_SP_CLIENT_ID and
AMAZON_SP_CLIENT_SECRET are present and not placeholders. Even then the live fetch is refused: the field mapping is not
verified and no live fetch client exists in this build (AGENTS §12, O3).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import live_enabled  # noqa: E402
from channel_ingest import DEFAULT_MAPPINGS, normalise  # noqa: E402
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, new_run_id, write_pending_proposal  # noqa: E402
from send_digest import is_placeholder  # noqa: E402

EXIT_INVALID, EXIT_REFUSED = 2, 3
CHANNEL = "amazon"
CREDENTIALS = ("AMAZON_SP_REFRESH_TOKEN", "AMAZON_SP_CLIENT_ID", "AMAZON_SP_CLIENT_SECRET")
SKIP_STATUSES = {"canceled", "cancelled"}


def flatten(payload: dict) -> tuple[list[dict], int]:
    """SP-API shape to flat rows keyed by the mapping's column names. Returns (rows, canceled_orders_skipped)."""
    orders = payload.get("payload", payload).get("Orders", [])
    rows, skipped = [], 0
    for order in orders:
        if str(order.get("OrderStatus", "")).strip().lower() in SKIP_STATUSES:
            skipped += 1
            continue
        state = (order.get("ShippingAddress") or {}).get("StateOrRegion", "")
        for item in order.get("OrderItems", []):
            price = item.get("ItemPrice") or {}
            rows.append({
                "AmazonOrderId": str(order.get("AmazonOrderId", "")).strip(),
                "SellerSKU": str(item.get("SellerSKU", "")).strip(),
                "QuantityOrdered": str(item.get("QuantityOrdered", "")),
                "PurchaseDate": str(order.get("PurchaseDate", ""))[:10],
                "ItemPrice": str(price.get("Amount", "")),
                "OrderStatus": str(order.get("OrderStatus", "")),
                "ShippingState": str(state),
                "FulfillmentChannel": str(order.get("FulfillmentChannel", "")),
            })
    return rows, skipped


def already_staged(staging_dir: Path) -> set[tuple[str, str]]:
    """(AmazonOrderId, SellerSKU) pairs in PENDING or approved amazon ORDER_IMPORT proposals already in staging."""
    seen: set[tuple[str, str]] = set()
    if not staging_dir.exists():
        return seen
    for path in staging_dir.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("action_type") != "ORDER_IMPORT":
            continue
        payload = record.get("payload") or {}
        if payload.get("channel") != CHANNEL:
            continue
        for order in payload.get("orders", []):
            seen.add((order["channel_order_id"], order["sku"]))
    return seen


def credentials_present(env: dict) -> list[str]:
    return [name for name in CREDENTIALS if is_placeholder(str(env.get(name, "")).strip()) or not str(env.get(name, "")).strip()]


def run(argv: list[str] | None = None, *, env: dict | None = None) -> int:
    parser = argparse.ArgumentParser(description="Amazon SP-API order ingest (dry-run default; live refused in this build).")
    parser.add_argument("--input", type=Path, help="SP-API Orders payload JSON (fixture or saved response).")
    parser.add_argument("--mappings", type=Path, default=DEFAULT_MAPPINGS)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    if env is None:
        load_env(REPO_ROOT / ".env")
        env = dict(os.environ)

    if args.live:
        missing = credentials_present(env)
        if not live_enabled(True):
            print(json.dumps({"status": "REFUSED", "reason": "live refused: OPALCOM_LIVE_ENABLED=1 is required (CLAUDE.md §2A)"}, indent=2))
            return EXIT_REFUSED
        if missing:
            print(json.dumps({"status": "REFUSED", "reason": "live refused: SP-API credentials missing or placeholders: " + ", ".join(missing)}, indent=2))
            return EXIT_REFUSED
        print(json.dumps({"status": "REFUSED", "reason": "live refused: the SP-API field mapping is unverified and no live fetch client is built in this release (O3)"}, indent=2))
        return EXIT_REFUSED

    if not args.input:
        parser.error("--input is required in dry-run")
    mapping = json.loads(args.mappings.read_text(encoding="utf-8"))[CHANNEL]
    payload = json.loads(args.input.read_text(encoding="utf-8"))
    rows, canceled = flatten(payload)
    result = normalise(rows, mapping, CHANNEL)
    staged = already_staged(args.staging_dir)
    fresh = [o for o in result.orders if (o["channel_order_id"], o["sku"]) not in staged]
    summary = {"channel": CHANNEL, "input": args.input.name, "rows_read": len(rows), "canceled_orders_skipped": canceled,
               "orders_valid": len(fresh), "duplicates_skipped": result.duplicates_skipped,
               "already_staged_skipped": len(result.orders) - len(fresh), "exceptions": result.exceptions,
               "status": "PENDING" if fresh else "NOTHING_NEW", "warning": "mapping is provisional (verified: false)"}
    if fresh:
        run_id = new_run_id("amazon-orders")
        summary["proposal"] = str(write_pending_proposal(
            name="order_import", action_type="ORDER_IMPORT",
            payload={"channel": CHANNEL, "mapping_verified": bool(mapping.get("verified", False)), "orders": fresh},
            run_id=run_id, staging_dir=args.staging_dir, dry_run=True))
    print(json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
