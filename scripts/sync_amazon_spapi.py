"""Amazon SP-API order ingest (roadmap M1, owner action O3). Dry-run by default.

Fixture mode (default): reads an SP-API Orders payload (a fixture or a saved response) and stages it.
Live mode (--live): fetches orders with a live LWA token exchange and GET /orders/v0/orders (plus one
GET /orders/v0/orders/{id}/orderItems per order), then stages the result. It needs OPALCOM_LIVE_ENABLED=1 and
AMAZON_SP_REFRESH_TOKEN, AMAZON_SP_CLIENT_ID, AMAZON_SP_CLIENT_SECRET and AMAZON_SP_MARKETPLACE_ID, none of them
placeholders. Otherwise it exits 3 before any network call.

Both modes normalise FBA (AFN) and Merchant-Fulfilled (MFN, including Easy Ship) lines through channel_ingest.normalise
and stage a PENDING ORDER_IMPORT proposal (D8). Nothing is written to Amazon. Live mode only reads.

Idempotency (FR-07): duplicates are skipped inside one fetch (channel_ingest.normalise). Lines already staged by an
earlier run are skipped too, keyed on (AmazonOrderId, SellerSKU) by channel_ingest.staged_keys. Canceled orders are
not staged. Secrets and access tokens are never printed or written.

The field mapping is provisional (verified: false). The proposal records mapping_verified so the promoter can see it.
The India marketplace is served from the EU SP-API endpoint. Check one live sandbox response before trusting the
mapping (O3).
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import live_enabled  # noqa: E402
from channel_ingest import DEFAULT_MAPPINGS, normalise, staged_keys  # noqa: E402
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, new_run_id, write_pending_proposal  # noqa: E402
from send_digest import is_placeholder  # noqa: E402

EXIT_INVALID, EXIT_REFUSED, EXIT_FAILED = 2, 3, 1
CHANNEL = "amazon"
LWA_URL = "https://api.amazon.com/auth/o2/token"
SP_BASE = "https://sellingpartnerapi-eu.amazon.com"
TIMEOUT_S = 25
MAX_PAGES = 50
MAX_DAYS = 30
CREDENTIALS = ("AMAZON_SP_REFRESH_TOKEN", "AMAZON_SP_CLIENT_ID", "AMAZON_SP_CLIENT_SECRET", "AMAZON_SP_MARKETPLACE_ID")
SKIP_STATUSES = {"canceled", "cancelled"}

# (method, url, headers, body bytes or None) -> parsed JSON dict
Transport = Callable[[str, str, dict, bytes | None], dict]


class AmazonFetchError(RuntimeError):
    """A failed live call. The message never contains a token, secret or response body."""


def http_transport(method: str, url: str, headers: dict, body: bytes | None) -> dict:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise AmazonFetchError(f"HTTP {exc.code} from {urllib.parse.urlsplit(url).path}") from None
    except socket.timeout:
        raise TimeoutError from None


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


def credentials_present(env: dict) -> list[str]:
    """Names (never values) of required variables that are blank or still placeholders."""
    return [name for name in CREDENTIALS if is_placeholder(str(env.get(name, "")).strip()) or not str(env.get(name, "")).strip()]


def fetch_live(env: dict, transport: Transport, created_after: str) -> dict:
    """LWA token exchange, then paginated orders and per-order items. Read-only GET calls after the token POST."""
    form = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": env["AMAZON_SP_REFRESH_TOKEN"],
        "client_id": env["AMAZON_SP_CLIENT_ID"],
        "client_secret": env["AMAZON_SP_CLIENT_SECRET"],
    }).encode("utf-8")
    token = transport("POST", LWA_URL, {"Content-Type": "application/x-www-form-urlencoded"}, form).get("access_token")
    if not token:
        raise AmazonFetchError("no access token in the LWA response")
    headers = {"x-amz-access-token": token, "Accept": "application/json"}
    marketplace = env["AMAZON_SP_MARKETPLACE_ID"]

    orders: list[dict] = []
    next_token = None
    for _ in range(MAX_PAGES):
        if next_token:
            query = {"MarketplaceIds": marketplace, "NextToken": next_token}
        else:
            query = {"MarketplaceIds": marketplace, "CreatedAfter": created_after}
        page = transport("GET", f"{SP_BASE}/orders/v0/orders?{urllib.parse.urlencode(query)}", headers, None).get("payload", {})
        orders.extend(page.get("Orders", []))
        next_token = page.get("NextToken")
        if not next_token:
            break
    else:
        raise AmazonFetchError(f"stopped after {MAX_PAGES} pages; narrow --days")

    for order in orders:
        order_id = urllib.parse.quote(str(order.get("AmazonOrderId", "")), safe="")
        items = transport("GET", f"{SP_BASE}/orders/v0/orders/{order_id}/orderItems", headers, None).get("payload", {})
        order["OrderItems"] = items.get("OrderItems", [])
    return {"payload": {"Orders": orders}}


def run(argv: list[str] | None = None, *, env: dict | None = None, transport: Transport | None = None) -> int:
    parser = argparse.ArgumentParser(description="Amazon SP-API order ingest (dry-run default; live is gated and read-only).")
    parser.add_argument("--input", type=Path, help="SP-API Orders payload JSON (fixture or saved response). Dry-run only.")
    parser.add_argument("--mappings", type=Path, default=DEFAULT_MAPPINGS)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--live", action="store_true", help="Fetch from SP-API (needs OPALCOM_LIVE_ENABLED=1 and credentials).")
    parser.add_argument("--days", type=int, default=1, help=f"Live window in days, 1 to {MAX_DAYS}.")
    args = parser.parse_args(argv)
    if env is None:
        load_env(REPO_ROOT / ".env")
        env = dict(os.environ)

    if args.live:
        if not live_enabled(True):
            print(json.dumps({"status": "REFUSED", "reason": "live refused: OPALCOM_LIVE_ENABLED=1 is required (CLAUDE.md §2A)"}, indent=2))
            return EXIT_REFUSED
        missing = credentials_present(env)
        if missing:
            print(json.dumps({"status": "REFUSED", "reason": "live refused: SP-API settings missing or placeholders: " + ", ".join(missing)}, indent=2))
            return EXIT_REFUSED
        if not 1 <= args.days <= MAX_DAYS:
            parser.error(f"--days must be between 1 and {MAX_DAYS}")
        since = (datetime.now(timezone.utc) - timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            payload = fetch_live(env, transport or http_transport, since)
        except (AmazonFetchError, OSError, TimeoutError, ValueError, KeyError) as exc:
            # Report the class only. The message may describe a path but never a token or secret.
            print(json.dumps({"status": "FAILED", "reason": f"live fetch failed: {type(exc).__name__}", "detail": str(exc)[:160]}, indent=2))
            return EXIT_FAILED
        source, input_name, since_out = "live", "sp-api", since
    else:
        if not args.input:
            parser.error("--input is required in dry-run (or pass --live with credentials)")
        payload = json.loads(args.input.read_text(encoding="utf-8"))
        source, input_name, since_out = "fixture", args.input.name, None

    mapping = json.loads(args.mappings.read_text(encoding="utf-8"))[CHANNEL]
    rows, canceled = flatten(payload)
    result = normalise(rows, mapping, CHANNEL)
    valid = list(result.orders)
    staged = staged_keys(args.staging_dir, CHANNEL)
    fresh = [o for o in valid if (o["channel_order_id"], o["sku"]) not in staged]
    result.orders = fresh
    summary = {"channel": CHANNEL, "source": source, "input": input_name, "since": since_out,
               "rows_read": len(rows), "canceled_orders_skipped": canceled,
               "orders_valid": len(fresh), "duplicates_skipped": result.duplicates_skipped,
               "already_staged_skipped": len(valid) - len(fresh), "exceptions": result.exceptions,
               "status": "PENDING" if fresh else "NOTHING_NEW", "mapping_verified": bool(mapping.get("verified", False))}
    if not mapping.get("verified", False):
        summary["warning"] = "mapping is provisional (verified: false); check one live sandbox response before relying on it (O3)"
    if fresh:
        run_id = new_run_id("amazon-orders")
        # Staging only: the proposal is PENDING and nothing is sent to Amazon (D8).
        summary["proposal"] = str(write_pending_proposal(
            name="order_import", action_type="ORDER_IMPORT",
            payload={"channel": CHANNEL, "source": source, "mapping_verified": bool(mapping.get("verified", False)), "orders": fresh},
            run_id=run_id, staging_dir=args.staging_dir, dry_run=True))
    print(json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
