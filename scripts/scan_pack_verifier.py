"""Barcode scan verification before seal (FR-08, CLAUDE §3C.1). Dry-run only.

Compares each order's expected units (pick list) with the barcodes scanned at the pack bench (scan log).
An order is sealable only when its scans match its pick list exactly, unit for unit.

Order statuses:
  VERIFIED              scans match the pick list exactly. seal_allowed = true.
  INCOMPLETE_SCAN       some expected units were not scanned.
  WRONG_ITEM_SCANNED    a scanned barcode is not expected, or more units were scanned than picked.
  NOT_SCANNED           the order is on the pick list but has no scans.
  BAD_BARCODE           a pick-list barcode fails the GS1 check digit or length rule. Fix the master data first.
  UNKNOWN_ORDER         scans exist for an order that is not on the pick list.

Barcodes are checked with the GS1 check digit (EAN-8, UPC-A, EAN-13, GTIN-14). A mistyped code fails here, not at a courier.
Nothing is sealed, shipped or written to ERPNext. --live exits 3 (CLAUDE.md §2A, D8).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live sealing and ERPNext writes are not built: this verifier reads scan logs and stages results only (CLAUDE.md §2A, D8)."
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "packing"
STAGING_ROOT = DEFAULT_STAGING_DIR
GTIN_LENGTHS = (8, 12, 13, 14)


def gs1_check_ok(code: str) -> bool:
    """True when the code is all digits, has a GTIN length, and its last digit is the GS1 check digit."""
    if not code.isdigit() or len(code) not in GTIN_LENGTHS:
        return False
    body, check = code[:-1], int(code[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def verify_order(expected: Counter, scanned: Counter, pick_known: bool) -> str:
    if not pick_known:
        return "UNKNOWN_ORDER"
    if not scanned:
        return "NOT_SCANNED"
    extra = scanned - expected
    if extra:
        return "WRONG_ITEM_SCANNED"
    if expected - scanned:
        return "INCOMPLETE_SCAN"
    return "VERIFIED"


def analyse(pick_rows: list[dict], scan_rows: list[dict]) -> dict:
    expected: dict[str, Counter] = defaultdict(Counter)
    bad: dict[str, list[str]] = defaultdict(list)
    for r in pick_rows:
        oid = r["order_id"].strip()
        code = r["barcode"].strip()
        if not gs1_check_ok(code):
            bad[oid].append(f"{r['sku'].strip()}:{code or 'blank'}")
            continue
        expected[oid][code] += int(r["qty"])
    scanned: dict[str, Counter] = defaultdict(Counter)
    for r in scan_rows:
        scanned[r["order_id"].strip()][r["scanned_barcode"].strip()] += 1

    known = set(expected) | set(bad)  # snapshot before any lookup creates keys in the defaultdicts
    orders = []
    for oid in sorted(set(expected) | set(bad) | set(scanned)):
        if oid in bad:
            status = "BAD_BARCODE"
            detail = bad[oid]
        else:
            status = verify_order(expected[oid], scanned[oid], oid in known)
            detail = []
            if status == "WRONG_ITEM_SCANNED":
                detail = sorted((scanned[oid] - expected[oid]).keys())
            elif status == "INCOMPLETE_SCAN":
                detail = sorted((expected[oid] - scanned[oid]).keys())
        orders.append({"order_id": oid, "status": status, "seal_allowed": status == "VERIFIED", "detail": detail,
                       "expected_units": sum(expected[oid].values()), "scanned_units": sum(scanned[oid].values())})
    counts = Counter(o["status"] for o in orders)
    return {"orders": orders, "counts": dict(sorted(counts.items())),
            "sealable": [o["order_id"] for o in orders if o["seal_allowed"]],
            "blocked": [o["order_id"] for o in orders if not o["seal_allowed"]]}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Barcode scan verification before seal (dry-run; D8 PENDING).")
    parser.add_argument("--dry-run", action="store_true", help="Stage the verification result (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: nothing is sealed or written by this script.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    result = analyse(read_csv(args.input_dir / "pick_list.csv"), read_csv(args.input_dir / "scan_log.csv"))
    digest = [f"BLOCKED {o['order_id']}: {o['status']} {', '.join(o['detail'])}".rstrip() for o in result["orders"]
              if not o["seal_allowed"]]
    packet = {"packet": "scan_pack_verify", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run",
              "live_effect": "none",
              "warnings": ["Nothing is sealed or shipped by this script. Sealing stays a bench action (CLAUDE.md §3C.1).",
                           "Only VERIFIED orders may be sealed. Others need a recount or a corrected pick list."],
              "counts": result["counts"], "sealable": result["sealable"], "blocked": result["blocked"],
              "orders": result["orders"], "digest_lines": digest}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"scan_verify_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "counts": result["counts"],
                      "sealable": len(result["sealable"]), "blocked": len(result["blocked"])}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
