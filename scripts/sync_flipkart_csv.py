"""Flipkart order export ingestion (XLSX/CSV bulk fallback, D4). Dry-run only.

The live Seller API (sync_flipkart.py) is deferred to Phase 2 (D4).

Usage:
  python3 sync_flipkart_csv.py --input data/imports/flipkart/orders.xlsx [--staging-dir DIR]
"""
import sys

from channel_ingest import run

if __name__ == "__main__":
    sys.exit(run("flipkart", sys.argv[1:]))
