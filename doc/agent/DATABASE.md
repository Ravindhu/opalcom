# DATABASE.md — Opalcom Data Model

| Field | Value |
| :--- | :--- |
| Status | Draft v1 |
| Date | 2026-12-18 |
| Source of truth for | ERPNext DocTypes used, custom fields, custom DocTypes, constraints, indexes, sensitive-data handling, migrations, backups |
| Depends on | `PRD.md`, `ARCHITECTURE.md` |

---

## 1. Technology

- **Engine:** MariaDB, managed by Frappe.
- **Model layer:** ERPNext DocTypes. Frappe generates the tables, columns and indexes from DocType definitions.
- **Rule:** we do **not** hand-design SQL tables for business data. We design *DocType changes* (custom fields and custom DocTypes) and let Frappe build the schema. Table and column names in this file are ERPNext's generated names, shown for reference.

## 2. Standard ERPNext DocTypes Used

| DocType | Use | Notes |
| :--- | :--- | :--- |
| Company | One company record; GSTIN, PAN, TAN, address | Primary entity |
| Address (GSTIN branches) | One per GST registration (Tamil Nadu, Karnataka, Maharashtra, Haryana) | Linked to Company; drives place of supply |
| Warehouse | `Main Warehouse - TN`, `Amazon FBA - <State>`, `Flipkart FBF - <State>`, `Returns Quarantine / QC - TN` | Bin locations as child records or naming convention `RACK-A1`…`RACK-D4` |
| Item | 30 active SKUs and virtual bundles | Custom fields in §3.1 |
| Item Price / Price List | Retail, Marketplace, Wholesale Tier 1, Wholesale Tier 2 | |
| Item Barcode | EAN/UPC per SKU | |
| Batch | FEFO items | Only where expiry applies |
| Serial No | Warranty items | Only where serialised |
| Bin / Stock Ledger Entry | Stock by warehouse | Read-only for scripts |
| Stock Entry | Transfers between states; BOM consumption | Material Transfer must not create a taxable sale |
| BOM | Packaging BOM per SKU (box, flyer, label) | Auto-consumed at pick |
| Pricing Rule | Promotional rules | Margin check before activation |
| Coupon Code | Customer coupons | Margin check before creation |
| Customer | B2C customers and B2B accounts | Minimal personal data; see §7 |
| Sales Order / Sales Invoice | Orders and invoices | Post-filing lock enforced |
| Credit Note | Returns and marketplace adjustments | |
| Delivery Note | Dispatch record | |
| Supplier | Vendors | Custom fields in §3.2 |
| Purchase Order / Purchase Invoice | Procurement | |
| Payment Entry | Supplier and customer payments | |
| Journal Entry | TCS, TDS, fee accruals, reversals | |
| Bank Account | Current account and OD/CC account | Account numbers masked (§7) |
| Bank Transaction | Imported bank statement lines | Keyed on bank reference |
| Tax Withholding Category | `Section 194C` (1%/2%), `Section 194J` (10%), `Section 194-O` | |
| Tax Category | Section 52 TCS recovery ledger | |
| Account | TCS receivable, 194-O receivable, gateway fee, GST ITC | Chart of accounts per CA |
| Accounting Period | Monthly closing | Closed periods block edits |
| User / Role | Staff RBAC | §8 |

## 3. Custom Fields

### 3.1 Item

| Field | Type | Required | Purpose |
| :--- | :--- | :--- | :--- |
| `custom_min_margin_pct` | Percent | Yes (live SKUs) | Margin floor; default 25 from `context.md` |
| `custom_campaign_deal_lock` | Check | Yes, default 0 | When 1, no price change and no stackable coupon |
| `custom_hero_sku` | Check | No | Top-5 hero flag for auto-draft POs |
| `custom_packed_weight_g` | Int | Yes | Packed weight for weight disputes |
| `custom_volumetric_dims_cm` | Data | Yes | L×W×H for volumetric weight |
| `custom_amazon_title`, `custom_flipkart_title`, `custom_meesho_title` | Data | No | Channel titles |
| `custom_amazon_bullets` | Long Text | No | Five bullets, max 200 characters each |
| `custom_backend_keywords` | Data | No | Amazon backend terms, under 249 bytes, no commas |
| `custom_listing_status` | Select | No | Draft, Live, Suppressed, Retired |
| `custom_batch_tracked` / `custom_serial_tracked` | Check | No | Tracking flags for FEFO and warranty |

**Constraint:** `custom_min_margin_pct` between 0 and 100. `custom_backend_keywords` validated for byte length and comma absence.

### 3.2 Supplier

| Field | Type | Required | Purpose |
| :--- | :--- | :--- | :--- |
| `custom_msme_type` | Select: Micro, Small, Medium, Non-MSME | Yes | Drives 43B(h) priority |
| `custom_udyam_no` | Data | Yes if MSME | Format validated |
| `custom_lead_time_days` | Int | No | Reorder planning |

**Constraint:** if `custom_msme_type` is Micro, Small or Medium, `custom_udyam_no` is required.

### 3.3 Sales Invoice / Purchase Invoice

| Field | Type | Purpose |
| :--- | :--- | :--- |
| `custom_channel` | Select: Amazon, Flipkart, Meesho, Webstore, B2B | Channel of sale |
| `custom_channel_order_id` | Data, unique per channel | Idempotency key (see §5) |
| `custom_tcs_amount` | Currency | Section 52 TCS collected |
| `custom_194o_amount` | Currency | Section 194-O deducted by operator |

## 4. Custom DocTypes

### 4.1 AI Proposed Changes

Every AI or script-generated write goes through this DocType.

| Field | Type | Required | Notes |
| :--- | :--- | :--- | :--- |
| `name` | Autoname | Yes | `APC-.YYYY.-.#####` |
| `source_skill` | Data | Yes | Skill or script that created it |
| `run_id` | Data | Yes | Links to AI Run Log |
| `action_type` | Select | Yes | `ORDER_IMPORT`, `TDS_CHALLAN`, `AP_BATCH`, `PRICE_CHANGE`, `COUPON_CREATE`, `PO_CREATE`, `CLAIM_SUBMIT`, `WEIGHT_DISPUTE`, `LISTING_UPDATE`, `CLEARANCE`, `OTHER` |
| `target_doctype` | Link (DocType) | Yes | |
| `target_name` | Dynamic Link | No | Null for creations |
| `payload` | JSON | Yes | Exact change to apply |
| `before_json` | JSON | No | Snapshot for diff |
| `diff_html` | Text | No | Human-readable diff |
| `margin_impact_pct` | Percent | No | Computed by margin simulator |
| `deadline_at` | Datetime | No | For claims and filings |
| `status` | Select | Yes | `PENDING`, `APPROVED`, `REJECTED`, `APPLIED`, `FAILED`, `EXPIRED` |
| `requested_by` | Link (User) | Yes | Integration user |
| `approved_by` | Link (User) | No | Must differ from `requested_by` |
| `approved_at` | Datetime | No | |
| `applied_at` | Datetime | No | |
| `failure_reason` | Text | No | |
| `payload_hash` | Data | Yes | SHA-256 of payload; executor re-checks before apply |

**State machine**

```
PENDING ──approve──► APPROVED ──apply ok──► APPLIED
   │                    │
   │                    └──apply error──► FAILED
   ├──reject──► REJECTED
   └──past deadline──► EXPIRED
```

**Rules**

- `APPROVED` → `APPLIED` only through `apply_approved.py`.
- An approved record whose `payload_hash` no longer matches the stored payload must not apply.
- `EXPIRED` is automatic when `deadline_at` passes without approval, and raises a digest line.

### 4.2 AI Run Log

| Field | Type | Purpose |
| :--- | :--- | :--- |
| `run_id` | Data, unique | Groups all records from one job |
| `skill` | Data | |
| `model` | Data | Model ID actually used |
| `input_tokens`, `output_tokens` | Int | |
| `cost_inr` | Currency | Computed from rate in governor config |
| `started_at`, `ended_at` | Datetime | |
| `status` | Select | `OK`, `PARTIAL`, `FAILED`, `HALTED_CAP` |

### 4.3 Channel Order Map

Maps external channel orders to ERPNext documents.

| Field | Type | Constraint |
| :--- | :--- | :--- |
| `channel` | Select | Required |
| `channel_order_id` | Data | Required; unique with `channel` |
| `sales_order` / `sales_invoice` | Link | |
| `status` | Select | `RECEIVED`, `HELD_COD`, `CONFIRMED`, `PACKED`, `DISPATCHED`, `RTO`, `DELIVERED`, `CANCELLED` |
| `cod_confirmed_at` | Datetime | |
| `awb` | Data | Unique per courier |

### 4.4 Claim

| Field | Type | Notes |
| :--- | :--- | :--- |
| `claim_type` | Select | `SAFE_T`, `SPF`, `MEESHO_WRONG_DAMAGED`, `WEIGHT_DISPUTE`, `POA_APPEAL` |
| `channel` | Select | |
| `reference` | Data | Marketplace case or return ID |
| `deadline_at` | Datetime | Required |
| `evidence_links` | Table (EvidenceLink) | MinIO object keys, not public URLs |
| `status` | Select | `OPEN`, `DRAFTED`, `SUBMITTED`, `WON`, `LOST`, `EXPIRED` |

**Index:** `(status, deadline_at)`.

### 4.5 Marketplace Rate Card

| Field | Type | Notes |
| :--- | :--- | :--- |
| `channel` | Select | Amazon, Flipkart, Meesho |
| `version` | Data | e.g., `2026-12-01` |
| `effective_from` | Date | Required |
| `effective_to` | Date | Null while current |
| `rates_json` | JSON | Mirrors `data/rate_cards/<channel>_fees.json` |

**Constraint:** no overlapping effective ranges per channel.

### 4.6 Drawing Power Statement

| Field | Type | Notes |
| :--- | :--- | :--- |
| `as_of_date` | Date | |
| `bank_account` | Link | |
| `inventory_value_paid` | Currency | |
| `receivables_under_90_days` | Currency | |
| `unpaid_creditors` | Currency | |
| `eligible_dp` | Currency | Computed with hair-cuts from `context.md` |
| `status` | Select | `DRAFT`, `CA_REVIEWED`, `SUBMITTED` |

### 4.7 Return Record

| Field | Type | Notes |
| :--- | :--- | :--- |
| `channel_return_id` | Data | Unique per channel |
| `sales_invoice` | Link | |
| `qc_status` | Select | `QUARANTINED`, `GOOD`, `DAMAGED`, `WRONG_ITEM`, `FRAUD_SUSPECTED` |
| `evidence_links` | Table | Unboxing video and weight photo |
| `restock_entry` | Link (Stock Entry) | Only if `GOOD` |

### 4.8 Cycle Count Session

| Field | Type | Notes |
| :--- | :--- | :--- |
| `count_date` | Date | Friday or rotation date |
| `warehouse` | Link | |
| `lines` | Table | Item, bin, counted qty; system qty hidden from packers |
| `variance_pct` | Percent | Computed; flag above 0.5% |
| `status` | Select | `OPEN`, `SUBMITTED`, `RECONCILED` |

## 5. Relationships (summary ER)

```
Company ─1──* Address (GSTIN branch)
Company ─1──* Warehouse ─*──* Bin
Item ─1──* Item Price ;  Item ─1──* Item Barcode ;  Item ─1──* BOM (packaging)
Sales Invoice ─*──1 Customer
Sales Invoice ─1──* Sales Invoice Item ─*──1 Item
Channel Order Map ─*──1 Sales Invoice          (unique: channel + channel_order_id)
Supplier ─1──* Purchase Invoice ─1──* Payment Entry
Bank Account ─1──* Bank Transaction ─*──0..1 Payment Entry / Sales Invoice
AI Proposed Changes ─*──0..1 target (Dynamic Link)
AI Proposed Changes ─*──1 AI Run Log
Claim ─*──* EvidenceLink (MinIO key)
Return Record ─*──1 Sales Invoice
Cycle Count Session ─1──* lines ─*──1 Item
```

## 6. Constraints & Validation

| Rule | Where enforced |
| :--- | :--- |
| Unique `(channel, channel_order_id)` | Frappe unique index on Channel Order Map and on Sales Invoice custom field |
| Unique `awb` per courier | Frappe unique index |
| `custom_min_margin_pct` 0–100 | Field validation |
| Margin ≥ floor before approval | `AI Proposed Changes` validate hook; re-check at apply |
| Deal-locked item cannot change price or join a stackable coupon | Pricing Rule / Coupon validate hook; re-check at apply |
| Filed GST period: no edit, cancel or backdate | ERPNext "Restrict Changes to Transactions After Filing" plus validate hook |
| Closed accounting period: no edit | Accounting Period closing |
| Requester ≠ approver | `AI Proposed Changes` validate hook |
| MSME supplier requires Udyam number | Supplier validate hook |
| Claim requires deadline | Claim field `reqd` |
| No deletes on submitted documents | Frappe default; enforce for custom DocTypes |

## 7. Sensitive Data Handling

| Data | Stored? | Handling |
| :--- | :--- | :--- |
| GSTIN, PAN, TAN | Yes (required for filings) | Restricted to Owner and CA roles |
| Bank account number | Yes, in Bank Account | Store full number only where ERPNext requires it; display masked (last four digits) everywhere else |
| Card numbers | **Never** | Gateway tokenises; the system stores gateway reference IDs only |
| Customer phone / email | Yes, for orders | Masked in list views for packer role; never sent to LLM |
| Customer address | Yes, for shipping | Packer role sees it; LLM does not |
| Passwords, API secrets | **Never in DB** | Environment file only |
| Government IDs, caste, immigration status, health data | **Never** | Not part of this system's scope |
| Evidence videos and photos | MinIO | Private buckets; access via short-lived signed URLs |

**LLM data minimisation:** before any AI call, the calling script strips the fields above and passes order IDs, SKU codes, amounts and dates only.

## 8. Ownership & Authorization

- Every custom DocType has `owner` and a permission matrix per role.
- Staff roles see only the DocTypes they need. Packers have no access to Supplier, Purchase Invoice, Account or Bank Account.
- CA role: read on all accounting and compliance DocTypes; no write.
- AI integration user: create on `AI Proposed Changes`, `AI Run Log` and `Claim` (draft only); no approve; no submit on accounting documents.
- Approval permission: System Manager (owner) only.

## 9. Row-Level Security

ERPNext uses role-based permission with optional *user permissions* (for example, restricting a user to one company or one warehouse). MVP uses:

- User Permission on Warehouse for packers (their assigned warehouse only)
- User Permission on Company for the CA if multiple companies appear later

Database-level row-level security is not used; MariaDB does not provide it and the application layer is the enforcement point.

## 10. Indexes

Frappe creates indexes for `name`, `modified`, and link fields. Add these custom indexes:

| Table (DocType) | Index | Query it serves |
| :--- | :--- | :--- |
| Channel Order Map | `(channel, channel_order_id)` unique | Order import idempotency |
| Channel Order Map | `(status, channel)` | Wave building |
| AI Proposed Changes | `(status, deadline_at)` | Approval queue sorted by urgency |
| AI Proposed Changes | `(status, action_type)` | Filtered approval views |
| Claim | `(status, deadline_at)` | Claims due list |
| Marketplace Rate Card | `(channel, effective_from)` | Rate lookup by date |
| Bank Transaction | `(bank_account, date)` | Reconciliation |
| Sales Invoice | `(custom_channel, posting_date)` | Monthly channel reports |
| Stock Ledger Entry | Frappe default `(item_code, warehouse, posting_date)` | Stock balance |

Add indexes only when a query is measured as slow on staging. Do not add speculative indexes.

## 11. Migrations & Seed Data

**Migrations**

- Custom fields and DocTypes are created as Frappe **fixtures** (JSON exported from the bench) and loaded with `bench migrate`.
- Data migrations are Frappe **patches** in the custom app, each idempotent.
- Never rename or delete a field in MVP. Deprecate by hiding it.
- Every migration is tested on staging with a copy of production's schema before production.

**Seed data**

| Seed | Source | Notes |
| :--- | :--- | :--- |
| 30 Items with custom fields | `data/seed/master_skus.csv` (to be created from the v12 Day-1 checklist) | Import with dry-run diff first |
| Warehouses and bins | Naming convention | Created by script; bins `RACK-A1`…`RACK-D4` |
| Tax withholding categories | Fixture | Rates from `context.md` and CA confirmation |
| Price lists | Fixture | Retail, Marketplace, Wholesale Tier 1 and 2 |
| Rate cards | `data/rate_cards/*.json` | Versioned, dated |
| Chart of accounts additions | Fixture | TCS receivable, 194-O receivable, gateway fee, ITC accounts |

Seed data is **never** loaded on production with test values. Staging seeds use fake customers and a fake bank account.

## 12. Backup & Recovery

| Item | Policy |
| :--- | :--- |
| Database | Daily `bench backup --with-files`, encrypted, uploaded to B2/S3 via `rclone` |
| Retention | Daily for 30 days; monthly for 12 months; yearly for the statutory period (CA to confirm, D9) |
| Media (MinIO) | Daily sync of buckets to the same off-site target |
| Restore test | Monthly: restore to staging, run row-count checks and a sample invoice reconciliation |
| Recovery objective | RPO 24 hours; RTO 4 hours for the ERP |
| Pre-migration | Full backup before every `bench migrate` on production |

## 13. Open Items

- Confirm statutory retention period for records (D9).
- Confirm whether the custom Item fields above are sufficient for Meesho and Flipkart attribute mapping (F-Assured and Meesho size fields).
- Confirm chart-of-accounts names with the CA before creating accounts.

