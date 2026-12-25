"""Marketplace rate-card CSV importer and verifier (roadmap §6.2). D8 gated.

Modes
- default (dry-run): parses a channel fee-schedule CSV and stages a PENDING proposal in data/staging_approvals/
  as rate_card_update_<YYYYMMDD>_<channel>.json, with verified: false. It also prints the diff against the current card.
  It writes no rate card.
- --apply-approved PATH: only for a proposal whose status the promoter has set to APPROVED. It re-checks the payload
  hash (tamper check), then writes data/rate_cards/<channel>_fees.json with verified: true, verified_at, verified_by.
  Any other status is refused (exit 3). Writing verified: true is the only path to that flag.

CSV columns (one row per shipping slab; fee columns must be the same on every row of a channel):
  channel, category, commission_pct, closing_fee_inr, fixed_fee_inr, collection_fee_inr, fee_gst_pct,
  shipping_up_to_kg, shipping_inr, source, as_of
Supported channels: amazon, flipkart, meesho. The source column must name the seller fee schedule.

Once a card is verified, scripts/rate_card_drift.py (FR-16) uses it. The structural model still needs owner/CA review.
Exit codes: 0 ok, 2 invalid CSV, 3 refused by the approval gate.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import APPROVED, ApprovalError, append_audit, atomic_write_json, load_record, stage_pending  # noqa: E402
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist, payload_hash  # noqa: E402
from send_digest import is_placeholder  # noqa: E402

EXIT_INVALID, EXIT_REFUSED = 2, 3
SUPPORTED = ("amazon", "flipkart", "meesho")
RATE_CARD_DIR = REPO_ROOT / "data" / "rate_cards"
ACTION = "RATE_CARD_UPDATE"
REQUIRED = ["channel", "category", "commission_pct", "closing_fee_inr", "fixed_fee_inr", "collection_fee_inr",
            "fee_gst_pct", "shipping_up_to_kg", "shipping_inr", "source", "as_of"]
SHARED_FEE_COLUMNS = ["closing_fee_inr", "fixed_fee_inr", "collection_fee_inr", "fee_gst_pct"]


class ImportError_(ValueError):
    pass


def _dec(value: str, field: str, lo: str = "0", hi: str | None = None) -> Decimal:
    try:
        d = Decimal((value or "").strip())
    except InvalidOperation:
        raise ImportError_(f"{field}: not a number: {value!r}") from None
    if d < Decimal(lo) or (hi is not None and d > Decimal(hi)):
        raise ImportError_(f"{field}: out of range: {value!r}")
    return d


def parse_csv(path: Path) -> dict:
    """Returns the proposed rate card (verified false) for one channel. Raises ImportError_ on any problem."""
    raw = path.read_bytes()
    rows = list(csv.DictReader(raw.decode("utf-8").splitlines()))
    if not rows:
        raise ImportError_("CSV has no data rows")
    missing = [c for c in REQUIRED if c not in (rows[0].keys() or [])]
    if missing:
        raise ImportError_(f"missing columns: {', '.join(missing)}")
    channels = {r["channel"].strip().lower() for r in rows}
    if len(channels) != 1:
        raise ImportError_("one channel per file; found: " + ", ".join(sorted(channels)))
    channel = channels.pop()
    if channel not in SUPPORTED:
        raise ImportError_(f"unsupported channel: {channel!r}")
    sources = {r["source"].strip() for r in rows}
    as_ofs = {r["as_of"].strip() for r in rows}
    if len(sources) != 1 or len(as_ofs) != 1:
        raise ImportError_("source and as_of must be the same on every row")
    source, as_of = sources.pop(), as_ofs.pop()
    if not source or is_placeholder(source) or "TODO" in source.upper():
        raise ImportError_("source must name the seller fee schedule (blank, placeholder or TODO is refused)")
    try:
        date.fromisoformat(as_of)
    except ValueError:
        raise ImportError_(f"as_of must be YYYY-MM-DD: {as_of!r}") from None

    shared = {c: _dec(rows[0][c], c, hi="100" if c == "fee_gst_pct" else None) for c in SHARED_FEE_COLUMNS}
    for r in rows:
        for c in SHARED_FEE_COLUMNS:
            if _dec(r[c], c, hi="100" if c == "fee_gst_pct" else None) != shared[c]:
                raise ImportError_(f"{c} must be the same on every row of a channel")

    commission: dict[str, float] = {}
    slabs: dict[Decimal, Decimal] = {}
    for r in rows:
        category = r["category"].strip().lower()
        if not category:
            raise ImportError_("category is blank")
        pct = _dec(r["commission_pct"], "commission_pct", hi="100")
        if category in commission and Decimal(str(commission[category])) != pct:
            raise ImportError_(f"commission_pct for {category!r} differs between rows")
        commission[category] = float(pct)
        up_to = _dec(r["shipping_up_to_kg"], "shipping_up_to_kg")
        if up_to <= 0:
            raise ImportError_("shipping_up_to_kg must be above 0")
        inr = _dec(r["shipping_inr"], "shipping_inr")
        if up_to in slabs and slabs[up_to] != inr:
            raise ImportError_(f"two shipping prices for up to {up_to} kg")
        slabs[up_to] = inr
    if "default" not in commission:
        raise ImportError_("a 'default' category row is required (the drift model uses it)")

    return {
        "channel": channel,
        "version": f"import-{as_of}",
        "verified": False,
        "as_of": as_of,
        "source": source,
        "fee_gst_pct": float(shared["fee_gst_pct"]),
        "commission_pct_by_category": commission,
        "closing_fee_inr": float(shared["closing_fee_inr"]),
        "fixed_fee_inr": float(shared["fixed_fee_inr"]),
        "collection_fee_inr": float(shared["collection_fee_inr"]),
        "shipping_slabs": [{"up_to_kg": float(k), "inr": float(v)} for k, v in sorted(slabs.items())],
        "_csv_sha256": hashlib.sha256(raw).hexdigest(),
    }


def diff_cards(current: dict | None, proposed: dict) -> list[dict]:
    if current is None:
        return [{"field": "(new card)", "current": None, "proposed": proposed["channel"]}]
    out = []
    for key, value in proposed.items():
        if key.startswith("_") or key in ("verified", "version"):
            continue
        if current.get(key) != value:
            out.append({"field": key, "current": current.get(key), "proposed": value})
    return out


def stage(csv_path: Path, staging_dir: Path, rate_card_dir: Path, as_of: str | None = None) -> dict:
    card = parse_csv(csv_path)
    if as_of:
        card["as_of"] = as_of
    source_hash = card.pop("_csv_sha256")
    channel = card["channel"]
    current_path = rate_card_dir / f"{channel}_fees.json"
    current = json.loads(current_path.read_text(encoding="utf-8")) if current_path.exists() else None
    payload = {"channel": channel, "card": card, "csv_name": csv_path.name, "source_sha256": source_hash}
    filename = f"rate_card_update_{now_ist():%Y%m%d}_{channel}.json"
    path = stage_pending(staging_dir, filename, ACTION, payload)
    return {"status": "PENDING", "verified": False, "channel": channel, "proposal": str(path),
            "diff": diff_cards(current, card), "current_verified": bool(current and current.get("verified") is True)}


def apply_approved(proposal: Path, rate_card_dir: Path, audit_path: Path | None = None) -> dict:
    record = load_record(proposal)
    if record.get("status") != APPROVED:
        raise ApprovalError(f"status is {record.get('status')}; only an APPROVED proposal can be applied")
    if record.get("action_type") != ACTION:
        raise ApprovalError("not a rate-card proposal")
    if payload_hash(record["payload"]) != record.get("payload_hash"):
        raise ApprovalError("payload does not match its hash; the proposal was changed after staging")
    payload = record["payload"]
    channel = payload["channel"]
    if channel not in SUPPORTED:
        raise ApprovalError(f"unsupported channel in proposal: {channel!r}")
    target = rate_card_dir / f"{channel}_fees.json"
    existing = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    new_card = {**payload["card"], "verified": True, "verified_at": now_ist().isoformat(),
                "verified_by": record.get("approved_by"), "approval_file": proposal.name,
                "return_penalty_inr": existing.get("return_penalty_inr", 0.0)}
    atomic_write_json(target, new_card)
    append_audit({"event": "rate_card_verified", "channel": channel, "file": proposal.name,
                  "actor_id": str(record.get("approved_by"))}, audit_path)
    return {"status": "APPLIED", "verified": True, "channel": channel, "written": str(target)}


def run(argv: list[str] | None = None, *, rate_card_dir: Path = RATE_CARD_DIR, staging_dir: Path = DEFAULT_STAGING_DIR,
        audit_path: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import a marketplace fee schedule CSV (dry-run default; D8 gated).")
    parser.add_argument("--input", type=Path, help="Fee schedule CSV to stage.")
    parser.add_argument("--as-of", default=None, help="Override the as_of date (YYYY-MM-DD).")
    parser.add_argument("--apply-approved", type=Path, help="Write the verified card from an APPROVED proposal.")
    parser.add_argument("--staging-dir", type=Path, default=staging_dir)
    parser.add_argument("--rate-card-dir", type=Path, default=rate_card_dir)
    args = parser.parse_args(argv)
    rate_card_dir, staging_dir = args.rate_card_dir, args.staging_dir
    try:
        if args.apply_approved:
            result = apply_approved(args.apply_approved, rate_card_dir, audit_path)
        elif args.input:
            result = stage(args.input, staging_dir, rate_card_dir, args.as_of)
        else:
            parser.error("pass --input (dry-run staging) or --apply-approved PATH")
            return EXIT_INVALID
    except ApprovalError as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    except (ImportError_, OSError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "INVALID", "reason": str(exc)}, indent=2))
        return EXIT_INVALID
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run())
