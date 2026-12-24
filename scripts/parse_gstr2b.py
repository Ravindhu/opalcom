"""GSTR-2B offline JSON adapter. Converts the GSTN layout data.docdata.{b2b, cdnr, impg, impgsez} into the internal
rows that gst_filing_prep.build_itc_recon reads (b2b rows keyed by ctin + inum; imports keyed by boe_no).

STATUS: UNVERIFIED. The layout follows the structure given in the project request. No primary GSTN sample was reachable,
so every field name here must be checked against a real portal download by the CA before use.

Rules:
- cdnr note type C (credit) carries negative tax, so it nets against the books. Type D (debit) carries positive tax.
- impg / impgsez entries with is_amd = Y (amended bill of entry) are skipped and listed, never matched.
- Tax is summed over items (itms[].itm_det). Cess is ignored here. Amounts are returned as 2-decimal strings.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

TWO = Decimal("0.01")


class Gstr2bError(ValueError):
    pass


def _m(value: Decimal) -> str:
    rounded = value.quantize(TWO, rounding=ROUND_HALF_UP)
    return str(rounded + Decimal("0") if rounded == 0 else rounded)  # no negative zero


def _d(value) -> Decimal:
    text = str(value if value not in (None, "") else "0").strip()
    try:
        return Decimal(text)
    except Exception as exc:  # noqa: BLE001
        raise Gstr2bError(f"non-numeric amount {value!r}") from exc


def _items_tax(items) -> dict:
    tot = {"txval": Decimal("0"), "iamt": Decimal("0"), "camt": Decimal("0"), "samt": Decimal("0")}
    for item in items or []:
        det = item.get("itm_det", {})
        for key in tot:
            tot[key] += _d(det.get(key))
    return tot


def _row(ctin: str, number: str, date: str, section: str, tax: dict, sign: int = 1) -> dict:
    return {"ctin": ctin, "inum": number, "idt": date, "section": section,
            "taxable": _m(sign * tax["txval"]), "cgst": _m(sign * tax["camt"]),
            "sgst": _m(sign * tax["samt"]), "igst": _m(sign * tax["iamt"])}


def parse_official(doc: dict) -> dict:
    """Return {"b2b": [...], "imports": [...], "skipped": [...], "source_format": ...} for build_itc_recon."""
    try:
        docdata = doc["data"]["docdata"]
    except (KeyError, TypeError) as exc:
        raise Gstr2bError("missing data.docdata in GSTR-2B JSON") from exc
    b2b, skipped, imports = [], [], []
    for supplier in docdata.get("b2b", []):
        ctin = str(supplier["ctin"]).strip()
        for inv in supplier.get("inv", []):
            b2b.append(_row(ctin, str(inv["inum"]).strip(), str(inv.get("idt", "")).strip(), "b2b",
                            _items_tax(inv.get("itms"))))
    for supplier in docdata.get("cdnr", []):
        ctin = str(supplier["ctin"]).strip()
        for note in supplier.get("nt", []):
            ntty = str(note.get("ntty", "")).strip().upper()
            if ntty not in ("C", "D"):
                raise Gstr2bError(f"unknown note type {ntty!r} for {ctin}")
            b2b.append(_row(ctin, str(note["nt_num"]).strip(), str(note.get("nt_dt", "")).strip(), "cdnr",
                            _items_tax(note.get("itms")), sign=-1 if ntty == "C" else 1))
    for section in ("impg", "impgsez"):
        for entry in docdata.get(section, []):
            boe = str(entry.get("boe_num", "")).strip()
            if str(entry.get("is_amd", "N")).strip().upper() == "Y":
                skipped.append({"boe_no": boe, "section": section, "reason": "amended bill of entry: not matched"})
                continue
            igst = _d(entry["iamt"]) if "iamt" in entry else _items_tax(entry.get("itms"))["iamt"]
            imports.append({"boe_no": boe, "boe_date": str(entry.get("boe_dt", "")).strip(), "igst": _m(igst),
                            "section": section})
    return {"b2b": b2b, "imports": imports, "skipped": skipped, "source_format": "GSTN_OFFLINE_JSON_UNVERIFIED"}


RECON_CLASS = {"MATCHED_ELIGIBLE": "matched", "MISSING_IN_2B": "missing_from_2b",
               "AMOUNT_MISMATCH": "mismatch_over_1", "INELIGIBLE_17_5": "blocked_17_5"}
