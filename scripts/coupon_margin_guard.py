"""Coupon and discount margin guard (FR-19, CLAUDE §2A.3 and §2A.4). Dry-run only.

Each proposed coupon is checked before it is staged:
  BLOCKED_DEAL_LOCK        the SKU has campaign_deal_lock = 1. No coupon, stackable or not (CLAUDE §2A.3).
  BLOCKED_MARGIN_FLOOR     the post-discount price gives net contribution margin below the channel floor (CLAUDE §2A.4).
  UNKNOWN_SKU              the coupon names a SKU that is not in the economics file.
  INVALID_DISCOUNT         discount_pct is not above 0 and below 100.
  PENDING                  passes both checks. Staged for promoter approval (D8). Nothing is published.

The post-discount price is rounded up to the paisa, so rounding never flatters the margin. The floor comes from
config/automation_rules.json (margin.floor_pct), per channel. Margin uses margin_rules.net_margin_pct, the same
function the rest of the margin checks use.

--live exits 3. No coupon is created, published or applied (CLAUDE.md §2A, D8).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402
from margin_rules import MarginError, floor_price_inc_gst, net_margin_pct  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live coupon creation is not built: no coupon is published or applied by this script (CLAUDE.md §2A, D8)."
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "coupons"
RULES_PATH = REPO_ROOT / "scripts" / "config" / "automation_rules.json"
STAGING_ROOT = DEFAULT_STAGING_DIR
PAISA = Decimal("0.01")
HUNDRED = Decimal("100")
CHANNELS = ("STOREFRONT", "MARKETPLACE")


def load_floors() -> dict[str, Decimal]:
    floors = json.loads(RULES_PATH.read_text(encoding="utf-8"))["margin"]["floor_pct"]
    return {ch: Decimal(floors[ch]) for ch in CHANNELS}


def evaluate(coupon: dict, econ: dict | None, floors: dict[str, Decimal]) -> dict:
    code = coupon["coupon_code"].strip()
    sku = coupon["sku"].strip()
    channel = coupon["channel"].strip().upper()
    base = {"coupon_code": code, "sku": sku, "channel": channel, "stackable": coupon["stackable"].strip().upper() == "Y"}
    if channel not in floors:
        return {**base, "status": "INVALID_CHANNEL", "reason": f"channel must be one of {', '.join(CHANNELS)}"}
    try:
        discount = Decimal(coupon["discount_pct"].strip())
    except Exception:  # noqa: BLE001 - reported below
        discount = Decimal("-1")
    if not Decimal("0") < discount < HUNDRED:
        return {**base, "status": "INVALID_DISCOUNT", "reason": "discount_pct must be above 0 and below 100"}
    if econ is None:
        return {**base, "status": "UNKNOWN_SKU", "reason": "SKU not in the economics file"}
    if econ["campaign_deal_lock"].strip() == "1":
        return {**base, "status": "BLOCKED_DEAL_LOCK", "reason": "campaign deal lock is set; no coupon on this SKU (CLAUDE §2A.3)"}
    price = Decimal(econ["price_inc_gst"].strip())
    gst = Decimal(econ["gst_pct"].strip())
    fee = Decimal(econ["fee_pct"].strip())
    cost = Decimal(econ["variable_cost_inr"].strip())
    post = (price * (HUNDRED - discount) / HUNDRED).quantize(PAISA, rounding=ROUND_CEILING)
    margin = net_margin_pct(post, gst, fee, cost).quantize(PAISA, rounding=ROUND_HALF_UP)
    floor = floors[channel]
    floor_price = floor_price_inc_gst(cost, gst, fee, floor)
    result = {**base, "discount_pct": str(discount), "list_price_inc_gst": str(price), "post_discount_price_inc_gst": str(post),
              "post_discount_margin_pct": str(margin), "channel_floor_pct": str(floor),
              "lowest_allowed_price_inc_gst": str(floor_price)}
    if margin < floor:
        return {**result, "status": "BLOCKED_MARGIN_FLOOR",
                "reason": f"margin {margin}% is below the {channel} floor of {floor}% (CLAUDE §2A.4)"}
    return {**result, "status": STATUS, "reason": "passes deal lock and margin floor; needs promoter approval (D8)"}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Coupon and discount margin guard (dry-run; D8 PENDING).")
    parser.add_argument("--dry-run", action="store_true", help="Stage PENDING coupon proposals (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: no coupon is created or applied.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    floors = load_floors()
    econ = {r["sku"].strip(): r for r in read_csv(args.input_dir / "sku_economics.csv")}
    results = []
    for row in read_csv(args.input_dir / "coupons.csv"):
        try:
            results.append(evaluate(row, econ.get(row["sku"].strip()), floors))
        except (MarginError, ValueError, ArithmeticError, KeyError) as exc:
            results.append({"coupon_code": row["coupon_code"].strip(), "sku": row["sku"].strip(),
                            "status": "INVALID_ROW", "reason": type(exc).__name__})
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    digest = [f"COUPON {r['coupon_code']} on {r['sku']}: {r['status']}. {r['reason']}." for r in results]
    packet = {"packet": "coupon_margin_guard", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run",
              "live_effect": "none", "floors_pct": {k: str(v) for k, v in floors.items()},
              "warnings": ["No coupon is created or published. Each passing coupon needs promoter approval (D8).",
                           "The floor is the channel floor in automation_rules.json. Verify the price with the marketplace fee schedule."],
              "counts": dict(sorted(counts.items())), "coupons": results, "digest_lines": digest}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"coupon_guard_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "counts": packet["counts"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
