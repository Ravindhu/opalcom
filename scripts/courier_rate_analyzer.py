"""Courier rate, RTO-quality scoring and volumetric weight-dispute auditor (Own Storefront and self-ship orders).

Offline by design: it reads data/rate_cards/courier_rates.json and local CSVs. It calls no courier or marketplace API.
Every output is PENDING for the promoter (CLAUDE.md §2A, decision D8). Nothing is booked, paid or disputed from this script.

Modes:
  --mode quote        Rank couriers for one order by Effective Landed Logistics Cost:
                      forward freight + COD fee + zone RTO % x (reverse freight + packaging loss), GST included on carrier charges.
                      Writes data/staging_approvals/courier_quotes_<YYYYMMDD>.json (PENDING).
  --mode weight-audit Compare a courier billing export against master packed weights. Flag every AWB where
                      billed_weight_kg > master_packed_weight_kg, price the master weight on the zone slab, and write:
                        data/staging_approvals/weight_disputes_<YYYYMMDD>.csv   (dispute sheet, for promoter review)
                        data/staging_approvals/weight_audit_<YYYYMMDD>.json     (PENDING summary)

Chargeable weight = max(dead weight kg, L x W x H / 5000), rounded UP to the next 0.5 kg.
Slabs: <= 0.5 kg -> slab_0_5; <= 1.0 kg -> slab_1_0; above 1.0 kg -> slab_1_0 + ceil((kg - 1.0) / 0.5) x additional_0_5.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import sys
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from common import DEFAULT_STAGING_DIR, REPO_ROOT, TWO_PLACES, load_env, now_ist, payload_hash

RATE_CARD = REPO_ROOT / "data" / "rate_cards" / "courier_rates.json"
VOLUMETRIC_DIVISOR = Decimal("5000")
HALF = Decimal("0.5")
EXIT_REFUSED = 3
BILLING_COLUMNS = ["awb", "courier", "sku", "zone", "billed_weight_kg", "billed_amount_inr"]
MASTER_COLUMNS = ["sku", "master_packed_weight_kg"]


class CourierError(RuntimeError):
    pass


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def dec(value, field: str = "value") -> Decimal:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise CourierError(f"{field} is not a number: {value!r}") from None
    if d < 0:
        raise CourierError(f"{field} must not be negative")
    return d


def round_up_half(kg: Decimal) -> Decimal:
    steps = (kg * 2).to_integral_value(rounding=ROUND_CEILING)
    return max(HALF, steps * HALF)


def chargeable_kg(dead_weight_g: Decimal, length_cm: Decimal, width_cm: Decimal, height_cm: Decimal) -> dict:
    dead = dead_weight_g / Decimal(1000)
    volumetric = length_cm * width_cm * height_cm / VOLUMETRIC_DIVISOR
    raw = max(dead, volumetric)
    return {
        "dead_weight_kg": str(dead.quantize(Decimal("0.001"))),
        "volumetric_kg": str(volumetric.quantize(Decimal("0.001"))),
        "basis": "volumetric" if volumetric > dead else "dead_weight",
        "chargeable_kg": str(round_up_half(raw)),
        "_kg": round_up_half(raw),
    }


def slab_price(zone_rates: dict, kg: Decimal) -> Decimal:
    s05 = Decimal(str(zone_rates["slab_0_5"]))
    s10 = Decimal(str(zone_rates["slab_1_0"]))
    add = Decimal(str(zone_rates["additional_0_5"]))
    if kg <= HALF:
        return s05
    if kg <= Decimal("1.0"):
        return s10
    extra_steps = math.ceil((kg - Decimal("1.0")) / HALF)
    return s10 + add * extra_steps


LOG = logging.getLogger(__name__)


def normalize_state(state: str, card: dict) -> str:
    """Return the two-letter state code. Full names are mapped through state_aliases."""
    text = " ".join((state or "").split()).upper()
    return card.get("state_aliases", {}).get(text, text)


def resolve_zone(state: str, card: dict) -> tuple[str, bool]:
    """Return (zone, known). Unknown states fall back to default_zone and report known=False."""
    code = normalize_state(state, card)
    for zone, states in card["state_zone_map"].items():
        if code in states:
            return zone, True
    return card["default_zone"], False


def zone_for_state(state: str, card: dict) -> str:
    zone, known = resolve_zone(state, card)
    if not known:
        LOG.warning("delivery state %r is not in the rate card; using default zone %s", state, zone)
    return zone


def rank_couriers(card: dict, *, zone: str, kg: Decimal, payment: str, order_value: Decimal) -> list[dict]:
    gst = Decimal(str(card["gst_pct"])) / 100
    reverse_mult = Decimal(str(card["reverse_multiplier"]))
    pack_loss = Decimal(str(card["packaging_loss_on_rto_inr"]))
    policy = card["policy"]
    rows = []
    for name, courier in card["couriers"].items():
        z = courier["zones"].get(zone)
        if z is None:
            continue
        forward = slab_price(z, kg) * (1 + gst)
        cod = Decimal(0)
        if payment == "COD":
            cod_base = max(Decimal(str(courier["cod_fee_min_inr"])), Decimal(str(courier["cod_fee_pct"])) / 100 * order_value)
            cod = cod_base * (1 + gst)
        reverse = slab_price(z, kg) * reverse_mult * (1 + gst)
        rto_pct = Decimal(str(z["rto_pct"]))
        rto_loss = rto_pct / 100 * (reverse + pack_loss)
        effective = forward + cod + rto_loss
        blocked = (payment == "COD" and order_value > Decimal(str(policy["cod_block_order_value_inr"]))
                   and rto_pct > Decimal(str(policy["cod_block_rto_pct"])))
        rows.append({
            "courier": name, "zone": zone, "forward_freight_inr": money(forward), "cod_fee_inr": money(cod),
            "reverse_freight_inr": money(reverse), "rto_pct": str(rto_pct), "expected_rto_loss_inr": money(rto_loss),
            "effective_landed_cost_inr": money(effective), "avg_delivery_days": z["avg_delivery_days"],
            "pickup_sla_score": z["pickup_sla_score"], "policy_blocked": blocked,
        })
    rows.sort(key=lambda r: (r["policy_blocked"], r["effective_landed_cost_inr"]))
    if rows and not rows[0]["policy_blocked"]:
        rows[0]["recommended"] = True
    for r in rows:
        r.setdefault("recommended", False)
    return rows


def load_card(path: Path) -> tuple[dict, list[str]]:
    card = json.loads(path.read_text(encoding="utf-8"))
    warnings = []
    if card.get("verified") is not True:
        warnings.append("courier rate card is UNVERIFIED (verified: false); rates and RTO baselines are placeholders")
    return card, warnings


def run_quote(args, card: dict) -> dict:
    dead = dec(args.dead_weight_g, "dead-weight-g")
    dims = [dec(args.length_cm, "length-cm"), dec(args.width_cm, "width-cm"), dec(args.height_cm, "height-cm")]
    value = dec(args.order_value, "order-value")
    if args.payment not in ("PREPAID", "COD"):
        raise CourierError("--payment must be PREPAID or COD")
    zone = zone_for_state(args.state, card)
    weight = chargeable_kg(dead, *dims)
    ranking = rank_couriers(card, zone=zone, kg=weight.pop("_kg"), payment=args.payment, order_value=value)
    if not ranking:
        raise CourierError(f"no courier has a rate for zone {zone}")
    return {
        "report_type": "courier_quote", "status": "PENDING", "approved_by": None, "dry_run": args.dry_run,
        "generated_at": now_ist().isoformat(),
        "input": {"so_no": (getattr(args, "so_no", None) or "").strip() or None, "state": args.state.upper(), "zone": zone, "payment": args.payment, "order_value_inr": str(value),
                  "dead_weight_g": str(dead), "box_cm": [str(d) for d in dims]},
        "weight": weight, "ranking": ranking,
        "recommended": next((r["courier"] for r in ranking if r["recommended"]), None),
        "content_hash": payload_hash(ranking),
    }


def price_master(card: dict, courier: str, zone: str, master_kg: Decimal) -> Decimal | None:
    z = card["couriers"].get(courier, {}).get("zones", {}).get(zone)
    if z is None:
        return None
    return money(slab_price(z, round_up_half(master_kg)) * (1 + Decimal(str(card["gst_pct"])) / 100))


def read_csv(path: Path, required: list[str]) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in required if c not in (reader.fieldnames or [])]
        if missing:
            raise CourierError(f"{path.name} is missing columns: {missing}")
        return list(reader)


def run_weight_audit(args, card: dict, staging_dir: Path, stamp: str) -> dict:
    billing = read_csv(args.billing, BILLING_COLUMNS)
    masters = {r["sku"].strip(): dec(r["master_packed_weight_kg"], "master_packed_weight_kg")
               for r in read_csv(args.master_weights, MASTER_COLUMNS)}
    disputes, skipped, checked, flagged = [], [], 0, 0
    for row in billing:
        checked += 1
        awb, sku, courier, zone = row["awb"].strip(), row["sku"].strip(), row["courier"].strip(), row["zone"].strip()
        if sku not in masters:
            skipped.append({"awb": awb, "reason": "no master packed weight for SKU"})
            continue
        billed_kg = dec(row["billed_weight_kg"], "billed_weight_kg")
        billed_amt = dec(row["billed_amount_inr"], "billed_amount_inr")
        master_kg = masters[sku]
        if billed_kg <= master_kg:
            continue
        expected = price_master(card, courier, zone, master_kg)
        if expected is None:
            skipped.append({"awb": awb, "reason": f"no rate for {courier} in zone {zone}"})
            continue
        overcharge = max(Decimal(0), money(billed_amt) - expected)
        flagged += 1
        if overcharge <= 0:
            skipped.append({"awb": awb, "reason": "billed weight above master but billed amount is not above the master-weight price"})
            continue
        disputes.append({
            "awb": awb, "courier": courier, "sku": sku, "zone": zone,
            "billed_weight_kg": str(billed_kg), "master_weight_kg": str(master_kg),
            "billed_amount_inr": money(billed_amt), "expected_amount_inr": expected,
            "recoverable_overcharge_inr": overcharge,
            "evidence": "Attach unpacking and weight video or photo from opalcom-media/returns/ (CLAUDE.md §3C(2))",
        })
    total = sum((d["recoverable_overcharge_inr"] for d in disputes), Decimal(0))
    staging_dir.mkdir(parents=True, exist_ok=True)
    csv_path = staging_dir / f"weight_disputes_{stamp}.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(disputes[0].keys()) if disputes else [
            "awb", "courier", "sku", "zone", "billed_weight_kg", "master_weight_kg", "billed_amount_inr",
            "expected_amount_inr", "recoverable_overcharge_inr", "evidence"])
        writer.writeheader()
        for d in disputes:
            writer.writerow({k: (str(v) if isinstance(v, Decimal) else v) for k, v in d.items()})
    summary = {
        "report_type": "courier_weight_audit", "status": "PENDING", "approved_by": None, "dry_run": args.dry_run,
        "generated_at": now_ist().isoformat(), "rows_checked": checked,
        "flagged_billed_above_master": flagged, "disputes": len(disputes),
        "total_recoverable_overcharge_inr": str(money(total)), "skipped": skipped,
        "dispute_csv": str(csv_path), "content_hash": payload_hash([str(d) for d in disputes]),
    }
    (staging_dir / f"weight_audit_{stamp}.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return summary


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Courier quote ranking and weight-dispute audit (offline, PENDING outputs).")
    parser.add_argument("--mode", required=True, choices=["quote", "weight-audit"])
    parser.add_argument("--dry-run", action="store_true", help="Offline run. Outputs are PENDING either way.")
    parser.add_argument("--date", help="Output date YYYYMMDD. Default: today in IST.")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--rate-card", type=Path, default=RATE_CARD)
    # quote mode
    parser.add_argument("--state", help="Destination state code, e.g. TN, KA, AS.")
    parser.add_argument("--payment", choices=["PREPAID", "COD"], help="Payment mode.")
    parser.add_argument("--so-no", help="Optional Sales Order number; the executor needs it to book the winning courier.")
    parser.add_argument("--order-value", help="Order value INR.")
    parser.add_argument("--dead-weight-g", help="Packed dead weight in grams.")
    parser.add_argument("--length-cm")
    parser.add_argument("--width-cm")
    parser.add_argument("--height-cm")
    # weight-audit mode
    parser.add_argument("--billing", type=Path, help="Courier billing export CSV.")
    parser.add_argument("--master-weights", type=Path, help="CSV: sku,master_packed_weight_kg (ERPNext read not built yet).")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    stamp = args.date or now_ist().strftime("%Y%m%d")
    try:
        card, warnings = load_card(args.rate_card)
        if args.mode == "quote":
            missing = [n for n in ("state", "payment", "order_value", "dead_weight_g", "length_cm", "width_cm", "height_cm")
                       if getattr(args, n) in (None, "")]
            if missing:
                raise CourierError(f"quote mode needs: {', '.join('--' + m.replace('_', '-') for m in missing)}")
            result = run_quote(args, card)
            args.staging_dir.mkdir(parents=True, exist_ok=True)
            path = args.staging_dir / f"courier_quotes_{stamp}.json"
            path.write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
            result = {"status": "PENDING", "written_to": str(path), "zone": result["input"]["zone"],
                      "recommended": result["recommended"], "ranking": result["ranking"]}
        else:
            if not args.billing or not args.master_weights:
                raise CourierError("weight-audit mode needs --billing and --master-weights")
            result = run_weight_audit(args, card, args.staging_dir, stamp)
        result["warnings"] = warnings
    except (CourierError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    if warnings:
        print("WARNING: " + "; ".join(warnings), file=sys.stderr)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
