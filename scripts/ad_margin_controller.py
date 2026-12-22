"""Dynamic margin, ad throttle and buy-box repricer (build spec §6).

Every output is a PENDING proposal. The script never changes a live campaign, bid, budget or price, and in
dry-run it changes nothing at all (D8).

Ad throttle (per SKU)
- PAUSE         stock cover below stock_cover_pause_days (7). This wins over every other ad decision.
- REDUCE_BID    post-ad net margin below the channel floor (25% marketplace, 28% storefront).
- SCALE_BUDGET  stock cover above stock_cover_scale_days (21) AND post-ad margin at least 30%. Budget +15%.
- HOLD          otherwise.
Post-ad margin = pre-ad net contribution margin - TACoS%. TACoS% = ad spend / total sales x 100. This is an
approximation, because TACoS is measured on total sales and the margin on net revenue. CA and the owner
should confirm the convention.

Buy-box repricer (per SKU)
- Locked when campaign_deal_lock == 1. No price change is ever proposed while the lock is set.
- The floor price is the lowest price incl. GST that keeps net margin at or above the channel floor.
- Target = competitor buy-box price - nudge (INR 1.00). It is proposed only when target is strictly above the floor.
  If the competitor price is at or below the floor, there is no action, and the price is never pushed below it.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from approval_store import safe_name, stage_pending
from common import DEFAULT_STAGING_DIR, REPO_ROOT, TWO_PLACES, load_env, now_ist
from config_util import load_automation_rules
from margin_rules import MarginError, dec, floor_price_inc_gst, net_margin_pct

FIXTURE = REPO_ROOT / "scripts" / "tests" / "fixtures" / "ad_sku_metrics_sample.csv"
COLUMNS = ["sku_code", "channel_type", "stock_cover_days", "ad_spend_inr", "total_sales_inr", "price_inc_gst",
           "unit_variable_cost_inr", "fee_pct", "gst_pct", "competitor_buybox_price", "campaign_deal_lock",
           "current_bid_inr", "ad_budget_inr", "mrp_inr"]
EXIT_REFUSED = 3
HUNDRED = Decimal(100)


class AdError(RuntimeError):
    pass


def read_metrics(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise AdError(f"{path.name} is missing columns: {missing}")
        return [dict(r) for r in reader if (r.get("sku_code") or "").strip()]


def money(value: Decimal) -> str:
    return str(value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP))


def evaluate_sku(row: dict, rules: dict) -> dict:
    sku = row["sku_code"].strip()
    channel = row["channel_type"].strip().upper()
    if channel not in rules["margin"]["floor_pct"]:
        return {"sku_code": sku, "status": "REFUSED", "reason": f"unknown channel_type {channel}"}
    floor = dec(rules["margin"]["floor_pct"][channel], "floor_pct")
    price = dec(row["price_inc_gst"], "price_inc_gst")
    cost = dec(row["unit_variable_cost_inr"], "unit_variable_cost_inr")
    fee = dec(row["fee_pct"], "fee_pct")
    gst = dec(row["gst_pct"], "gst_pct")
    cover = dec(row["stock_cover_days"], "stock_cover_days")
    spend = dec(row["ad_spend_inr"], "ad_spend_inr")
    sales = dec(row["total_sales_inr"], "total_sales_inr")
    if sales <= 0:
        return {"sku_code": sku, "status": "REFUSED", "reason": "total_sales_inr must be above zero for TACoS"}
    pre_ad = net_margin_pct(price, gst, fee, cost)
    tacos = spend / sales * HUNDRED
    post_ad = pre_ad - tacos
    ad_action, ad_reason = "HOLD", "within limits"
    if cover < dec(rules["ads"]["stock_cover_pause_days"], "pause days"):
        ad_action, ad_reason = "PAUSE", f"stock cover {cover} days is below {rules['ads']['stock_cover_pause_days']}"
    elif post_ad < floor:
        ad_action, ad_reason = "REDUCE_BID", f"post-ad margin {post_ad.quantize(TWO_PLACES)}% is below the {floor}% floor"
    elif cover > dec(rules["ads"]["stock_cover_scale_days"], "scale days") and post_ad >= dec(rules["margin"]["scale_min_post_ad_margin_pct"], "scale margin"):
        ad_action, ad_reason = "SCALE_BUDGET", "stock cover is high and post-ad margin clears 30%"
    proposals = []
    if ad_action == "PAUSE":
        proposals.append({"action": "PAUSE", "current": None, "proposed": None, "reason": ad_reason})
    elif ad_action == "REDUCE_BID":
        bid = dec(row["current_bid_inr"], "current_bid_inr")
        cut = dec(rules["ads"]["reduce_bid_pct"], "reduce_bid_pct") / HUNDRED
        proposals.append({"action": "REDUCE_BID", "current": money(bid), "proposed": money(bid * (1 - cut)), "reason": ad_reason})
    elif ad_action == "SCALE_BUDGET":
        budget = dec(row["ad_budget_inr"], "ad_budget_inr")
        up = dec(rules["ads"]["scale_budget_pct"], "scale pct") / HUNDRED
        proposals.append({"action": "SCALE_BUDGET (+15%)", "current": money(budget), "proposed": money(budget * (1 + up)), "reason": ad_reason})
    bb = evaluate_buybox(row, rules, floor)
    if bb:
        proposals.append(bb)
    return {"sku_code": sku, "channel_type": channel, "status": "EVALUATED", "pre_ad_margin_pct": str(pre_ad.quantize(TWO_PLACES)),
            "tacos_pct": str(tacos.quantize(TWO_PLACES)), "post_ad_margin_pct": str(post_ad.quantize(TWO_PLACES)),
            "floor_pct": str(floor), "stock_cover_days": str(cover), "ad_decision": ad_action, "proposals": proposals,
            "pricing": {"price_inc_gst": str(price), "unit_variable_cost_inr": str(cost), "fee_pct": str(fee),
                        "gst_pct": str(gst), "mrp_inr": str(dec(row["mrp_inr"], "mrp_inr")),
                        "campaign_deal_lock": str(row["campaign_deal_lock"]).strip()}}


def evaluate_buybox(row: dict, rules: dict, floor_pct: Decimal) -> dict | None:
    sku = row["sku_code"].strip()
    if str(row["campaign_deal_lock"]).strip() == "1":
        return {"action": "LOCKED", "current": None, "proposed": None, "reason": "campaign deal lock is set; no price change"}
    price = dec(row["price_inc_gst"], "price_inc_gst")
    cost = dec(row["unit_variable_cost_inr"], "unit_variable_cost_inr")
    fee = dec(row["fee_pct"], "fee_pct")
    gst = dec(row["gst_pct"], "gst_pct")
    competitor = dec(row["competitor_buybox_price"], "competitor_buybox_price")
    floor_price = floor_price_inc_gst(cost, gst, fee, floor_pct)
    mrp = dec(row["mrp_inr"], "mrp_inr")
    target = (competitor - dec(rules["buybox"]["nudge_inr"], "nudge")).quantize(TWO_PLACES)
    capped = min(target, mrp)  # upward nudges never exceed MRP
    if capped <= floor_price:
        return {"action": "NO_ACTION", "current": money(price), "proposed": None,
                "reason": f"competitor {competitor} leaves no room above the floor price {floor_price} (MRP {mrp})"}
    if capped == price:
        return None
    note = f"; capped at MRP {mrp}" if capped < target else ""
    return {"action": "BUYBOX_NUDGE", "current": money(price), "proposed": money(capped),
            "reason": f"match competitor less nudge{note}; floor price {floor_price} is respected"}


def run_controller(rows: list[dict], rules: dict, staging_dir: Path, stamp: str, dry_run: bool) -> dict:
    results = [evaluate_sku(r, rules) for r in rows]
    diff = []
    for r in results:
        for p in r.get("proposals", []):
            diff.append({"sku_code": r["sku_code"], "action": p["action"], "current": p["current"] or "",
                         "proposed": p["proposed"] or "", "reason": p["reason"]})
    staged = stage_pending(staging_dir, f"ad_margin_proposals_{stamp}.json", "ad_margin_proposals",
                           {"results": results, "dry_run": dry_run, "ca_verified": False})
    diff_path = staging_dir / safe_name(f"ad_margin_diff_{stamp}.csv", "diff")
    staging_dir.mkdir(parents=True, exist_ok=True)
    with diff_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["sku_code", "action", "current", "proposed", "reason"])
        writer.writeheader()
        writer.writerows(diff)
    return {"status": "PENDING", "dry_run": dry_run, "skus": len(results), "results": results,
            "proposal_count": len(diff), "files": [str(staged), str(diff_path)]}


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Ad throttle, stock guard and buy-box repricer (PENDING proposals only).")
    parser.add_argument("--input", type=Path, default=FIXTURE)
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--stamp", default=now_ist().strftime("%Y%m%d"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        rules = load_automation_rules(args.rules)
        result = run_controller(read_metrics(args.input), rules, args.staging_dir, args.stamp, args.dry_run)
    except (AdError, MarginError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
