"""Competitor and marketplace Buy-Box intelligence (dry-run). Reads competitor price, stock, review velocity and Buy-Box
share per SKU and channel, and emits repricing signals. Signals are staged as PENDING under D8.

Signals (checked in order):
  LOCKED                 campaign_deal_lock == 1 in SKU economics. No price change (CLAUDE.md §2A.3).
  MARGIN_CAPTURE_HIKE    competitor is out of stock. Propose +5% over our price, capped at MRP. Net margin is checked.
  BUYBOX_DEFENSE_DROP    competitor is in stock, cheaper than us, and our Buy-Box share is under 50%. Propose the competitor
                         price less the configured nudge, clamped strictly above the SKU floor price (margin_rules.py).
                         If no price above the floor undercuts the competitor, the signal says so.
  NO_SIGNAL              otherwise.

The floor is the MARKETPLACE margin floor in config/automation_rules.json (margin.floor_pct). Review velocity is recorded
as context. It does not change a decision. The existing ad_margin_controller.py still produces its own nudge proposals;
this script stages separate intelligence signals and does not replace them.

Dry-run only. No marketplace listing is changed. --live exits 3 (CLAUDE.md §2A, D8).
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
from margin_rules import floor_price_inc_gst, net_margin_pct  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live repricing is not built: marketplace listings are not changed by this script (CLAUDE.md §2A, D8)."
RULES_PATH = REPO_ROOT / "scripts" / "config" / "automation_rules.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "advanced" / "buybox"
STAGING_ROOT = DEFAULT_STAGING_DIR
CENT = Decimal("0.01")
HIKE_PCT = Decimal("5")
DEFENSE_SHARE_PCT = Decimal("50")


class BuyBoxError(RuntimeError):
    pass


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def load_rules(path: Path = RULES_PATH) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8"))
    floor = Decimal(rules["margin"]["floor_pct"]["MARKETPLACE"])
    if floor != Decimal("25.0"):
        raise BuyBoxError(f"MARKETPLACE floor in config is {floor}, expected 25.0; stop and confirm with the owner")
    return {"floor_pct": floor, "nudge": money(rules["buybox"]["nudge_inr"])}


def evaluate(row: dict, econ: dict, rules: dict) -> dict:
    sku, channel = row["sku"].strip(), row["channel"].strip()
    base = {"sku": sku, "channel": channel, "competitor_reviews_30d": int(row["competitor_reviews_30d"])}
    if econ["campaign_deal_lock"].strip() == "1":
        return {**base, "signal": "LOCKED", "current_price": None, "proposed_price": None,
                "reason": "campaign deal lock is set; no price change"}
    price = money(row["our_price_inc_gst"])
    mrp = money(row["mrp_inr"])
    cost = Decimal(econ["unit_variable_cost_inr"])
    fee, gst = Decimal(econ["fee_pct"]), Decimal(econ["gst_pct"])
    floor_pct = rules["floor_pct"]
    floor_price = floor_price_inc_gst(cost, gst, fee, floor_pct)
    strictly_above = money(floor_price + CENT)
    base.update({"current_price": str(price), "floor_price": str(floor_price), "floor_pct": str(floor_pct)})

    if row["competitor_in_stock"].strip().upper() == "N":
        proposed = min(mrp, money(price * (1 + HIKE_PCT / 100)))
        if proposed <= price:
            return {**base, "signal": "NO_SIGNAL", "proposed_price": None, "reason": "already at MRP"}
        margin = net_margin_pct(proposed, gst, fee, cost)
        return {**base, "signal": "MARGIN_CAPTURE_HIKE", "proposed_price": str(proposed),
                "net_margin_pct_after": str(margin.quantize(CENT)),
                "reason": "competitor out of stock; capped at MRP"}

    competitor = money(row["competitor_price_inc_gst"])
    share = Decimal(row["our_buybox_share_pct"])
    if competitor < price and share < DEFENSE_SHARE_PCT:
        target = money(competitor - rules["nudge"])
        clamped = max(target, strictly_above)
        if clamped >= price:
            return {**base, "signal": "NO_SIGNAL", "proposed_price": None,
                    "reason": f"floor {floor_price} leaves no room below our price {price}"}
        margin = net_margin_pct(clamped, gst, fee, cost)
        note = "" if clamped == target else f"; clamped above floor {floor_price} (may not win the Buy-Box)"
        return {**base, "signal": "BUYBOX_DEFENSE_DROP", "proposed_price": str(clamped),
                "net_margin_pct_after": str(margin.quantize(CENT)),
                "reason": f"competitor {competitor} in stock; our Buy-Box share {share}%{note}"}
    return {**base, "signal": "NO_SIGNAL", "proposed_price": None, "reason": "no repricing trigger"}


def analyse(snapshot: list[dict], economics: dict[str, dict], rules: dict) -> list[dict]:
    out = []
    for row in snapshot:
        econ = economics.get(row["sku"].strip())
        if econ is None:
            out.append({"sku": row["sku"], "channel": row["channel"], "signal": "REJECTED",
                        "reason": "no SKU economics row"})
            continue
        out.append(evaluate(row, econ, rules))
    return out


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Buy-Box repricing signals (dry-run; D8 PENDING).")
    parser.add_argument("--dry-run", action="store_true", help="Stage PENDING signals (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: no marketplace price changes.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    rules = load_rules()
    economics = {r["sku"].strip(): r for r in read_csv(args.input_dir / "sku_economics.csv")}
    results = analyse(read_csv(args.input_dir / "competitor_snapshot.csv"), economics, rules)
    signals = [r for r in results if r["signal"] in ("MARGIN_CAPTURE_HIKE", "BUYBOX_DEFENSE_DROP")]
    counts = {s: sum(1 for r in results if r["signal"] == s) for s in sorted({r["signal"] for r in results})}
    digest = [f"{r['signal']} {r['sku']} on {r['channel']}: {r['current_price']} -> {r['proposed_price']}. {r['reason']}."
              for r in signals]
    packet = {"packet": "buybox_reprice", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run", "live_effect": "none",
              "floor_source": "config/automation_rules.json margin.floor_pct.MARKETPLACE",
              "warnings": ["No listing is changed. Each signal needs promoter approval under D8.",
                           "ad_margin_controller.py produces separate nudge proposals; reconcile before approving."],
              "counts": counts, "signals": signals, "all_results": results, "digest_lines": digest}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"buybox_reprice_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "counts": counts}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
