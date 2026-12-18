"""Meesho order export ingestion (CSV/XLSX). Dry-run only; writes a PENDING proposal.

Usage:
  python3 sync_meesho_csv.py --input data/imports/meesho/orders.csv [--staging-dir DIR]
"""
import sys

from channel_ingest import run

if __name__ == "__main__":
    sys.exit(run("meesho", sys.argv[1:]))
