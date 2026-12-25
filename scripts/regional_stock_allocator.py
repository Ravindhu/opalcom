"""Multi-state FBA and regional warehouse stock allocator (dry-run). Compares state-wise demand and per-unit shipping from
the home hub (TN) with a regional hub, and proposes inter-state stock transfers (IST) only where the shipping saving beats
the transfer cost. Proposals are staged PENDING under D8 with D9 tax checks.

Rules:
  Source state is the home state (TN). Destination is the regional hub for the customer state (hub_map in config).
  Units wanted = 30-day units x cover_months (default 1). Home stock is allocated to the largest saving first.
  Saving = (home ship fee - regional ship fee) per unit. Transfer cost = transfer_cost_per_unit per unit.
  A transfer is proposed only when qty x saving > qty x transfer cost (net benefit above zero).
  GSTIN check: the source (home) state and the destination hub state each need a valid branch GSTIN in the company profile.
    If either is missing or malformed, the proposal is BLOCKED. GSTIN values are never written to the output.

An inter-state transfer is not a taxable sale (CLAUDE.md §3A.1). Every output is ca_verified false (D9).
Dry-run only. Nothing is transferred, and no FBA or FBF inbound shipment is created. --live exits 3 (CLAUDE.md §2A).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import read_csv, write_json  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live transfer is not built: no IST, FBA or FBF inbound shipment is created by this script (CLAUDE.md §2A, D8)."
RULES_PATH = REPO_ROOT / "scripts" / "config" / "advanced_scaling_rules.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "advanced" / "ist"
DEFAULT_PROFILE = REPO_ROOT / "data" / "company_profile.json"
STAGING_ROOT = DEFAULT_STAGING_DIR
HOME_STATE = "TN"
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]$")  # 15 chars: state, PAN, entity, Z, checksum
CENT = Decimal("0.01")


class AllocatorError(RuntimeError):
    pass


def load_rules(path: Path = RULES_PATH) -> dict:
    ist = json.loads(path.read_text(encoding="utf-8"))["ist"]
    return {"cost": Decimal(ist["transfer_cost_per_unit_inr"]), "cover_months": int(ist["cover_months"]),
            "home_code": str(ist["home_state_code"]), "hub_map": ist["hub_map"], "hub_codes": ist["hub_state_codes"]}


def load_profile(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def gstin_status(profile: dict | None, state_code: str) -> str:
    if profile is None:
        return "BLOCKED_PROFILE_ABSENT"
    value = (profile.get("branch_gstins") or {}).get(state_code, "")
    if not value:
        return "BLOCKED_GSTIN_NOT_CONFIGURED"
    if not GSTIN_RE.fullmatch(value):
        return "BLOCKED_GSTIN_FORMAT"
    return "OK"


def analyse(state_rows: list[dict], stock_rows: list[dict], rules: dict, profile: dict | None) -> dict:
    stock = {r["sku"]: int(r["available_qty"]) for r in stock_rows}
    candidates, skipped = [], []
    for r in state_rows:
        state, sku = r["state_code"].strip(), r["sku"].strip()
        if state == HOME_STATE:
            continue
        hub = rules["hub_map"].get(state)
        if hub is None:
            skipped.append({"state_code": state, "sku": sku, "reason": "NO_REGIONAL_HUB_FOR_STATE"})
            continue
        saving = Decimal(r["ship_fee_home_inr"]) - Decimal(r["ship_fee_regional_inr"])
        if saving <= 0:
            skipped.append({"state_code": state, "sku": sku, "reason": "NO_SHIPPING_SAVING"})
            continue
        wanted = math.ceil(int(r["units_30d"]) * rules["cover_months"])
        candidates.append({"state_code": state, "sku": sku, "hub": hub, "saving_per_unit": saving, "wanted": wanted,
                           "total_saving": saving * wanted})
    proposals = []
    for c in sorted(candidates, key=lambda x: (x["sku"], -x["total_saving"])):
        qty = min(c["wanted"], stock.get(c["sku"], 0))
        stock[c["sku"]] = stock.get(c["sku"], 0) - qty
        if qty <= 0:
            skipped.append({"state_code": c["state_code"], "sku": c["sku"], "reason": "NO_HOME_STOCK_LEFT"})
            continue
        cost = (rules["cost"] * qty).quantize(CENT, rounding=ROUND_HALF_UP)
        benefit = (c["saving_per_unit"] * qty - cost).quantize(CENT, rounding=ROUND_HALF_UP)
        if benefit <= 0:
            skipped.append({"state_code": c["state_code"], "sku": c["sku"], "reason": "TRANSFER_COST_EXCEEDS_SAVING"})
            continue
        hub_state = rules["hub_codes"].get(c["hub"], "")
        src = gstin_status(profile, rules["home_code"])
        dst = gstin_status(profile, hub_state) if hub_state else "BLOCKED_HUB_STATE_UNMAPPED"
        status = STATUS if src == "OK" and dst == "OK" else "BLOCKED_GSTIN"
        proposals.append({"sku": c["sku"], "from_state_code": rules["home_code"], "to_hub": c["hub"],
                          "to_state_code": hub_state, "source_customer_state": c["state_code"], "qty": qty,
                          "transfer_cost_inr": str(cost), "est_net_benefit_inr": str(benefit),
                          "source_gstin_status": src, "destination_gstin_status": dst, "status": status,
                          "transaction_type": "INTER_STATE_STOCK_TRANSFER", "taxable_sale": False, "ca_verified": False})
    return {"proposals": proposals, "skipped": skipped, "stock_after": stock}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Regional stock allocator and IST proposals (dry-run; D8 and D9).")
    parser.add_argument("--dry-run", action="store_true", help="Stage PENDING proposals (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: no transfer or inbound shipment is created.")
    parser.add_argument("--input-dir", type=Path, default=FIXTURE_DIR)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE, help="Company profile with branch_gstins.")
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    rules = load_rules()
    profile = load_profile(args.profile)
    result = analyse(read_csv(args.input_dir / "state_orders_30d.csv"), read_csv(args.input_dir / "home_hub_stock.csv"),
                     rules, profile)
    packet = {"packet": "ist_allocation", "as_of": as_of.isoformat(), "status": STATUS, "ca_verified": False,
              "mode": "dry-run", "live_effect": "none",
              "profile_source": "absent" if profile is None else "present (values not written)",
              "warnings": ["D9: all tax treatment is a CA item. IST is not a taxable sale; e-way bill treatment to be confirmed.",
                           "No transfer is created. Each proposal needs promoter approval (D8).",
                           *json.loads(RULES_PATH.read_text(encoding="utf-8"))["ist"]["unverified_items"]],
              "proposals": result["proposals"], "skipped": result["skipped"]}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"ist_allocation_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "proposals": len(result["proposals"]),
                      "skipped": len(result["skipped"]), "ca_verified": False}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
