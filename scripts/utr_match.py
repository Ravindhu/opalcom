"""Shared UTR and amount matching for settlement and bank reconciliation (roadmap §6.5).

Used by reconcile_settlements.py (webstore and marketplace gateway) and razorpay_bank_recon.py (Razorpay MDR and GST split).
One rule set, so UTR logic is never duplicated:
- A UTR is matched by exact text after trimming. Blank UTRs never match.
- An amount matches when the difference is at most TOLERANCE_INR (₹0.50). Anything above it is a variance to review.
- Duplicate UTRs on either side are reported, not silently merged.
Pure functions only: no I/O, no writes.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
TOLERANCE_INR = Decimal("0.50")


def money(value) -> Decimal:
    text = str(value if value is not None else "").strip().replace(",", "")
    if text in ("", "-"):
        return Decimal("0.00")
    try:
        return Decimal(text).quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise ValueError(f"not a money amount: {value!r}") from None


def within(a, b, tol: Decimal = TOLERANCE_INR) -> bool:
    """True when two amounts differ by no more than the tolerance."""
    return abs(money(a) - money(b)) <= tol


def index_bank(rows: list[dict], utr_key: str = "utr", amount_key: str = "credit_inr") -> tuple[dict, list[str]]:
    """Index bank rows by trimmed UTR. Returns (row_by_utr, duplicate_utrs). Later duplicates replace earlier ones
    and are reported, so a duplicate is never silently ignored."""
    by_utr: dict[str, dict] = {}
    duplicates: list[str] = []
    for row in rows:
        utr = str(row.get(utr_key, "")).strip()
        if not utr:
            continue
        if utr in by_utr:
            duplicates.append(utr)
        by_utr[utr] = {**row, amount_key: money(row.get(amount_key))}
    return by_utr, sorted(set(duplicates))


def match_utrs(settlement_utrs: list[str], bank_by_utr: dict) -> dict:
    """Which settlement UTRs have a bank credit, and which bank credits have no settlement."""
    wanted = {str(u).strip() for u in settlement_utrs if str(u).strip()}
    return {
        "matched": sorted(u for u in wanted if u in bank_by_utr),
        "settlement_without_bank": sorted(u for u in wanted if u not in bank_by_utr),
        "bank_without_settlement": sorted(u for u in bank_by_utr if u not in wanted),
    }
