"""Margin arithmetic shared by the margin, buy-box and bundle controllers (CLAUDE.md §2A.4, §3).

Net contribution margin % = (net revenue ex-GST x (1 - channel fee %) - variable costs) / net revenue ex-GST.
The floor price is the lowest price (incl. GST) that still meets the floor, rounded UP to the paisa
so that rounding can never take a SKU below the floor.
"""
from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

TWO_PLACES = Decimal("0.01")
HUNDRED = Decimal(100)


class MarginError(ValueError):
    pass


def dec(value: object, field: str) -> Decimal:
    try:
        return Decimal(str(value).strip())
    except Exception as exc:  # noqa: BLE001 - re-raised with the field name
        raise MarginError(f"{field} is not a number: {value!r}") from exc


def net_revenue_ex_gst(price_inc_gst: Decimal, gst_pct: Decimal) -> Decimal:
    return price_inc_gst / (1 + gst_pct / HUNDRED)


def net_margin_pct(price_inc_gst: Decimal, gst_pct: Decimal, fee_pct: Decimal, variable_cost_inr: Decimal) -> Decimal:
    """Net contribution margin as a percentage of net revenue ex-GST. Raises on a non-positive price."""
    if price_inc_gst <= 0:
        raise MarginError("price must be above zero")
    revenue = net_revenue_ex_gst(price_inc_gst, gst_pct)
    contribution = revenue * (1 - fee_pct / HUNDRED) - variable_cost_inr
    return contribution / revenue * HUNDRED


def floor_price_inc_gst(variable_cost_inr: Decimal, gst_pct: Decimal, fee_pct: Decimal, floor_pct: Decimal) -> Decimal:
    """Lowest price incl. GST that keeps net margin at or above floor_pct. Rounded up to the paisa."""
    denominator = 1 - fee_pct / HUNDRED - floor_pct / HUNDRED
    if denominator <= 0:
        raise MarginError("fee plus floor leaves no room for a positive price")
    revenue_floor = variable_cost_inr / denominator
    price = revenue_floor * (1 + gst_pct / HUNDRED)
    return price.quantize(TWO_PLACES, rounding=ROUND_CEILING)
