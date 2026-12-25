"""SKU-level true net contribution and cash-lock analyser (dry-run). Combines COGS, landed import duty, ad spend, forward
and RTO courier losses, marketplace commissions and storage fees per SKU, then places each SKU in one of four quadrants and
stages portfolio actions under D8.

Quadrants (margin axis: contribution % of net sales; velocity axis: days of stock):
  STAR              margin >= 15%  and days of stock <= 60   -> no action
  CASH_COW          margin >= 15%  and days of stock >  60   -> bundle proposal to move stock
  MARGIN_BLEEDER    margin <  15%  and days of stock <= 60   -> ad-cut proposal (and a COGS and price review)
  DEAD_CASH_TRAP    margin <  15%  and days of stock >  60   -> clearance proposal, checked against the margin floor

A clearance markdown is never proposed when it would break the MARKETPLACE floor (CLAUDE.md §2A.4). The check here is a
simplified one on net sales, which is an approximation. The exact floor check in margin_rules.py needs unit selling prices.

Dry-run only. No price, ad budget or listing is changed. --live exits 3 (CLAUDE.md §2A, D8).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live action is not built: prices, ad budgets and bundles are not changed by this script (CLAUDE.md §2A, D8)."
RULES_PATH = REPO_ROOT / "scripts" / "config" / "automation_rules.json"
ADV_RULES_PATH = REPO_ROOT / "scripts" / "config" / "advanced_scaling_rules.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "advanced" / "sku_pnl"
STAGING_ROOT = DEFAULT_STAGING_DIR
CENT = Decimal("0.01")
COST_FIELDS = ["cogs_inr", "landed_duty_inr", "ad_spend_inr", "forward_courier_inr", "rto_loss_inr",
               "marketplace_commission_inr", "storage_fee_inr"]


class ContributionError(RuntimeError):
    pass


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def load_rules() -> dict:
    margin_floor = Decimal(json.loads(RULES_PATH.read_text(encoding="utf-8"))["margin"]["floor_pct"]["MARKETPLACE"])
    adv = json.loads(ADV_RULES_PATH.read_text(encoding="utf-8"))["contribution"]
    return {"floor_pct": margin_floor, "margin_threshold": Decimal(adv["margin_threshold_pct"]),
            "velocity_days": int(adv["velocity_threshold_days"]), "clearance_pct": Decimal(adv["clearance_discount_pct"]),
            "ad_cut_pct": Decimal(adv["ad_cut_pct"])}


def classify(margin_pct: Decimal, days_of_stock: int, rules: dict) -> str:
    high_margin = margin_pct >= rules["margin_threshold"]
    high_velocity = days_of_stock <= rules["velocity_days"]
    if high_margin and high_velocity:
        return "STAR"
    if high_margin:
        return "CASH_COW"
    if high_velocity:
        return "MARGIN_BLEEDER"
    return "DEAD_CASH_TRAP"


def evaluate(row: dict, rules: dict) -> dict:
    sku = row["sku"].strip()
    sales = money(row["net_sales_inr"])
    if sales <= 0:
        raise ContributionError(f"{sku}: net_sales_inr must be above zero")
    costs = {f: money(row[f]) for f in COST_FIELDS}
    total_cost = sum(costs.values(), Decimal("0"))
    contribution = money(sales - total_cost)
    margin = (contribution / sales * 100).quantize(CENT, rounding=ROUND_HALF_UP)
    days = int(row["days_of_stock"])
    quadrant = classify(margin, days, rules)
    inventory = money(row["inventory_value_inr"])
    action = {"sku": sku, "quadrant": quadrant, "status": STATUS, "inventory_value_inr": str(inventory)}
    if quadrant == "CASH_COW":
        action |= {"type": "BUNDLE_TO_CLEAR", "cash_locked_inr": str(inventory),
                   "note": "pair with a STAR SKU; no price change proposed"}
    elif quadrant == "MARGIN_BLEEDER":
        cut = money(costs["ad_spend_inr"] * rules["ad_cut_pct"] / 100)
        post = (contribution + cut) / sales * 100
        action |= {"type": "AD_CUT", "ad_cut_inr": str(cut), "post_cut_margin_pct": str(post.quantize(CENT)),
                   "note": "still below zero after the cut: COGS and price review required" if post < 0 else
                           "review price and COGS against the margin floor"}
    elif quadrant == "DEAD_CASH_TRAP":
        markdown_sales = sales * (1 - rules["clearance_pct"] / 100)
        post = (markdown_sales - (total_cost - costs["ad_spend_inr"])) / markdown_sales * 100
        blocked = post < rules["floor_pct"]
        action |= {"type": "LIQUIDATION", "clearance_discount_pct": str(rules["clearance_pct"]),
                   "post_markdown_margin_pct": str(post.quantize(CENT)), "cash_locked_inr": str(inventory),
                   "status": "BLOCKED_MARGIN_FLOOR" if blocked else STATUS,
                   "note": "markdown would break the MARKETPLACE floor; owner decision needed" if blocked else
                           "clearance proposal within floor (simplified check)"}
    return {"sku": sku, "net_sales_inr": str(sales), "total_cost_inr": str(money(total_cost)),
            "contribution_inr": str(contribution), "contribution_margin_pct": str(margin), "days_of_stock": days,
            "quadrant": quadrant, "action": action if quadrant != "STAR" else None}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SKU contribution matrix and portfolio actions (dry-run; D8 PENDING).")
    parser.add_argument("--dry-run", action="store_true", help="Stage PENDING actions (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: nothing is changed by this script.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    rules = load_rules()
    rows = [evaluate(r, rules) for r in read_csv(args.input_dir / "sku_pnl_30d.csv")]
    actions = [r["action"] for r in rows if r["action"]]
    quadrants = {q: [r["sku"] for r in rows if r["quadrant"] == q] for q in ("STAR", "CASH_COW", "MARGIN_BLEEDER", "DEAD_CASH_TRAP")}
    trap_cash = sum((Decimal(r["cash_locked_inr"]) for r in actions if r.get("type") == "LIQUIDATION"), Decimal("0"))
    cow_cash = sum((Decimal(r["cash_locked_inr"]) for r in actions if r.get("type") == "BUNDLE_TO_CLEAR"), Decimal("0"))
    star = max(rows, key=lambda r: Decimal(r["contribution_inr"]))
    bleeder = min(rows, key=lambda r: Decimal(r["contribution_inr"]))
    digest = [f"STAR: {star['sku']} contributes INR {star['contribution_inr']} ({star['contribution_margin_pct']}%).",
              f"MARGIN_BLEEDER: {bleeder['sku']} loses INR {-Decimal(bleeder['contribution_inr']):.2f} in 30 days.",
              f"CASH LOCKED: INR {money(trap_cash)} in DEAD_CASH_TRAP, INR {money(cow_cash)} in CASH_COW."]
    packet = {"packet": "sku_portfolio_actions", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run",
              "live_effect": "none", "quadrants": quadrants,
              "warnings": ["No price, ad budget or bundle is changed. Each action needs promoter approval under D8.",
                           "Clearance floor check is simplified. The exact check runs in margin_rules.py."],
              "matrix": rows, "actions": actions, "digest_lines": digest}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"sku_portfolio_actions_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "quadrants": {k: len(v) for k, v in quadrants.items()}}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
