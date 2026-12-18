"""Create or update the ERPNext workspace "Promoter Command Center" (idempotent).

  python3 scripts/setup_promoter_dashboard.py --dry-run   # default: print the plan, make NO ERP calls
  python3 scripts/setup_promoter_dashboard.py --apply     # verify custom fields, create any missing ones, upsert cards, charts and workspace

Apply writes ERPNext metadata only: Custom Field definitions (created only when missing) and the dashboard
documents. It does not touch sales, stock, prices, POs or bank data. Apply refuses (exit 3) if any required
doctype is missing on the live ERP.

Confirmed definitions (owner, 2026-12-18), recorded in context.md section 1:
  Today's Net Orders          Sales Order, docstatus=1, status not in (Cancelled, Closed), transaction_date = Today
  MSME invoices aged 30-45d   Purchase Invoice, docstatus=1, outstanding_amount > 0, from Micro/Small suppliers
                              (Supplier.custom_msme_type); Medium is flagged separately for CA review
  Overdue Dispatch SLAs       Sales Order, docstatus=1, per_delivered < 100, delivery_date <= Today
  Net Margin chart           billed item amount - valuation_rate + allocated channel/RTO costs
  GST vs ITC chart           Sales Taxes and Charges vs Purchase Taxes and Charges

Frappe v15 assumptions that are NOT verified against the live ERP from this repo are marked UNVERIFIED in the plan.
Cards or charts that need a join or a computed value are marked NEEDS_SCRIPT and are not built as plain documents yet.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from erpnext_client import ErpClient, ErpError

WORKSPACE = "Promoter Command Center"
EXIT_REFUSED = 3

# Doctypes the plan relies on.
REQUIRED_DOCTYPES = [
    "AI Proposed Changes", "Sales Order", "Sales Invoice", "Purchase Invoice", "Supplier", "Item",
    "Sales Taxes and Charges", "Purchase Taxes and Charges",
    "Wave Pick List", "Bank OD Drawing Power", "Return Inspection Log", "Number Card", "Dashboard Chart", "Workspace",
    "Custom Field",
]

# Custom fields from DATABASE.md. Checked before any dashboard write; created only when missing.
REQUIRED_CUSTOM_FIELDS = [
    {"dt": "Sales Order", "fieldname": "custom_channel", "label": "Channel", "fieldtype": "Data"},
    {"dt": "Supplier", "fieldname": "custom_msme_type", "label": "MSME Type", "fieldtype": "Select",
     "options": "\nMicro\nSmall\nMedium\nNon-MSME"},
    {"dt": "Supplier", "fieldname": "custom_udyam_no", "label": "Udyam No", "fieldtype": "Data"},
    {"dt": "Item", "fieldname": "custom_campaign_deal_lock", "label": "Campaign Deal Lock", "fieldtype": "Check"},
]

NUMBER_CARDS = [
    {
        "name": "Today's Net Orders", "label": "Today's Net Orders", "document_type": "Sales Order", "function": "Count",
        "filters": [["Sales Order", "docstatus", "=", 1],
                    ["Sales Order", "status", "not in", ["Cancelled", "Closed"]],
                    ["Sales Order", "transaction_date", "=", "Today"]],
        "status": "UNVERIFIED", "definition": "Submitted Sales Orders dated today, excluding Cancelled and Closed.",
    },
    {
        "name": "Pending AI Approvals", "label": "Pending AI Approvals", "document_type": "AI Proposed Changes", "function": "Count",
        "filters": [["AI Proposed Changes", "status", "=", "PENDING"]],
        "status": "UNVERIFIED", "definition": "AI Proposed Changes waiting for the promoter.",
    },
    {
        "name": "MSME Invoices Aged 30-45 Days", "label": "MSME Invoices Aged 30-45 Days", "document_type": "Purchase Invoice",
        "function": "Count",
        "filters": [["Purchase Invoice", "docstatus", "=", 1], ["Purchase Invoice", "outstanding_amount", ">", 0]],
        "age_filter": "posting_date between (today - 45 days) and (today - 30 days); supplier custom_msme_type IN (Micro, Small)",
        "status": "NEEDS_SCRIPT",
        "definition": (
            "Confirmed definition: submitted unpaid Purchase Invoices aged 30-45 days from Micro/Small suppliers. "
            "A Number Card cannot join Supplier.custom_msme_type or use relative date ranges reliably; needs a server script. "
            "NOTE: the card title in the earlier plan said '<40 Days Due'; the confirmed rule is the 30-45 day age window."
        ),
    },
    {
        "name": "Overdue Dispatch SLAs", "label": "Overdue Dispatch SLAs", "document_type": "Sales Order", "function": "Count",
        "filters": [["Sales Order", "docstatus", "=", 1], ["Sales Order", "per_delivered", "<", 100],
                    ["Sales Order", "delivery_date", "<=", "Today"]],
        "status": "UNVERIFIED", "definition": "Submitted Sales Orders not fully delivered on or before today.",
    },
]

CHARTS = [
    {
        "name": "Channel-Wise Daily Sales (last 30 days)", "chart_type": "Sum", "document_type": "Sales Invoice",
        "based_on": "posting_date", "value_field": "grand_total", "group_by": "custom_channel", "timespan": "Last Month", "type": "Line",
        "status": "UNVERIFIED",
        "definition": "Daily sales split by channel. Depends on Sales Order.custom_channel; carry it to Sales Invoice in the build.",
    },
    {
        "name": "Top & Bottom SKUs by Net Margin", "chart_type": "Custom", "document_type": "Sales Invoice Item",
        "based_on": "transaction_date", "value_field": None, "group_by": "item_code", "timespan": "Last Quarter", "type": "Bar",
        "status": "NEEDS_SCRIPT",
        "definition": (
            "Confirmed definition: billed item amount - Item.valuation_rate + allocated channel/RTO costs. "
            "A computed value; needs a Script Report source. Not built as a plain chart."
        ),
    },
    {
        "name": "Monthly GST Liability vs ITC Available", "chart_type": "Sum", "document_type": "Sales Taxes and Charges",
        "based_on": "posting_date", "value_field": "tax_amount", "group_by": None, "timespan": "Last Year", "type": "Bar",
        "status": "NEEDS_SCRIPT",
        "definition": (
            "Confirmed basis: Sales Taxes and Charges (liability) vs Purchase Taxes and Charges (ITC). "
            "Two series from two doctypes; a Dashboard Chart uses one document type, so needs a script report. CA to confirm (D9)."
        ),
    },
]

SHORTCUTS = [
    {"label": "AI Proposed Changes", "type": "DocType", "link_to": "AI Proposed Changes"},
    {"label": "Wave Pick List", "type": "DocType", "link_to": "Wave Pick List"},
    {"label": "GSTR-1 / India Compliance", "type": "Page", "link_to": "GSTR-1"},
    {"label": "Bank OD Drawing Power", "type": "DocType", "link_to": "Bank OD Drawing Power"},
    {"label": "Return Inspection Log", "type": "DocType", "link_to": "Return Inspection Log"},
]


def custom_field_name(cf: dict) -> str:
    return f"{cf['dt']}-{cf['fieldname']}"


def build_plan() -> dict:
    """Plain documents only. NEEDS_SCRIPT cards and charts are listed in the plan but not saved or placed on the workspace."""
    docs: list[dict] = []
    cards = [c for c in NUMBER_CARDS if c["status"] != "NEEDS_SCRIPT"]
    charts = [c for c in CHARTS if c["status"] != "NEEDS_SCRIPT"]
    for card in NUMBER_CARDS:
        if card["status"] == "NEEDS_SCRIPT":
            docs.append({"doctype": "Number Card", "name": card["name"], "body": None,
                         "definition": card["definition"], "status": card["status"]})
            continue
        body = {
            "doctype": "Number Card", "name": card["name"], "label": card["label"], "type": "Document Type",
            "document_type": card["document_type"], "function": card["function"],
            "filters_json": json.dumps(card["filters"]), "is_public": 1,
        }
        docs.append({"doctype": "Number Card", "name": card["name"], "body": body,
                     "definition": card["definition"], "status": card["status"],
                     **({"age_filter": card["age_filter"]} if "age_filter" in card else {})})
    for chart in CHARTS:
        if chart["status"] == "NEEDS_SCRIPT":
            docs.append({"doctype": "Dashboard Chart", "name": chart["name"], "body": None,
                         "definition": chart["definition"], "status": chart["status"]})
            continue
        body = {
            "doctype": "Dashboard Chart", "name": chart["name"], "chart_name": chart["name"],
            "chart_type": chart["chart_type"], "document_type": chart["document_type"], "based_on": chart["based_on"],
            "timespan": chart["timespan"], "type": chart["type"], "is_public": 1,
        }
        if chart["value_field"]:
            body["value_based_on"] = chart["value_field"]
        if chart["group_by"]:
            body["group_by_based_on"] = chart["group_by"]
        docs.append({"doctype": "Dashboard Chart", "name": chart["name"], "body": body,
                     "definition": chart["definition"], "status": chart["status"]})
    content = [{"type": "number_card", "data": {"number_card_name": c["name"]}} for c in cards]
    content += [{"type": "chart", "data": {"chart_name": c["name"], "col": 12}} for c in charts]
    content += [{"type": "shortcut", "data": {"shortcut_name": s["label"], "col": 3}} for s in SHORTCUTS]
    docs.append({"doctype": "Workspace", "name": WORKSPACE, "body": {
        "doctype": "Workspace", "name": WORKSPACE, "label": WORKSPACE, "title": WORKSPACE, "public": 1,
        "content": json.dumps(content),
        "shortcuts": [{"label": s["label"], "type": s["type"], "link_to": s["link_to"]} for s in SHORTCUTS],
        "number_cards": [{"number_card_name": c["name"], "label": c["label"]} for c in cards],
        "charts": [{"chart_name": c["name"], "label": c["name"]} for c in charts],
    }, "definition": "Workspace layout.", "status": "UNVERIFIED"})
    custom_fields = [
        {"name": custom_field_name(cf), "action": "check_or_create", "body": {
            "doctype": "Custom Field", "name": custom_field_name(cf), "dt": cf["dt"], "fieldname": cf["fieldname"],
            "label": cf["label"], "fieldtype": cf["fieldtype"], **({"options": cf["options"]} if "options" in cf else {}),
        }} for cf in REQUIRED_CUSTOM_FIELDS
    ]
    return {"workspace": WORKSPACE, "generated_at": now_ist().isoformat(), "required_doctypes": REQUIRED_DOCTYPES,
            "custom_fields": custom_fields, "docs": docs}


def verify_doctypes(client: ErpClient) -> dict:
    return {dt: client.doctype_exists(dt) for dt in REQUIRED_DOCTYPES}


def ensure_custom_fields(plan: dict, client: ErpClient) -> list[dict]:
    """Create each missing Custom Field. Existing fields are left untouched."""
    report = []
    for cf in plan["custom_fields"]:
        if client.get_doc("Custom Field", cf["name"]) is not None:
            report.append({"name": cf["name"], "action": "present"})
        else:
            client.save_doc("Custom Field", cf["body"])
            report.append({"name": cf["name"], "action": "created"})
    return report


def apply_plan(plan: dict, client: ErpClient) -> dict:
    existence = verify_doctypes(client)
    missing = [dt for dt, ok in existence.items() if not ok]
    if missing:
        return {"status": "REFUSED", "reason": "doctypes missing on live ERP", "missing": missing, "exit_code": EXIT_REFUSED}
    field_report = ensure_custom_fields(plan, client)
    saved = []
    for doc in plan["docs"]:
        if doc["body"] is None:
            continue  # NEEDS_SCRIPT: not built yet
        result = client.save_doc(doc["doctype"], doc["body"])
        saved.append({"doctype": doc["doctype"], "name": result.get("name", doc["name"]), "status": doc["status"]})
    return {"status": "APPLIED", "custom_fields": field_report, "saved": saved, "doctypes_verified": existence}


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Create or update the Promoter Command Center workspace in ERPNext.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print the plan; make no ERP calls (default).")
    mode.add_argument("--apply", action="store_true", help="Verify custom fields and upsert the cards, charts and workspace.")
    parser.add_argument("--plan-out", type=Path, default=DEFAULT_STAGING_DIR / "dashboard_plan.json")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")

    plan = build_plan()
    args.plan_out.parent.mkdir(parents=True, exist_ok=True)
    args.plan_out.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    if not args.apply:
        summary = {
            "mode": "dry-run", "erp_calls": 0, "plan_written_to": str(args.plan_out),
            "custom_fields_to_check_or_create": [c["name"] for c in plan["custom_fields"]],
            "docs": [{"doctype": d["doctype"], "name": d["name"], "status": d["status"]} for d in plan["docs"]],
            "needs_script": [d["name"] for d in plan["docs"] if d["status"] == "NEEDS_SCRIPT"],
            "unverified_note": "Doctype and field names are Frappe v15 assumptions until checked on the live ERP.",
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    try:
        result = apply_plan(plan, ErpClient.from_env())
    except (ErpError, OSError) as exc:
        print(json.dumps({"status": "FAILED", "reason": str(exc)}, indent=2))
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(result.get("exit_code", 0)) if result["status"] == "REFUSED" else 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
