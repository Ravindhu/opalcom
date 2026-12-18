"""Create or update the ERPNext workspace "Promoter Command Center" (idempotent).

  python3 scripts/setup_promoter_dashboard.py --dry-run   # default: print the plan, make NO ERP calls
  python3 scripts/setup_promoter_dashboard.py --apply     # upsert Number Cards, Dashboard Charts and the Workspace

Apply is a setup write to ERPNext metadata only. It does not touch sales, stock, prices, POs or bank data.
Apply refuses (exit 3) if any doctype the plan relies on is missing on the live ERP.

Every field name and doctype below is a Frappe v15 assumption that has NOT been verified against the live ERP
from this repo. The plan marks each one UNVERIFIED. Definitions marked OWNER-CONFIRM need the owner's sign-off.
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

# Doctypes the plan relies on. Custom fields (custom_*) come from DATABASE.md.
REQUIRED_DOCTYPES = [
    "AI Proposed Changes", "Sales Order", "Sales Invoice", "Purchase Invoice", "Supplier",
    "Wave Pick List", "Bank OD Drawing Power", "Return Inspection Log", "Number Card", "Dashboard Chart", "Workspace",
]

NUMBER_CARDS = [
    {
        "name": "Today's Net Orders", "label": "Today's Net Orders", "document_type": "Sales Order",
        "function": "Count", "filters": [["Sales Order", "docstatus", "=", 1], ["Sales Order", "transaction_date", "=", "Today"]],
        "definition": "Submitted Sales Orders dated today. OWNER-CONFIRM: 'net' may need cancellations and returns removed.",
    },
    {
        "name": "Pending AI Approvals", "label": "Pending AI Approvals", "document_type": "AI Proposed Changes",
        "function": "Count", "filters": [["AI Proposed Changes", "status", "=", "PENDING"]],
        "definition": "AI Proposed Changes waiting for the promoter.",
    },
    {
        "name": "MSME 43B(h) Invoices Due (<40 Days)", "label": "MSME 43B(h) Invoices Due (<40 Days)", "document_type": "Purchase Invoice",
        "function": "Count", "filters": [["Purchase Invoice", "outstanding_amount", ">", 0], ["Purchase Invoice", "posting_date", ">=", "Last 40 Days"]],
        "definition": "OWNER-CONFIRM: unpaid Purchase Invoices from Micro/Small Udyam suppliers aged under 40 days. The live card also needs the supplier msme filter and the acceptance-date rule from CLAUDE.md §3A(5).",
    },
    {
        "name": "Overdue Dispatch SLAs", "label": "Overdue Dispatch SLAs", "document_type": "Sales Order",
        "function": "Count", "filters": [["Sales Order", "docstatus", "=", 1], ["Sales Order", "delivery_status", "=", "Not Delivered"], ["Sales Order", "delivery_date", "<", "Today"]],
        "definition": "OWNER-CONFIRM: submitted Sales Orders past their delivery date and not yet delivered.",
    },
]

CHARTS = [
    {
        "name": "Channel-Wise Daily Sales (last 30 days)", "chart_type": "Sum", "document_type": "Sales Invoice",
        "based_on": "posting_date", "value_field": "grand_total", "group_by": "custom_channel", "timespan": "Last Month", "type": "Line",
        "definition": "Daily sales split by channel. UNVERIFIED: custom_channel is not in DATABASE.md.",
    },
    {
        "name": "Top & Bottom SKUs by Net Margin", "chart_type": "Custom", "document_type": "Sales Invoice Item",
        "based_on": "transaction_date", "value_field": "custom_net_margin_pct", "group_by": "item_code", "timespan": "Last Quarter", "type": "Bar",
        "definition": "OWNER-CONFIRM: net margin definition. Needs a Script Report source. Left as a Custom chart placeholder.",
    },
    {
        "name": "Monthly GST Liability vs ITC Available", "chart_type": "Sum", "document_type": "GL Entry",
        "based_on": "posting_date", "value_field": "credit", "group_by": "account", "timespan": "Last Year", "type": "Bar",
        "definition": "UNVERIFIED: liability and ITC must be filtered by GST accounts. CA to confirm (D9).",
    },
]

SHORTCUTS = [
    {"label": "AI Proposed Changes", "type": "DocType", "link_to": "AI Proposed Changes"},
    {"label": "Wave Pick List", "type": "DocType", "link_to": "Wave Pick List"},
    {"label": "GSTR-1 / India Compliance", "type": "Page", "link_to": "GSTR-1"},
    {"label": "Bank OD Drawing Power", "type": "DocType", "link_to": "Bank OD Drawing Power"},
    {"label": "Return Inspection Log", "type": "DocType", "link_to": "Return Inspection Log"},
]


def build_plan() -> dict:
    docs: list[dict] = []
    for card in NUMBER_CARDS:
        docs.append({"doctype": "Number Card", "name": card["name"], "body": {
            "doctype": "Number Card", "name": card["name"], "label": card["label"], "type": "Document Type",
            "document_type": card["document_type"], "function": card["function"],
            "filters_json": json.dumps(card["filters"]), "is_public": 1,
        }, "definition": card["definition"], "status": "UNVERIFIED"})
    for chart in CHARTS:
        docs.append({"doctype": "Dashboard Chart", "name": chart["name"], "body": {
            "doctype": "Dashboard Chart", "name": chart["name"], "chart_name": chart["name"],
            "chart_type": chart["chart_type"], "document_type": chart["document_type"], "based_on": chart["based_on"],
            "value_based_on": chart["value_field"], "group_by_based_on": chart["group_by"],
            "timespan": chart["timespan"], "type": chart["type"], "is_public": 1,
        }, "definition": chart["definition"], "status": "UNVERIFIED"})
    content = [{"type": "number_card", "data": {"number_card_name": c["name"]}} for c in NUMBER_CARDS]
    content += [{"type": "chart", "data": {"chart_name": c["name"], "col": 12}} for c in CHARTS]
    content += [{"type": "shortcut", "data": {"shortcut_name": s["label"], "col": 3}} for s in SHORTCUTS]
    docs.append({"doctype": "Workspace", "name": WORKSPACE, "body": {
        "doctype": "Workspace", "name": WORKSPACE, "label": WORKSPACE, "title": WORKSPACE, "public": 1,
        "content": json.dumps(content),
        "shortcuts": [{"label": s["label"], "type": s["type"], "link_to": s["link_to"]} for s in SHORTCUTS],
        "number_cards": [{"number_card_name": c["name"], "label": c["label"]} for c in NUMBER_CARDS],
        "charts": [{"chart_name": c["name"], "label": c["name"]} for c in CHARTS],
    }, "definition": "Workspace layout.", "status": "UNVERIFIED"})
    return {"workspace": WORKSPACE, "generated_at": now_ist().isoformat(), "required_doctypes": REQUIRED_DOCTYPES, "docs": docs}


def verify_doctypes(client: ErpClient) -> dict:
    return {dt: client.doctype_exists(dt) for dt in REQUIRED_DOCTYPES}


def apply_plan(plan: dict, client: ErpClient) -> dict:
    existence = verify_doctypes(client)
    missing = [dt for dt, ok in existence.items() if not ok]
    if missing:
        return {"status": "REFUSED", "reason": "doctypes missing on live ERP", "missing": missing, "exit_code": EXIT_REFUSED}
    saved = []
    for doc in plan["docs"]:
        result = client.save_doc(doc["doctype"], doc["body"])
        saved.append({"doctype": doc["doctype"], "name": result.get("name", doc["name"])})
    return {"status": "APPLIED", "saved": saved, "doctypes_verified": existence}


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Create or update the Promoter Command Center workspace in ERPNext.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print the plan; make no ERP calls (default).")
    mode.add_argument("--apply", action="store_true", help="Upsert the cards, charts and workspace in ERPNext.")
    parser.add_argument("--plan-out", type=Path, default=DEFAULT_STAGING_DIR / "dashboard_plan.json")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")

    plan = build_plan()
    args.plan_out.parent.mkdir(parents=True, exist_ok=True)
    args.plan_out.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    if not args.apply:
        summary = {"mode": "dry-run", "erp_calls": 0, "plan_written_to": str(args.plan_out),
                   "docs": [{"doctype": d["doctype"], "name": d["name"], "status": d["status"]} for d in plan["docs"]],
                   "unverified_note": "All doctypes and fields are Frappe v15 assumptions until checked on the live ERP."}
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
