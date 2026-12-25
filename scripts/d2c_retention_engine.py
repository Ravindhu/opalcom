"""D2C webshop retention and replenishment engine (dry-run). Detects replenishment windows for repeat SKUs, tiers customers
by lifetime value, flags B2B wholesale upgrade candidates, and stages reorder campaign payloads with direct storefront
links. Marketing messages are only staged for customers with marketing_consent = Y.

Rules:
  Replenishment: for each customer and SKU with two or more orders, the median gap between orders must sit within
    tolerance of 30, 60 or 90 days. Due date = last order + window. REPLENISH_DUE when the due date is within the lead
    window or already past.
  VIP tiers: lifetime order value >= vip_threshold_inr is VIP; >= vip_platinum_threshold_inr is VIP_PLATINUM.
  B2B upgrade: at least b2b_min_orders orders, each with at least b2b_min_units_per_order units.
  Links: direct storefront URL only (zero marketplace commission). If the storefront base URL is blank or a placeholder,
    the link is withheld and the campaign is flagged.

Dry-run only. Nothing is sent. Campaigns are PENDING under D8. --live exits 3 (CLAUDE.md §2A).
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402
from send_digest import is_placeholder  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live send is not built: no WhatsApp or email is sent by this script (CLAUDE.md §2A, D8)."
RULES_PATH = REPO_ROOT / "scripts" / "config" / "advanced_scaling_rules.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "advanced" / "d2c"
STAGING_ROOT = DEFAULT_STAGING_DIR
CENT = Decimal("0.01")


class RetentionError(RuntimeError):
    pass


def load_rules(path: Path = RULES_PATH) -> dict:
    d = json.loads(path.read_text(encoding="utf-8"))["d2c"]
    return {"windows": [int(x) for x in d["windows_days"]], "tolerance": int(d["window_tolerance_days"]),
            "lead": int(d["due_lead_days"]), "vip": Decimal(d["vip_threshold_inr"]),
            "platinum": Decimal(d["vip_platinum_threshold_inr"]), "b2b_orders": int(d["b2b_min_orders"]),
            "b2b_units": int(d["b2b_min_units_per_order"]), "storefront": d["storefront_base_url"].strip()}


def nearest_window(gaps: list[int], windows: list[int], tolerance: int) -> int | None:
    if len(gaps) < 1:
        return None
    median = Decimal(str(statistics.median(gaps)))
    best = min(windows, key=lambda w: abs(median - w))
    return best if abs(median - best) <= tolerance else None


def storefront_link(base: str, sku: str) -> tuple[str, list[str]]:
    if not base:
        return "", ["STOREFRONT_URL_NOT_SET"]
    if is_placeholder(base) or "CHANGE_ME" in base.upper() or not base.startswith("https://"):
        return "", ["STOREFRONT_URL_INVALID"]
    return f"{base.rstrip('/')}/products/{sku}?ref=retention", []


def analyse(orders: list[dict], contacts: dict[str, dict], as_of: date, rules: dict) -> dict:
    by_cust: dict[str, list[dict]] = {}
    for o in orders:
        by_cust.setdefault(o["customer_ref"], []).append(o)
    campaigns, skipped, vip, b2b = [], [], [], []
    for cref, rows in sorted(by_cust.items()):
        rows.sort(key=lambda r: r["order_date"])
        ltv = sum((Decimal(r["order_value_inr"]) for r in rows), Decimal("0")).quantize(CENT)
        tier = "VIP_PLATINUM" if ltv >= rules["platinum"] else "VIP" if ltv >= rules["vip"] else "STANDARD"
        vip.append({"customer_ref": cref, "lifetime_value_inr": str(ltv), "tier": tier})
        if len(rows) >= rules["b2b_orders"] and all(int(r["qty"]) >= rules["b2b_units"] for r in rows):
            b2b.append({"customer_ref": cref, "orders": len(rows), "route": "B2B_TEAM", "status": STATUS})
        for sku in sorted({r["sku"] for r in rows}):
            sku_rows = [r for r in rows if r["sku"] == sku]
            if len(sku_rows) < 2:
                continue
            dates = [date.fromisoformat(r["order_date"]) for r in sku_rows]
            gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
            window = nearest_window(gaps, rules["windows"], rules["tolerance"])
            if window is None:
                continue
            due = dates[-1] + timedelta(days=window)
            days_to_due = (due - as_of).days
            if days_to_due > rules["lead"]:
                continue
            contact = contacts.get(cref, {})
            if contact.get("marketing_consent", "").strip().upper() != "Y":
                skipped.append({"customer_ref": cref, "sku": sku, "reason": "NO_MARKETING_CONSENT"})
                continue
            link, flags = storefront_link(rules["storefront"], sku)
            name = contact.get("first_name", "there")
            text = (f"Hi {name}, it may be time to reorder {sku}. Order directly from our store: {link or '[link withheld]'}")
            campaigns.append({"customer_ref": cref, "sku": sku, "window_days": window, "due_date": due.isoformat(),
                              "days_to_due": days_to_due, "tier": tier, "status": STATUS, "link": link,
                              "review_flags": flags,
                              "channels": {"whatsapp": {"template": "reorder_reminder",
                                                        "to": contact.get("phone", ""), "params": [name, sku, link]},
                                           "email": {"to": contact.get("email", ""), "subject": f"Time to reorder {sku}",
                                                     "body": text}}})
    return {"campaigns": campaigns, "skipped": skipped, "vip_tiers": vip, "b2b_candidates": b2b}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D2C retention and replenishment (dry-run; D8 PENDING).")
    parser.add_argument("--dry-run", action="store_true", help="Stage PENDING campaigns (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: nothing is sent by this script.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    rules = load_rules()
    contacts = {c["customer_ref"]: c for c in read_csv(args.input_dir / "customer_contacts.csv")}
    result = analyse(read_csv(args.input_dir / "webshop_orders.csv"), contacts, as_of, rules)
    packet = {"packet": "retention_campaigns", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run",
              "live_effect": "none",
              "warnings": ["Nothing is sent. Every campaign needs promoter approval under D8.",
                           "WhatsApp template reorder_reminder is not approved in WhatsApp Business Manager yet.",
                           "Consent is taken from customer_contacts.csv; the source of consent must be confirmed."],
              "campaign_count": len(result["campaigns"]), "skipped_count": len(result["skipped"]),
              **result}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"retention_campaigns_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "campaigns": len(result["campaigns"]),
                      "skipped": len(result["skipped"])}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
