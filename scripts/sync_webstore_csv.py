"""Own webstore order export ingestion (CSV, M1). Dry-run only.

Reads a webstore order export and stages it as a PENDING ORDER_IMPORT proposal, through the same normaliser and duplicate
checks as the marketplace imports (FR-07). The column mapping is provisional ("verified": false in
config/channel_mappings.json) until checked against a real webstore export. The ingest warns while it is unverified.

Usage:
  python3 scripts/sync_webstore_csv.py --input data/imports/webstore/orders.csv [--staging-dir DIR]
"""
import sys

from channel_ingest import run

if __name__ == "__main__":
    sys.exit(run("webstore", sys.argv[1:]))
