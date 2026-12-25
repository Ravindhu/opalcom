"""Marketplace fee drift alert (FR-16, M3). Dry-run only.

Compares the fee each marketplace actually deducted in its settlement with the fee the verified rate card predicts for the
same order. Alerts when the variance is above 1.5% (config: rate_drift.alert_pct).

Expected fee (ex-GST) = order value × commission % (default category) + closing fee + fixed fee + collection fee
                        + the shipping slab for the order's weight.
Expected fee (incl. GST) = expected × (1 + fee_gst_pct / 100), rounded to the paisa.
Variance % = (deducted − expected) ÷ expected × 100.

Gate: a rate card is used only when verified is true. An unverified card (the placeholders in data/rate_cards) gives
BLOCKED_UNVERIFIED_RATE_CARD for its channel. No alert is raised from placeholder rates.
Also blocked: no shipping slab covers the weight (NO_SLAB_FOR_WEIGHT), and a channel with no rate card file.

Structural model only. The real marketplace fee rules have more terms (category slabs, return fees, storage). The CA and
owner must confirm the model before alerts are acted on. --live exits 3 (CLAUDE.md §2A, D8).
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
LIVE_REFUSAL = "live fee disputes and marketplace claims are not built: this script stages drift alerts only (CLAUDE.md §2A, D8)."
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "rate_drift"
RATE_CARD_DIR = REPO_ROOT / "data" / "rate_cards"
RULES_PATH = REPO_ROOT / "scripts" / "config" / "automation_rules.json"
STAGING_ROOT = DEFAULT_STAGING_DIR
CENT = Decimal("0.01")
HUNDRED = Decimal("100")


def alert_threshold() -> Decimal:
    rules = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    return Decimal(str(rules.get("rate_drift", {}).get("alert_pct", "1.5")))


def load_card(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def expected_fee(card: dict, order_value: Decimal, weight: Decimal) -> Decimal | None:
    """Expected fee incl. GST, or None when no shipping slab covers the weight."""
    slab = next((s for s in sorted(card["shipping_slabs"], key=lambda s: Decimal(str(s["up_to_kg"])))
                 if weight <= Decimal(str(s["up_to_kg"]))), None)
    if slab is None:
        return None
    commission = Decimal(str(card["commission_pct_by_category"].get("default", 0)))
    ex_gst = (order_value * commission / HUNDRED + Decimal(str(card["closing_fee_inr"])) +
              Decimal(str(card["fixed_fee_inr"])) + Decimal(str(card["collection_fee_inr"])) + Decimal(str(slab["inr"])))
    return (ex_gst * (1 + Decimal(str(card["fee_gst_pct"])) / HUNDRED)).quantize(CENT, rounding=ROUND_HALF_UP)


def analyse(lines: list[dict], cards: dict[str, dict | None], threshold: Decimal) -> dict:
    card_status = {}
    for channel, card in cards.items():
        if card is None:
            card_status[channel] = "BLOCKED_NO_RATE_CARD"
        elif card.get("verified") is not True:
            card_status[channel] = "BLOCKED_UNVERIFIED_RATE_CARD"
        else:
            card_status[channel] = "OK"
    results = []
    for line in lines:
        channel = line["channel"].strip().lower()
        base = {"channel": channel, "order_id": line["order_id"].strip(), "sku": line["sku"].strip()}
        if card_status.get(channel) != "OK":
            results.append({**base, "status": card_status.get(channel, "BLOCKED_NO_RATE_CARD"), "variance_pct": None})
            continue
        value = Decimal(line["order_value_inr"].strip())
        weight = Decimal(line["weight_kg"].strip())
        deducted = Decimal(line["fee_deducted_inr"].strip()).quantize(CENT, rounding=ROUND_HALF_UP)
        expected = expected_fee(cards[channel], value, weight)
        if expected is None or expected == 0:
            results.append({**base, "status": "NO_SLAB_FOR_WEIGHT", "variance_pct": None})
            continue
        variance = ((deducted - expected) / expected * HUNDRED).quantize(CENT, rounding=ROUND_HALF_UP)
        if abs(variance) > threshold:
            direction = "OVERCHARGED" if variance > 0 else "UNDERCHARGED"
            status = f"DRIFT_ALERT_{direction}"
        else:
            status = "WITHIN_TOLERANCE"
        results.append({**base, "status": status, "expected_fee_inr": str(expected), "deducted_fee_inr": str(deducted),
                        "variance_pct": str(variance)})
    return {"card_status": card_status, "lines": results}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Marketplace fee drift alerts vs rate cards (dry-run; D8 PENDING).")
    parser.add_argument("--dry-run", action="store_true", help="Stage drift results (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: no dispute or claim is filed.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR, help="Folder with settlement_fee_lines.csv.")
    parser.add_argument("--rate-card-dir", type=Path, default=RATE_CARD_DIR)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    lines = read_csv(args.input_dir / "settlement_fee_lines.csv")
    channels = sorted({r["channel"].strip().lower() for r in lines})
    cards = {ch: load_card(args.rate_card_dir / f"{ch}_fees.json") for ch in channels}
    result = analyse(lines, cards, alert_threshold())
    alerts = [r for r in result["lines"] if r["status"].startswith("DRIFT_ALERT")]
    digest = [f"FEE DRIFT {r['channel']} {r['order_id']}: {r['status']} {r['variance_pct']}% "
              f"(expected INR {r['expected_fee_inr']}, deducted INR {r['deducted_fee_inr']})." for r in alerts]
    blocked = sorted({ch for ch, s in result["card_status"].items() if s != "OK"})
    if blocked:
        digest.append(f"RATE CARDS NOT USED: {', '.join(blocked)} (unverified or missing). No drift alert raised for them.")
    packet = {"packet": "rate_card_drift", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run",
              "live_effect": "none", "alert_pct": str(alert_threshold()), "card_status": result["card_status"],
              "warnings": ["Structural fee model only (commission, fixed, closing, collection and shipping slab).",
                           "Verify each rate card against the seller fee schedule before acting on an alert (D9 for tax)."],
              "alert_count": len(alerts), "lines": result["lines"], "digest_lines": digest}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"rate_drift_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "alerts": len(alerts), "card_status": result["card_status"]},
                     indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
