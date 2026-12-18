"""Pre-sourcing margin and fee simulator for candidate SKUs (product-scout playbook).

Reads candidate CSVs, simulates net contribution per channel (Amazon India, Flipkart, Meesho, Own Storefront),
applies the decision rules, and writes one PENDING evaluation report to
data/staging_approvals/product_scout_<YYYYMMDD>.json. Nothing is listed, priced or purchased from this script.

Usage:
  python3 scripts/margin_simulator.py --dry-run [--input PATH ...] [--date YYYYMMDD]
  --input defaults to data/imports/candidates/ (every *.csv in the folder).

Economics per channel (all money in INR, Decimal):
  output GST     = price x gst / (100 + gst)          (price is GST-inclusive)
  net revenue    = price - output GST
  commission     = price x commission_pct(category)
  fixed fees     = closing + fixed + collection
  fee GST        = (commission + fixed fees) x fee_gst_pct
  gateway        = price x gateway_pct x (1 + gateway_gst_pct)     (Own Storefront only)
  shipping       = slab for chargeable weight
  return loss    = shipping + return_penalty
  RTO loss       = (rto / (1 - rto)) x return loss                 (rto as a fraction)
  landed cost    = supplier landed cost + packaging BOM
  net contrib    = net revenue - all of the above
  margin %       = net contribution / net revenue x 100

Blended margin = sum of channel net contributions / sum of channel net revenues (each channel weighted equally).
Decision: AUTO_REJECT if blended < blended_min_margin_pct, or if Own Storefront < own_storefront_min_margin_pct.
Compliance flags (BIS, FSSAI, LMPC) are screens for review, not rejections.

Rate cards with "verified": false produce a warning on every run. All results carry rate_cards_verified.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from common import DEFAULT_STAGING_DIR, REPO_ROOT, TWO_PLACES, load_env, now_ist, payload_hash

RATE_CARD_DIR = REPO_ROOT / "data" / "rate_cards"
CONFIG_PATH = REPO_ROOT / "scripts" / "config" / "product_scout.json"
DEFAULT_INPUT_DIR = REPO_ROOT / "data" / "imports" / "candidates"
CHANNELS = ["amazon_in", "flipkart", "meesho", "own_storefront"]
RATE_CARD_FILES = {"amazon_in": "amazon_fees.json", "flipkart": "flipkart_fees.json", "meesho": "meesho_fees.json"}
REQUIRED_COLUMNS = [
    "candidate_id", "product_name", "category", "hsn_code", "gst_pct", "supplier_landed_cost_inr", "packaging_bom_inr",
    "dead_weight_g", "length_cm", "width_cm", "height_cm", "target_selling_price_inr", "expected_rto_pct",
    "competitor_avg_reviews", "estimated_monthly_units",
]
VOLUMETRIC_DIVISOR = Decimal("5000")
EXIT_REFUSED = 3


class SimulatorError(RuntimeError):
    pass


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(TWO_PLACES)


def num(row: dict, field: str) -> Decimal:
    try:
        value = Decimal(str(row[field]).strip())
    except (InvalidOperation, KeyError):
        raise SimulatorError(f"candidate {row.get('candidate_id', '?')}: {field} is missing or not a number") from None
    if value < 0:
        raise SimulatorError(f"candidate {row.get('candidate_id', '?')}: {field} must not be negative")
    return value


def parse_candidate(row: dict) -> dict:
    missing = [c for c in REQUIRED_COLUMNS if c not in row]
    if missing:
        raise SimulatorError(f"candidate CSV is missing columns: {missing}")
    rto = num(row, "expected_rto_pct")
    if rto >= 100:
        raise SimulatorError(f"candidate {row['candidate_id']}: expected_rto_pct must be below 100")
    return {
        "candidate_id": row["candidate_id"].strip(),
        "product_name": row["product_name"].strip(),
        "category": row["category"].strip(),
        "gst": num(row, "gst_pct"),
        "landed": num(row, "supplier_landed_cost_inr"),
        "bom": num(row, "packaging_bom_inr"),
        "dead_kg": num(row, "dead_weight_g") / Decimal(1000),
        "vol_kg": num(row, "length_cm") * num(row, "width_cm") * num(row, "height_cm") / VOLUMETRIC_DIVISOR,
        "target": num(row, "target_selling_price_inr"),
        "rto_pct": rto,
        "units": num(row, "estimated_monthly_units"),
    }


def chargeable(cand: dict) -> tuple[Decimal, str]:
    if cand["vol_kg"] > cand["dead_kg"]:
        return cand["vol_kg"], "volumetric"
    return cand["dead_kg"], "dead_weight"


def shipping_for(kg: Decimal, slabs: list[dict]) -> Decimal:
    for slab in sorted(slabs, key=lambda s: Decimal(str(s["up_to_kg"]))):
        if kg <= Decimal(str(slab["up_to_kg"])):
            return money(slab["inr"])
    raise SimulatorError(f"chargeable weight {kg} kg is above the largest shipping slab")


def commission_pct(rc: dict, category: str) -> Decimal:
    table = {k.lower(): Decimal(str(v)) for k, v in rc.get("commission_pct_by_category", {"default": 0}).items()}
    return table.get(category.lower(), table.get("default", Decimal(0)))


def channel_economics(cand: dict, channel: str, rc: dict) -> dict:
    price = cand["target"]
    gst = cand["gst"]
    output_gst = money(price * gst / (100 + gst))
    net_revenue = money(price - output_gst)
    kg, basis = chargeable(cand)
    shipping = shipping_for(kg, rc["shipping_slabs"])
    commission = money(price * commission_pct(rc, cand["category"]) / 100)
    fixed = money(Decimal(str(rc.get("closing_fee_inr", 0))) + Decimal(str(rc.get("fixed_fee_inr", 0)))
                  + Decimal(str(rc.get("collection_fee_inr", 0))))
    fee_gst = money((commission + fixed) * Decimal(str(rc.get("fee_gst_pct", 18))) / 100)
    gateway = money(price * Decimal(str(rc.get("gateway_pct", 0))) / 100
                    * (1 + Decimal(str(rc.get("gateway_gst_pct", 0))) / 100))
    return_loss = shipping + Decimal(str(rc.get("return_penalty_inr", 0)))
    rto_frac = cand["rto_pct"] / 100
    rto_loss = money(rto_frac / (1 - rto_frac) * return_loss)
    landed = money(cand["landed"] + cand["bom"])
    total_costs = commission + fixed + fee_gst + gateway + shipping + rto_loss + landed
    net = money(net_revenue - total_costs)
    margin = money(net / net_revenue * 100) if net_revenue > 0 else Decimal("0.00")
    return {
        "channel": channel, "chargeable_kg": str(kg.quantize(Decimal("0.001"))), "weight_basis": basis,
        "price_inclusive_gst_inr": money(price), "output_gst_inr": output_gst, "net_revenue_inr": net_revenue,
        "commission_inr": commission, "fixed_fees_inr": fixed, "fee_gst_inr": fee_gst, "gateway_inr": gateway,
        "shipping_inr": shipping, "rto_loss_inr": rto_loss, "landed_cost_inr": landed,
        "net_contribution_inr": net, "margin_pct": margin,
    }


def compliance_flags(cand: dict, keywords: dict) -> list[dict]:
    text = f"{cand['product_name']} {cand['category']}".lower()
    flags = []
    for regime, words in keywords.items():
        for word in words:
            if word.lower() in text:
                flags.append({"regime": regime, "matched_keyword": word})
                break
    return flags


def evaluate(cand: dict, rate_cards: dict, config: dict) -> dict:
    channels = {ch: channel_economics(cand, ch, rate_cards[ch]) for ch in CHANNELS}
    total_net = sum((c["net_contribution_inr"] for c in channels.values()), Decimal(0))
    total_rev = sum((c["net_revenue_inr"] for c in channels.values()), Decimal(0))
    blended_margin = money(total_net / total_rev * 100) if total_rev > 0 else Decimal("0.00")
    reasons = []
    if blended_margin < Decimal(str(config["blended_min_margin_pct"])):
        reasons.append(f"blended net margin {blended_margin}% is below {config['blended_min_margin_pct']}%")
    own = channels["own_storefront"]["margin_pct"]
    if own < Decimal(str(config["own_storefront_min_margin_pct"])):
        reasons.append(f"Own Storefront net margin {own}% is below {config['own_storefront_min_margin_pct']}%")
    return {
        "candidate_id": cand["candidate_id"], "product_name": cand["product_name"], "category": cand["category"],
        "channels": channels, "blended_net_contribution_inr": money(total_net),
        "blended_margin_pct": blended_margin, "compliance_flags": compliance_flags(cand, config["compliance_keywords"]),
        "decision": "AUTO_REJECT" if reasons else "REVIEW", "reject_reasons": reasons,
    }


def load_rate_cards(rate_card_dir: Path, config: dict) -> tuple[dict, list[str]]:
    cards, warnings = {}, []
    for ch, filename in RATE_CARD_FILES.items():
        cards[ch] = json.loads((rate_card_dir / filename).read_text(encoding="utf-8"))
    cards["own_storefront"] = config["own_storefront"]
    for ch in CHANNELS:
        if cards[ch].get("verified") is not True:
            warnings.append(f"{ch} rate card is UNVERIFIED (verified: false); margins are indicative only")
    return cards, warnings


def read_candidates(paths: list[Path]) -> list[dict]:
    files: list[Path] = []
    for p in paths:
        files += sorted(p.glob("*.csv")) if p.is_dir() else [p]
    if not files:
        raise SimulatorError("no candidate CSV files found")
    candidates = []
    for f in files:
        with f.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("candidate_id", "").strip():
                    candidates.append(parse_candidate(row))
    if not candidates:
        raise SimulatorError("candidate CSVs hold no rows")
    return candidates


def run_simulation(inputs: list[Path], *, rate_card_dir: Path, config: dict, staging_dir: Path, stamp: str, dry_run: bool) -> dict:
    cards, warnings = load_rate_cards(rate_card_dir, config)
    candidates = read_candidates(inputs)
    results = [evaluate(c, cards, config) for c in candidates]
    report = {
        "report_type": "product_scout_evaluation", "status": "PENDING", "approved_by": None,
        "generated_at": now_ist().isoformat(), "dry_run": dry_run,
        "rate_cards_verified": not warnings, "warnings": warnings,
        "thresholds": {"blended_min_margin_pct": config["blended_min_margin_pct"],
                       "own_storefront_min_margin_pct": config["own_storefront_min_margin_pct"]},
        "results": results,
        "content_hash": payload_hash(results),
    }
    staging_dir.mkdir(parents=True, exist_ok=True)
    path = staging_dir / f"product_scout_{stamp}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    summary = {
        "status": "PENDING", "dry_run": dry_run, "written_to": str(path),
        "candidates": len(results), "auto_reject": sum(1 for r in results if r["decision"] == "AUTO_REJECT"),
        "review": sum(1 for r in results if r["decision"] == "REVIEW"),
        "compliance_flagged": sum(1 for r in results if r["compliance_flags"]),
        "rate_cards_verified": not warnings, "warnings": warnings,
    }
    return summary


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Simulate channel margins for candidate SKUs; write a PENDING report.")
    parser.add_argument("--input", action="append", type=Path, help="Candidate CSV or folder (repeatable). Default: data/imports/candidates/.")
    parser.add_argument("--dry-run", action="store_true", help="Dry run (the report is PENDING either way; nothing is listed or bought).")
    parser.add_argument("--date", help="Report date YYYYMMDD. Default: today in IST.")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--rate-card-dir", type=Path, default=RATE_CARD_DIR)
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    stamp = args.date or now_ist().strftime("%Y%m%d")
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        summary = run_simulation(
            args.input or [DEFAULT_INPUT_DIR], rate_card_dir=args.rate_card_dir, config=config,
            staging_dir=args.staging_dir, stamp=stamp, dry_run=args.dry_run,
        )
    except (SimulatorError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    if not summary["rate_cards_verified"]:
        print("WARNING: rate cards are UNVERIFIED. Fill in real fee schedules and set verified: true before using these margins.", file=sys.stderr)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
