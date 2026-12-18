"""Dry-run job dispatcher for the MVP scripts.

Forwards one job to its script in a child process and passes its JSON output through.
It adds no business logic. Every job is dry-run and writes PENDING proposals only
(CLAUDE.md §2A, doc/agent/AGENTS.md §3).

Usage:
  python3 scripts/run_engine.py --dry-run --job meesho-orders --input scripts/tests/fixtures/meesho_sample.csv
  python3 scripts/run_engine.py --dry-run --job tds-msme --input data/imports/payables_2026-12.csv --as-of 2026-12-18
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

JOBS = {
    "flipkart-orders": "sync_flipkart_csv.py",
    "meesho-orders": "sync_meesho_csv.py",
    "tds-msme": "tds_msme_guard.py",
}


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Dispatch one dry-run job.")
    parser.add_argument("--job", required=True, choices=sorted(JOBS))
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--as-of", help="YYYY-MM-DD; only used by tds-msme")
    parser.add_argument("--staging-dir", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="Required. Every job runs as a dry run.")
    parser.add_argument("--live", action="store_true", help="Not implemented; refuses to run.")
    args = parser.parse_args(argv)

    if args.live:
        print('{"status": "REFUSED", "reason": "live mode is not implemented in the MVP build (CLAUDE.md §2A)"}')
        return 3
    if not args.dry_run:
        print('{"status": "REFUSED", "reason": "pass --dry-run; every job runs as a dry run in the MVP build"}')
        return 3

    cmd = [sys.executable, str(HERE / JOBS[args.job]), "--input", str(args.input)]
    if args.as_of:
        cmd += ["--as-of", args.as_of]
    if args.staging_dir:
        cmd += ["--staging-dir", str(args.staging_dir)]

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
