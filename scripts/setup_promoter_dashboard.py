"""Create or update the ERPNext workspace "Promoter Command Center" (idempotent).

  python3 scripts/setup_promoter_dashboard.py --dry-run   # default: print the plan and validate report SQL; NO ERP calls
  python3 scripts/setup_promoter_dashboard.py --apply     # verify doctypes and custom fields, create missing custom fields,
                                                          # upsert Query Reports, Number Cards, Dashboard Charts and the Workspace

Apply writes ERPNext metadata only: Custom Field definitions (created only when missing), Query Report definitions
(read-only SELECT statements), Number Cards, Dashboard Charts and the Workspace. It does not touch sales, stock,
prices, POs or bank data. Apply refuses (exit 3) if any required doctype is missing on the live ERP.

Confirmed definitions (owner, 2026-12-18), recorded in context.md section 1:
  Today's Net Orders          Sales Order, docstatus=1, status not in (Cancelled, Closed), transaction_date = Today
  MSME Invoices Aged 30-45 Days  Purchase Invoice, docstatus=1, outstanding > 0, age 30-45 days measured from
                              COALESCE(custom_acceptance_date, posting_date); Supplier msme type Micro/Small
  Overdue Dispatch SLAs       Sales Order, docstatus=1, per_delivered < 100, delivery_date <= Today
  SKU Gross Margin            billed amount - qty x valuation_rate (pre-marketplace fees; true net margin replaces it later)
  Provisional GST vs ITC      Sales Taxes and Charges (output) vs Purchase Taxes and Charges (ITC), GST accounts only;
                              provisional book totals, awaiting GSTR-2B and CA sign-off (D9)

Every doctype, field and SQL statement here is a Frappe v15 / MariaDB assumption that has NOT been run against the
live ERP from this repo. The plan marks them UNVERIFIED. CA sign-off (D9) is pending for the GST report.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from erpnext_client import ErpClient, ErpError

WORKSPACE = "Promoter Command Center"
EXIT_REFUSED = 3
FORBIDDEN_SQL = re.compile(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REPLACE|CALL|SET)\b", re.IGNORECASE)

# Doctypes the plan relies on.
REQUIRED_DOCTYPES = [
    "AI Proposed Changes", "Sales Order", "Sales Invoice", "Sales Invoice Item", "Purchase Invoice", "Supplier", "Item",
    "Sales Taxes and Charges", "Purchase Taxes and Charges",
    "Wave Pick List", "Bank OD Drawing Power", "Return Inspection Log",
    "Report", "Number Card", "Dashboard Chart", "Workspace", "Custom Field",
]

# Custom fields from DATABASE.md. Checked before any dashboard write; created only when missing.
REQUIRED_CUSTOM_FIELDS = [
    {"dt": "Sales Order", "fieldname": "custom_channel", "label": "Channel", "fieldtype": "Data"},
    {"dt": "Supplier", "fieldname": "custom_msme_type", "label": "MSME Type", "fieldtype": "Select",
     "options": "\nMicro\nSmall\nMedium\nNon-MSME"},
    {"dt": "Supplier", "fieldname": "custom_udyam_no", "label": "Udyam No", "fieldtype": "Data"},
    {"dt": "Item", "fieldname": "custom_campaign_deal_lock", "label": "Campaign Deal Lock", "fieldtype": "Check"},
    {"dt": "Purchase Invoice", "fieldname": "custom_acceptance_date", "label": "Acceptance Date", "fieldtype": "Date"},
]

MSME_REPORT = "MSME Invoices Aged 30-45 Days"
MARGIN_REPORT = "SKU Gross Margin (Pre-Marketplace Fees)"
GST_REPORT = "Provisional Book Output GST vs ITC"
GST_SUBTITLE = "Provisional Book Output GST vs. Purchase ITC (Awaiting GSTR-2B & CA Sign-Off)"

# Read-only Query Reports. MSME age uses custom_acceptance_date when recorded, else posting_date (CLAUDE.md §3A(5)).
REPORTS = [
    {
        "report_name": MSME_REPORT, "ref_doctype": "Purchase Invoice",
        "definition": (
            "Unpaid submitted Purchase Invoices aged 30-45 days from Micro/Small suppliers. Age runs from "
            "custom_acceptance_date when recorded, otherwise posting_date (CLAUDE.md 3A(5); CA to confirm under D9)."
        ),
        "sql": (
            "SELECT p.name AS invoice, p.supplier AS supplier, s.custom_msme_type AS msme_type, "
            "p.posting_date AS posting_date, p.custom_acceptance_date AS acceptance_date, "
            "COALESCE(p.custom_acceptance_date, p.posting_date) AS reference_date, "
            "DATEDIFF(CURDATE(), COALESCE(p.custom_acceptance_date, p.posting_date)) AS age_days, "
            "p.outstanding_amount AS outstanding_amount "
            "FROM `tabPurchase Invoice` p "
            "JOIN `tabSupplier` s ON s.name = p.supplier "
            "WHERE p.docstatus = 1 AND p.outstanding_amount > 0 AND s.custom_msme_type IN ('Micro', 'Small') "
            "AND DATEDIFF(CURDATE(), COALESCE(p.custom_acceptance_date, p.posting_date)) BETWEEN 30 AND 45 "
            "ORDER BY age_days DESC"
        ),
    },
    {
        "report_name": MARGIN_REPORT, "ref_doctype": "Sales Invoice Item",
        "definition": (
            "Last 90 days, submitted Sales Invoices. Gross margin = billed amount - qty x Item.valuation_rate, before "
            "marketplace fees. This is NOT net contribution margin. True net margin replaces it once settlement reconciliation "
            "populates custom_channel_fee_allocated and custom_rto_loss_allocated."
        ),
        "sql": (
            "SELECT i.item_code AS item_code, SUM(i.base_net_amount) AS billed_amount, "
            "SUM(i.qty * COALESCE(it.valuation_rate, 0)) AS cogs, "
            "SUM(i.base_net_amount) - SUM(i.qty * COALESCE(it.valuation_rate, 0)) AS gross_contribution, "
            "ROUND((SUM(i.base_net_amount) - SUM(i.qty * COALESCE(it.valuation_rate, 0))) "
            "/ NULLIF(SUM(i.base_net_amount), 0) * 100, 2) AS margin_pct "
            "FROM `tabSales Invoice Item` i "
            "JOIN `tabSales Invoice` p ON p.name = i.parent "
            "JOIN `tabItem` it ON it.name = i.item_code "
            "WHERE p.docstatus = 1 AND p.posting_date >= DATE_SUB(CURDATE(), INTERVAL 90 DAY) "
            "GROUP BY i.item_code ORDER BY margin_pct DESC"
        ),
    },
    {
        "report_name": GST_REPORT, "ref_doctype": "Sales Invoice",
        "definition": (
            "Provisional book totals: output GST (Sales Taxes and Charges, GST accounts) vs purchase ITC (Purchase Taxes and "
            "Charges, GST accounts). Not GSTR-3B liability. Input credit eligibility (blocked credits, reversals) is NOT modelled. "
            "Awaiting GSTR-2B reconciliation and CA sign-off (D9)."
        ),
        "sql": (
            "SELECT m.month AS month, "
            "COALESCE(SUM(CASE WHEN m.src = 'output' THEN m.amount END), 0) AS output_gst, "
            "COALESCE(SUM(CASE WHEN m.src = 'itc' THEN m.amount END), 0) AS itc_available "
            "FROM ("
            "SELECT CONCAT(YEAR(p.posting_date), '-', LPAD(MONTH(p.posting_date), 2, '0')) AS month, "
            "t.tax_amount AS amount, 'output' AS src "
            "FROM `tabSales Taxes and Charges` t JOIN `tabSales Invoice` p ON p.name = t.parent "
            "WHERE p.docstatus = 1 AND t.parenttype = 'Sales Invoice' AND LOCATE('GST', t.account_head) > 0 "
            "UNION ALL "
            "SELECT CONCAT(YEAR(p.posting_date), '-', LPAD(MONTH(p.posting_date), 2, '0')) AS month, "
            "t.tax_amount AS amount, 'itc' AS src "
            "FROM `tabPurchase Taxes and Charges` t JOIN `tabPurchase Invoice` p ON p.name = t.parent "
            "WHERE p.docstatus = 1 AND t.parenttype = 'Purchase Invoice' AND LOCATE('GST', t.account_head) > 0"
            ") m GROUP BY m.month ORDER BY m.month"
        ),
    },
]

NUMBER_CARDS = [
    {
        "name": "Today's Net Orders", "label": "Today's Net Orders", "type": "Document Type",
        "document_type": "Sales Order", "function": "Count",
        "filters": [["Sales Order", "docstatus", "=", 1],
                    ["Sales Order", "status", "not in", ["Cancelled", "Closed"]],
                    ["Sales Order", "transaction_date", "=", "Today"]],
        "definition": "Submitted Sales Orders dated today, excluding Cancelled and Closed.",
    },
    {
        "name": "Pending AI Approvals", "label": "Pending AI Approvals", "type": "Document Type",
        "document_type": "AI Proposed Changes", "function": "Count",
        "filters": [["AI Proposed Changes", "status", "=", "PENDING"]],
        "definition": "AI Proposed Changes waiting for the promoter.",
    },
    {
        "name": MSME_REPORT, "label": MSME_REPORT, "type": "Report",
        "report_name": MSME_REPORT, "function": "Count", "report_field": "invoice",
        "definition": "Row count of the MSME aged-invoice report.",
    },
    {
        "name": "Overdue Dispatch SLAs", "label": "Overdue Dispatch SLAs", "type": "Document Type",
        "document_type": "Sales Order", "function": "Count",
        "filters": [["Sales Order", "docstatus", "=", 1], ["Sales Order", "per_delivered", "<", 100],
                    ["Sales Order", "delivery_date", "<=", "Today"]],
        "definition": "Submitted Sales Orders not fully delivered on or before today.",
    },
]

CHARTS = [
    {
        "name": "Channel-Wise Daily Sales (last 30 days)", "chart_type": "Sum", "type": "Line",
        "document_type": "Sales Invoice", "based_on": "posting_date", "value_field": "grand_total",
        "group_by": "custom_channel", "timespan": "Last Month",
        "definition": "Daily sales split by channel. Depends on Sales Order.custom_channel carried to Sales Invoice in the build.",
    },
    {
        "name": MARGIN_REPORT, "chart_type": "Report", "type": "Bar", "report_name": MARGIN_REPORT,
        "x_field": "item_code", "y_fields": ["margin_pct"],
        "subtitle": "SKU Gross Margin before marketplace fees (interim; replaced by true net margin after settlement reconciliation)",
        "definition": "SKU gross margin from the Query Report. Marketplace fees and RTO losses not yet included.",
    },
    {
        "name": GST_REPORT, "chart_type": "Report", "type": "Bar", "report_name": GST_REPORT,
        "x_field": "month", "y_fields": ["output_gst", "itc_available"], "subtitle": GST_SUBTITLE,
        "definition": "Provisional book output GST vs purchase ITC from the Query Report. Not GSTR-3B liability; CA to confirm (D9).",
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


def validate_report_sql(sql: str) -> list[str]:
    """Local safety check: read-only SELECT, one statement, no write keywords. Does not execute SQL."""
    issues = []
    text = sql.strip()
    if not text.upper().startswith("SELECT"):
        issues.append("report SQL must start with SELECT")
    if ";" in text:
        issues.append("report SQL must be a single statement (no ';')")
    match = FORBIDDEN_SQL.search(text)
    if match:
        issues.append(f"report SQL contains forbidden keyword {match.group(0).upper()}")
    return issues


def build_plan() -> dict:
    docs: list[dict] = []
    for rep in REPORTS:
        docs.append({"doctype": "Report", "name": rep["report_name"], "definition": rep["definition"],
                     "status": "UNVERIFIED", "sql_issues": validate_report_sql(rep["sql"]),
                     "body": {"doctype": "Report", "name": rep["report_name"], "report_name": rep["report_name"],
                              "ref_doctype": rep["ref_doctype"],
                              "report_type": "Query Report", "is_standard": "No", "module": "Accounts",
                              "query": rep["sql"], "disabled": 0}})
    for card in NUMBER_CARDS:
        body = {"doctype": "Number Card", "name": card["name"], "label": card["label"], "type": card["type"],
                "function": card["function"], "is_public": 1}
        if card["type"] == "Report":
            body.update({"report_name": card["report_name"], "report_field": card["report_field"]})
        else:
            body.update({"document_type": card["document_type"], "filters_json": json.dumps(card["filters"])})
        docs.append({"doctype": "Number Card", "name": card["name"], "body": body,
                     "definition": card["definition"], "status": "UNVERIFIED"})
    for chart in CHARTS:
        body = {"doctype": "Dashboard Chart", "name": chart["name"], "chart_name": chart["name"],
                "chart_type": chart["chart_type"], "type": chart["type"], "is_public": 1, "timespan": chart.get("timespan", "Last Year")}
        if chart.get("subtitle"):
            body["subtitle"] = chart["subtitle"]  # field name UNVERIFIED against live ERP
        if chart["chart_type"] == "Report":
            body.update({"report_name": chart["report_name"], "x_field": chart["x_field"],
                         "y_axis": [{"y_field": f} for f in chart["y_fields"]]})
        else:
            body.update({"document_type": chart["document_type"], "based_on": chart["based_on"],
                         "value_based_on": chart["value_field"], "group_by_based_on": chart["group_by"]})
        docs.append({"doctype": "Dashboard Chart", "name": chart["name"], "body": body,
                     "definition": chart["definition"], "status": "UNVERIFIED"})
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
    if any(d["sql_issues"] for d in plan["docs"] if d["doctype"] == "Report"):
        return {"status": "REFUSED", "reason": "report SQL failed the local safety check", "exit_code": EXIT_REFUSED}
    existence = verify_doctypes(client)
    missing = [dt for dt, ok in existence.items() if not ok]
    if missing:
        return {"status": "REFUSED", "reason": "doctypes missing on live ERP", "missing": missing, "exit_code": EXIT_REFUSED}
    field_report = ensure_custom_fields(plan, client)
    saved = []
    for doc in plan["docs"]:
        result = client.save_doc(doc["doctype"], doc["body"])
        saved.append({"doctype": doc["doctype"], "name": result.get("name", doc["name"])})
    return {"status": "APPLIED", "custom_fields": field_report, "saved": saved, "doctypes_verified": existence}


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Create or update the Promoter Command Center workspace in ERPNext.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print the plan and validate report SQL; make no ERP calls (default).")
    mode.add_argument("--apply", action="store_true", help="Verify doctypes and fields, then upsert reports, cards, charts and workspace.")
    parser.add_argument("--plan-out", type=Path, default=DEFAULT_STAGING_DIR / "dashboard_plan.json")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")

    plan = build_plan()
    args.plan_out.parent.mkdir(parents=True, exist_ok=True)
    args.plan_out.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    if not args.apply:
        summary = {
            "mode": "dry-run", "erp_calls": 0, "plan_written_to": str(args.plan_out),
            "reports": [{"name": d["name"], "sql_issues": d["sql_issues"]} for d in plan["docs"] if d["doctype"] == "Report"],
            "custom_fields_to_check_or_create": [c["name"] for c in plan["custom_fields"]],
            "docs": [{"doctype": d["doctype"], "name": d["name"], "status": d["status"]} for d in plan["docs"]],
            "unverified_note": "Doctype, field, report and SQL assumptions are not run against the live ERP.",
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
