"""Inventory reorder-point and China lead-time forecaster (dry-run). Calculates weighted daily sales velocity per SKU over
30/60/90-day windows, compares days of cover against supplier lead time and a safety buffer, and stages a reorder PO
proposal under D8.

STRUCTURAL TEMPLATE. Weights, buffers and lead times are planning defaults pending owner review (config/inventory_rules.json).
Dry-run only. No purchase order is placed, sent or saved to ERPNext. --live exits 3 (CLAUDE.md §2A, D8).

Status bands (days of cover = (available + open in-transit PO qty) / weighted daily velocity):
  CRITICAL  cover < lead_time_days
  WARNING   cover < lead_time_days + 15
  OK        otherwise, or zero demand (no cover limit)
Only CRITICAL and WARNING SKUs with a positive order quantity enter the PENDING PO packet.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live mode is not built: purchase orders are not placed by this script (CLAUDE.md §2A, D8)."
RULES_PATH = REPO_ROOT / "scripts" / "config" / "inventory_rules.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "growth_ops" / "inventory"
STAGING_ROOT = DEFAULT_STAGING_DIR
Q2 = Decimal("0.01")


class ForecastError(RuntimeError):
    pass


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(Q2, rounding=ROUND_HALF_UP)


def load_rules(path: Path = RULES_PATH) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8"))
    if rules.get("status") != STATUS:
        raise ForecastError("rules status must be PENDING")
    return rules


def window_velocity(sales: list[dict], sku: str, as_of: date, days: int) -> Decimal:
    first = as_of - timedelta(days=days - 1)
    total = sum(Decimal(r["qty"]) for r in sales
                if r["sku"] == sku and first <= date.fromisoformat(r["date"]) <= as_of)
    return Decimal(total) / Decimal(days)


def weighted_velocity(sales: list[dict], sku: str, as_of: date, rules: dict) -> tuple[Decimal, dict]:
    parts, total = {}, Decimal("0")
    for days_s, weight_s in rules["velocity_windows_days"].items():
        days = int(days_s)
        v = window_velocity(sales, sku, as_of, days)
        parts[days_s] = str(v.quantize(Decimal("0.0001")))
        total += Decimal(weight_s) * v
    return total, parts


def classify(cover_days: Decimal | None, lead_time: int, band: int) -> str:
    if cover_days is None:
        return "OK"
    if cover_days < lead_time:
        return "CRITICAL"
    if cover_days < lead_time + band:
        return "WARNING"
    return "OK"


def order_quantity(velocity: Decimal, on_hand: int, in_transit: int, lead_time: int, rules: dict, moq: int) -> int:
    target_days = lead_time + rules["safety_buffer_days"] + rules["order_cycle_days"]
    need = velocity * Decimal(target_days) - Decimal(on_hand + in_transit)
    if need <= 0:
        return 0
    units = math.ceil(need)
    return math.ceil(units / moq) * moq if moq > 0 else units


def analyse(master: list[dict], sales: list[dict], stock: list[dict], pos: list[dict], as_of: date, rules: dict) -> dict:
    on_hand = {r["sku"]: int(r["available_qty"]) for r in stock}
    in_transit: dict[str, int] = {}
    for po in pos:
        if po.get("status") in ("OPEN", "IN_TRANSIT"):
            in_transit[po["sku"]] = in_transit.get(po["sku"], 0) + int(po["qty"])
    lines, digest = [], []
    band = rules["warning_band_days"]
    for m in master:
        sku = m["sku"]
        lead = int(m["lead_time_days"])
        velocity, windows = weighted_velocity(sales, sku, as_of, rules)
        cover_stock = on_hand.get(sku, 0) + in_transit.get(sku, 0)
        cover = None if velocity <= 0 else (Decimal(cover_stock) / velocity).quantize(Decimal("0.1"))
        status = classify(cover, lead, band)
        qty = 0
        if status in ("CRITICAL", "WARNING"):
            qty = order_quantity(velocity, on_hand.get(sku, 0), in_transit.get(sku, 0), lead, rules, int(m["moq"]))
        value = money(Decimal(qty) * Decimal(m["unit_cost_inr"]))
        line = {"sku": sku, "product_name": m["product_name"], "source": m["source"], "supplier": m["supplier"],
                "lead_time_days": lead, "velocity_per_day": str(velocity.quantize(Decimal("0.0001"))),
                "velocity_windows": windows, "on_hand": on_hand.get(sku, 0), "in_transit": in_transit.get(sku, 0),
                "cover_days": None if cover is None else str(cover), "status": status, "order_qty": qty,
                "unit_cost_inr": str(money(m["unit_cost_inr"])), "order_value_inr": str(value)}
        lines.append(line)
        if status in ("CRITICAL", "WARNING") and qty > 0:
            digest.append(f"{status} {sku} ({m['product_name']}): {cover} days cover vs {lead}-day lead time. "
                          f"Stage PO for {qty} units (INR {value}).")
    po_lines = [l for l in lines if l["order_qty"] > 0]
    total = money(sum(Decimal(l["order_value_inr"]) for l in po_lines))
    return {"lines": lines, "po_lines": po_lines, "total_order_value_inr": str(total), "digest_lines": digest}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inventory ROP and lead-time forecaster (dry-run; D8 PO proposal).")
    parser.add_argument("--dry-run", action="store_true", help="Calculate and stage PENDING proposals (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: purchase orders are not placed by this script.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--as-of", default=None, help="YYYY-MM-DD; default today (IST).")
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    rules = load_rules()
    d = args.input_dir
    result = analyse(read_csv(d / "sku_master.csv"), read_csv(d / "sales_daily.csv"), read_csv(d / "stock.csv"),
                     read_csv(d / "open_pos.csv"), as_of, rules)
    packet = {"packet": "po_reorder", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run", "live_effect": "none",
              "warnings": ["No purchase order is placed. Proposals only; the promoter approves under D8.",
                           *rules["unverified_items"]],
              "total_order_value_inr": result["total_order_value_inr"], "po_lines": result["po_lines"],
              "digest_lines": result["digest_lines"], "lines": result["lines"]}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"po_reorder_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "po_lines": len(result["po_lines"]),
                      "total_order_value_inr": result["total_order_value_inr"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
