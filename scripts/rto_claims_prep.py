"""RTO grading and marketplace claim drafts (dry-run).

Reads warehouse return-unboxing scan logs (Amazon, Flipkart, Meesho and webshop COD and prepaid RTOs) and classifies each
returned unit into one of three buckets:
  RESELLABLE         sealed, restock to Good Warehouse
  REFURBISHABLE      opened and used but sellable, route to QC / Repack Warehouse
  WRITE_OFF_CLAIM    DAMAGED_TRANSIT, EMPTY_BOX or WRONG_ITEM_RETURNED, route to Write-Off / Claim Warehouse

For WRITE_OFF_CLAIM units on a marketplace order, the script drafts a claim packet: Amazon Safe-T, Flipkart SPF or Meesho
Claims. A draft needs a claim window still open (CLAUDE.md §3C.2), unboxing photo evidence, and a claim value no higher than
the order value. Units that fail a check are listed with the reason. A draft is due at least 12 hours before the window ends.

Every unit also gets an ERPNext Stock Entry (Material Transfer) payload from the returns transit warehouse to its bucket.

Photo evidence is referenced as an internal MinIO key (s3://opalcom-media/<key>). No public URL is written unless one is
configured outside this script (RETURN_EVIDENCE_PUBLIC_BASE_URL, see return_station.py).

Dry-run only. Nothing is uploaded, filed on a marketplace, or moved in ERPNext. --live exits 3 (CLAUDE.md §2A, D8).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import stage_pending  # noqa: E402
from common import DEFAULT_STAGING_DIR, IST, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = ("live marketplace claim filing, MinIO writes and ERPNext stock moves are not built. This script drafts "
                "packets from scan-log fixtures or an input folder only (use --dry-run). CLAUDE.md §2A, §3C, D8.")
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "recon" / "rto"
RULES_PATH = REPO_ROOT / "scripts" / "config" / "cash_returns_rules.json"
STAGING_ROOT = DEFAULT_STAGING_DIR
MEDIA_BUCKET = "opalcom-media"
AWB_RE = re.compile(r"^[A-Za-z0-9]{6,30}$")
KEY_RE = re.compile(r"^returns/[A-Za-z0-9]{6,30}/[A-Za-z0-9._-]{1,120}$")
ZERO = Decimal("0")
CENT = Decimal("0.01")
BUCKETS = ("RESELLABLE", "REFURBISHABLE", "WRITE_OFF_CLAIM")


class RtoError(RuntimeError):
    pass


def money(value) -> Decimal:
    raw = (value or "").strip() or "0"
    return Decimal(raw).quantize(CENT, rounding=ROUND_HALF_UP)


def load_rules() -> dict:
    cfg = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    if cfg.get("ca_verified") is not False:
        raise RtoError("cash_returns_rules.json must carry ca_verified false (D9)")
    r = cfg["rto"]
    return {"lead_hours": int(r["claim_lead_hours"]), "source": r["source_warehouse"],
            "claim_paths": r["claim_paths"], "conditions": r["conditions"]}


def grade(row: dict, rules: dict) -> dict:
    rid = row["return_id"].strip()
    code = row["condition_code"].strip()
    if code not in rules["conditions"]:
        raise RtoError(f"{rid}: unknown condition_code {code!r}")
    c = rules["conditions"][code]
    return {"condition_code": code, "bucket": c["bucket"], "defect_code": c["defect"], "warehouse": c["warehouse"]}


def stock_entry(row: dict, g: dict, rules: dict) -> dict:
    sku = row["sku"].strip()
    return {"doctype": "Stock Entry", "stock_entry_type": "Material Transfer", "purpose": "Material Transfer",
            "reference": row["return_id"].strip(), "from_warehouse": rules["source"], "to_warehouse": g["warehouse"],
            "items": [{"item_code": sku, "qty": 1, "s_warehouse": rules["source"], "t_warehouse": g["warehouse"]}],
            "_submit": "NOT_SUBMITTED", "status": STATUS}


def claim_for(row: dict, g: dict, rules: dict, as_of_start: datetime) -> tuple[dict | None, str]:
    """Return (claim packet, reason). The reason is DRAFTED or the reason a claim was not drafted."""
    if g["bucket"] != "WRITE_OFF_CLAIM":
        return None, "NOT_CLAIMABLE_BUCKET"
    platform = row["platform"].strip().upper()
    claim_type = rules["claim_paths"].get(platform)
    if claim_type is None:
        return None, "NO_CLAIM_PATH"
    awb = row["awb"].strip()
    if not AWB_RE.match(awb):
        raise RtoError(f"{row['return_id']}: AWB format invalid")
    key = row["unboxing_photo_key"].strip()
    if not KEY_RE.match(key):
        return None, "NO_PHOTO_EVIDENCE"
    window_raw = row["claim_window_ends_at"].strip()
    if not window_raw:
        return None, "CLAIM_WINDOW_MISSING"
    window_end = datetime.fromisoformat(window_raw)
    if as_of_start >= window_end:
        return None, "CLAIM_WINDOW_CLOSED"
    value = money(row["claim_value_inr"])
    order_value = money(row["order_value_inr"])
    if value <= ZERO:
        return None, "CLAIM_VALUE_ZERO"
    if value > order_value:
        return None, "CLAIM_VALUE_EXCEEDS_ORDER"
    draft_by = window_end - timedelta(hours=rules["lead_hours"])
    claim = {"claim_id": f"{claim_type}-{awb}", "claim_type": claim_type, "platform": platform,
             "order_id": row["order_id"].strip(), "awb": awb, "return_tracking_id": row["return_tracking_id"].strip(),
             "return_id": row["return_id"].strip(), "sku": row["sku"].strip(), "defect_code": g["defect_code"],
             "payment_mode": row["payment_mode"].strip(), "photo_refs": [f"s3://{MEDIA_BUCKET}/{key}"],
             "claim_value_inr": str(value), "order_value_inr": str(order_value),
             "claim_window_ends_at": window_end.isoformat(), "draft_by": draft_by.isoformat(),
             "status": STATUS, "warnings": []}
    if as_of_start >= draft_by:
        claim["warnings"].append("LATE_DRAFT: the 12-hour lead before the window end has passed")
    return claim, "DRAFTED"


def analyse(rows: list[dict], rules: dict, as_of: date) -> dict:
    as_of_start = datetime(as_of.year, as_of.month, as_of.day, tzinfo=IST)
    units, claims, not_drafted, stock_entries = [], [], [], []
    counts = {b: 0 for b in BUCKETS}
    for row in rows:
        g = grade(row, rules)
        counts[g["bucket"]] += 1
        claim, reason = claim_for(row, g, rules, as_of_start)
        units.append({"return_id": row["return_id"].strip(), "platform": row["platform"].strip().upper(),
                      "awb": row["awb"].strip(), "sku": row["sku"].strip(), **g, "claim": reason})
        if claim is not None:
            claims.append(claim)
        elif g["bucket"] == "WRITE_OFF_CLAIM":
            not_drafted.append({"return_id": row["return_id"].strip(), "reason": reason})
        stock_entries.append(stock_entry(row, g, rules))
    digest = [f"CLAIM DRAFT PENDING: {c['claim_type']} {c['awb']} INR {c['claim_value_inr']} ({c['defect_code']}), "
              f"draft by {c['draft_by']}." for c in claims]
    digest += [f"NOT DRAFTED {n['return_id']}: {n['reason']}." for n in not_drafted]
    return {"units": units, "claims": claims, "not_drafted": not_drafted, "stock_entries": stock_entries,
            "counts": counts, "digest": digest}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RTO grading and claim drafts (dry-run; D8 PENDING).")
    parser.add_argument("--dry-run", action="store_true", help="Stage PENDING packets (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: no marketplace claim or ERP move is made.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    parser.add_argument("--staging-dir", type=Path, default=None,
                        help="Optional approval queue: also stage the claim drafts as one PENDING RTO_CLAIM_DRAFTS record (D8).")
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    rules = load_rules()
    result = analyse(read_csv(args.input_dir / "returns_scan_log.csv"), rules, as_of)
    warnings = ["Nothing is filed on a marketplace or moved in ERPNext. Each claim and transfer needs promoter approval (D8).",
                "Photo evidence is an internal MinIO reference. Public URLs need RETURN_EVIDENCE_PUBLIC_BASE_URL.",
                "Safe-T, SPF and Meesho claim fields are not checked against the seller portals (cash_returns_rules.json)."]
    packet = {"packet": "rto_claims", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run",
              "live_effect": "none", "warnings": warnings, "bucket_counts": result["counts"],
              "claims_drafted": len(result["claims"]), "claims_not_drafted": len(result["not_drafted"]),
              "units": result["units"], "claims": result["claims"], "not_drafted": result["not_drafted"],
              "stock_entries": result["stock_entries"], "digest_lines": result["digest"]}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"rto_claims_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    staged = None
    if args.staging_dir is not None and result["claims"]:
        body = json.dumps(packet, sort_keys=True, default=str).encode("utf-8")
        stamp = now_ist().strftime("%Y%m%d-%H%M%S-%f")
        staged = stage_pending(args.staging_dir, f"rto_claims_{stamp}_{hashlib.sha256(body).hexdigest()[:12]}.json",
                               "RTO_CLAIM_DRAFTS", packet).name
    print(json.dumps({"status": STATUS, "packet": str(path), "bucket_counts": result["counts"],
                      "claims_drafted": len(result["claims"]), "staged": staged}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
