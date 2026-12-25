# PRD — Opalcom AI Operations Brain

| Field | Value |
| :--- | :--- |
| Status | Draft v3 — D1 (six modules), D4 (XLSX fallback), D6 and D8 resolved. D7 and D9 pending. D2, D3, D5, D10 open |
| Date | 2026-12-18 |
| Derived from | `Opalcom-implementation-plan-v12.md`, `context.md` §1 Build Gate, `CLAUDE.md` |
| Source of truth for | Product scope, users, requirements, success criteria |

---

## 1. Problem & Value

A solo promoter runs a 30-SKU Indian e-commerce business across Amazon, Flipkart, Meesho, an own webstore and B2B/corporate gifting. Revenue target is ₹25 lakh/month with roughly 80–150 orders/day.

The work that keeps this business solvent is mostly operational and deadline-driven: GST filings per state, TCS and TDS recovery, MSME payment timing, marketplace fee audits, and pick-pack-dispatch accuracy. Missed deadlines and errors cost money through penalties, interest, disallowed expenses, fee overcharges and lost claims.

**Value proposition:** one system of record (ERPNext v15 + Frappe India Compliance) plus an AI operations layer that prepares work, flags exceptions and proposes changes. **The human approves. The system never writes live without an `APPROVED` record** (`CLAUDE.md` §2A).

## 2. Target Users & Roles

| Role | Who | Primary use | ERPNext role |
| :--- | :--- | :--- | :--- |
| Promoter (Approver) | Owner | Approves proposals, reads the 8 AM digest, pays challans, submits filings | System Manager |
| Warehouse Packer | Warehouse staff | Scan-pack | `Warehouse Packer` (restricted) |
| Catalog & Support Executive | Staff | Listings and keywords (post-MVP for support) | `Catalog & Support Executive` (restricted) |
| External CA | Chartered accountant | Read-only on GST, TDS and AP reports; signs off tax parameters | `External CA` (read-only) |
| AI Operator | Claude Code agent (non-human) | Prepares drafts, reconciliations and proposals | Integration user; writes `PENDING` records only |

## 3. Scope

### 3.1 MVP — Six Modules (D1, confirmed by owner 2026-12-18)

| Module | Contents |
| :--- | :--- |
| M1 Multi-Channel Order & Inventory Sync | Amazon SP-API orders; Flipkart XLSX/CSV ingestion (D4 fallback, `sync_flipkart_csv.py`); Meesho CSV ingestion (`sync_meesho_csv.py`); own webstore orders. Idempotent on channel order ID. Books each order to the correct state GSTIN branch |
| M2 Barcode Wave-Picking, Scan-Pack & Packaging BOM | Batching by courier cutoff; barcode scan verification before sealing; automatic packaging BOM deduction; AWB generation |
| M3 Multi-State GST, Settlement Reco & Section 52 TCS / 194-O Ledger | Multi-GSTIN sales and credit notes; filed-period lock; Section 52 TCS and 194-O receivable ledgers; bank and gateway UTR matching; rate-card drift alerts above 1.5% |
| M4 TDS 194C/194J Monthly Challan Guard & MSME Section 43B(h) Payment Priority | Monthly 194C/194J TDS computation with challan ready by the 3rd and due by the 7th (`tds_msme_guard.py`); unpaid MSME payables ordered Micro and Small first; 40-day priority and 45-day breach flags; weekly AP batch proposal (`ap-payment-batcher`) |
| M5 Margin Floor, Price & Campaign Deal Lock Guard | Margin floor check (`custom_min_margin_pct`); deal-lock check (`custom_campaign_deal_lock`); coupon and price changes staged as `PENDING` |
| M6 Daily 8:00 AM CEO Digest & AI Cost Governor | 8 AM digest (pending approvals, deadlines, yesterday's sales, exact AI spend); `ai_cost_governor.py` with ₹150/day cap and halt at 85% |

**Foundation (required by all six modules, not a separate module):** ERPNext v15 and India Compliance on production and staging; restricted RBAC roles; dry-run and `AI Proposed Changes` approval queue; 30 SKU master records with the custom fields in `DATABASE.md` §3; warehouse and bin setup.

### 3.2 Post-MVP (deferred)

| Item | Why deferred | Risk of deferral |
| :--- | :--- | :--- |
| COD confirmation firewall and high-RTO pincode hold | Not in the six modules | Higher RTO on COD orders |
| Drawing-power statement and daily OD sweep advice | Not in the six modules | DP statement prepared manually until built |
| Return claims, volumetric weight disputes, return QC | Not in the six modules | Lost claims within 48–72 hour windows |
| Blind ABC cycle counts | Not in the six modules | Shrinkage visible later |
| Compliance evidence vault and account-defense POA drafts | Not in the six modules | Manual evidence gathering |
| Product-selection simulator | Manual sheet until built | Weaker sourcing decisions |
| Dead-stock liquidation automation | Manual markdown rules until built | FBA/FBF storage penalties |
| B2B quoter automation | Manual quotes until built | Slower wholesale quoting |
| QR warranty and repeat-coupon retention | Not in the six modules | Lower repeat purchase |
| Chatwoot automation and review analysis | Not in the six modules | Manual support |
| WhatsApp COD and customer messaging | Not in the six modules | As above |
| Safe Pause Mode (48-hour rule) | Needs holiday-mode API calls confirmed (D10) | LDR penalties if the owner is unreachable |
| Live Flipkart Seller API (`sync_flipkart.py`) | D4: deferred to Phase 2 | Manual XLSX export each week |
| Live Meesho or channel API writes | Approval executor not yet built | All writes stay in staging |
| Next.js custom storefront | D2 | — |
| ESIC/EPF headcount watch | Activate when headcount approaches thresholds | — |
| Multi-VPS, read replicas, high availability | Scale not reached | — |

The other build documents describe the full target design. Components for post-MVP items are marked as such where they appear.

### 3.3 Out of Scope

- Replacing ERPNext with a custom ERP or custom database schema
- Any automated tax filing, OTP entry or challan payment
- Any live price, coupon, PO, listing or bank AP write without an `APPROVED` record
- Tax determinations, accounting advice or legal opinions (the CA and advocate own these; see `CLAUDE.md` §2D)

## 4. Core User Journeys

**J1 — Order to dispatch (daily, M1 and M2).** Order arrives (webhook, API, or CSV/XLSX import) → idempotency check → added to a courier-cutoff wave → picker scans bins → packer scans barcodes before sealing → AWB generated → stock and BOM deducted → order status synced back to the channel.

**J2 — Settlement reconciliation (twice weekly, M3).** Bank and gateway statements and courier sheets imported → UTRs matched to invoices → gateway fees booked with GST ITC → TCS and 194-O receivables updated → exceptions listed → rate-card variances above 1.5% flagged.

**J3 — TDS and AP (weekly, M4).** Payables export imported → TDS computed per invoice → challan schedule prepared (ready by the 3rd, due by the 7th) → unpaid invoices ordered with Micro and Small MSME first → `TDS_CHALLAN` and `AP_BATCH` proposals staged → promoter approves → payment made outside this system.

**J4 — Price, coupon or PO change (M5).** AI computes margin impact and deal-lock status → writes an `AI Proposed Changes` record with `PENDING` status → promoter approves or rejects → executor applies only if `APPROVED` → result logged.

**J5 — Monthly compliance calendar.**

| Date | Action | Owner |
| :--- | :--- | :--- |
| 3rd | 194C/194J TDS computed; challan ready for review (`tds_msme_guard.py`) | AI draft, promoter approves |
| 7th | TDS challan paid | Promoter |
| 11th | GSTR-1 per state reviewed (`gst-filing-auditor`) and submitted via EVC OTP | Promoter |
| 14th–20th | GSTR-2B reconciled manually; GSTR-3B summary reviewed | AI draft, promoter pays |
| 15th (Jun/Sep/Dec/Mar) | Advance tax | Promoter with CA |
| Daily, 08:00 IST | Digest | Promoter reads |

**J6 — Digest (daily, M6).** 08:00 IST digest lists pending approvals, deadlines, yesterday's sales, and today's AI spend against the cap.

## 5. Functional Requirements

| ID | Requirement | Priority |
| :--- | :--- | :--- |
| FR-01 | The system maintains exactly 30 active SKUs; adding one requires retiring one (1-in, 1-out) | MVP (foundation) |
| FR-02 | Each Item carries `custom_min_margin_pct` and `custom_campaign_deal_lock`; the system enforces both | MVP (M5) |
| FR-03 | Orders from every channel book against the correct state GSTIN branch | MVP (M1, M3) |
| FR-04 | Every script that proposes changes supports dry-run and writes a diff to `data/staging_approvals/`. Live mode is refused until the approval executor exists | MVP (foundation) |
| FR-05 | Staging creates `PENDING` records only. No live write occurs without `status = APPROVED` (D8, resolved) | MVP (M5) |
| FR-06 | Submitted GST documents in a filed period cannot be modified, cancelled or backdated | MVP (M3) |
| FR-07 | Channel order IDs are unique per channel; re-importing a file or webhook does not create duplicates | MVP (M1) |
| FR-08 | Barcode scan is required before a packed order can be sealed | MVP (M2) |
| FR-09 | COD orders receive a WhatsApp confirmation; unconfirmed orders are held | Post-MVP |
| FR-10 | Daily token spend is tracked; non-critical jobs halt at 85% of the daily cap | MVP (M6) |
| FR-11 | The 8 AM digest shows pending approvals, deadlines, yesterday's sales, RTO count and exact AI spend | MVP (M6) |
| FR-12 | TCS (Section 52) and 194-O receivables are recorded in dedicated ledgers | MVP (M3) |
| FR-13 | TDS for 194C and 194J is computed per invoice; the challan schedule is ready by the 3rd and due by the 7th (March deductions due 30 April, CA to confirm) | MVP (M4) |
| FR-14 | Unpaid MSME Micro and Small invoices are ordered first; invoices at 40 days are flagged for priority and at 45 days as breaches; Medium suppliers are flagged for CA review | MVP (M4) |
| FR-15 | Drawing-power statement applies the hair-cuts in `context.md` §4 | Post-MVP |
| FR-16 | Rate-card variance above 1.5% raises an alert | MVP (M3) |
| FR-17 | Claims show a deadline and an alert 12 hours before expiry | Post-MVP |
| FR-18 | Blind cycle counts hide system quantity; variance above 0.5% is flagged | Post-MVP |
| FR-19 | Coupons and discounts are checked against the margin floor and deal locks before proposal | MVP (M5) |
| FR-20 | Safe Pause Mode is proposed after 48 hours without digest acknowledgement | Guard built (D10 locked). Marketplace holiday-mode calls not built |
| FR-21 | Dead-stock aging alerts at 30, 60 and 90 days | Post-MVP |
| FR-22 | Product-candidate simulator rejects candidates below 28% net margin | Post-MVP |

## 6. Non-Functional Requirements

| Area | Requirement |
| :--- | :--- |
| Availability | Business hours target 99.5%; scheduled jobs retry and alert on failure |
| Freshness | Stock sync across channels every 15 minutes; order intake near real time via webhook where available, otherwise by file import or scheduled pull |
| Performance | Wave generation for 150 orders completes in under 2 minutes |
| Security | Secrets only in environment files outside the repo; server-side authorisation on every write; least-privilege integration users |
| Auditability | Every proposal, approval, apply and failure is logged with the actor, timestamp and payload hash |
| Cost | AI spend capped at ₹150/day (`context.md` §5). Halt non-critical jobs at 85% (`CLAUDE.md` §2B) |
| Model routing | `claude-haiku-5-5` for parsing and digests; `claude-sonnet-5-5` for standard operations; `claude-opus-5-5` for complex multi-state GST and CFO-level audits (D6, resolved) |
| Backup | Daily encrypted off-site backup; monthly restore test |
| Retention | GST and accounting records retained for the statutory period; exact period confirmed by CA (D9) |
| Privacy | Bank account numbers, PAN and card data are never sent to the LLM or written to logs or proposals |

## 7. Pages & Screens

Built in ERPNext desk unless marked otherwise.

| Screen | Purpose | Users | Module |
| :--- | :--- | :--- | :--- |
| Daily Ops workspace | Orders, waves, dispatch exceptions | Promoter, Packer | M1, M2 |
| Scan-Pack screen | Barcode scan and seal confirmation (mobile-friendly) | Packer | M2 |
| AI Proposed Changes list | Pending approvals, sorted by urgency and deadline | Promoter | M4, M5 |
| Compliance workspace | GST, TCS/194-O ledgers, TDS challan calendar | Promoter, CA | M3, M4 |
| AP batch view | Unpaid invoices in MSME priority order | Promoter, CA | M4 |
| Catalog workspace | Item titles, bullets, keywords, listing status | Catalog exec | Foundation |
| Digest (Telegram) | 8 AM summary | Promoter | M6 |
| Cash workspace (OD, DP) | OD utilisation, drawing-power statement | Promoter, CA | Post-MVP |
| Claims workspace | Open claims, deadlines, evidence links | Promoter, Packer | Post-MVP |
| Webstore | Customer storefront | Customers | Post-MVP (D2) |

**States:** every list has loading, empty ("No pending approvals — nothing needs your attention") and error states with a retry action. The digest sends "No data for today" rather than silence.

## 8. Data Requirements

Summary only. Full model is in `DATABASE.md`.

- ERPNext standard DocTypes for items, pricing, invoices, stock, banking, suppliers and customers
- Custom fields on Item and Supplier (margin floor, deal lock, MSME type, Udyam number)
- Custom DocTypes for approvals (`AI Proposed Changes`), channel order mapping and AI run logs (MVP); claims, rate cards, drawing-power statements and return records (post-MVP, except rate cards needed for M3)

## 9. Integrations

Summary only. Full detail is in `API.md`.

**MVP:** Amazon SP-API · Flipkart XLSX/CSV import (D4) · Meesho CSV import (D3) · Razorpay/Cashfree settlement files · Shiprocket/Delhivery remittance files · Telegram Bot · GST GSP via India Compliance (manual step for filing) · Anthropic API · MinIO · Backblaze B2 · Uptime Kuma

**Post-MVP:** Live Flipkart Seller API (Phase 2, D4) · WhatsApp Business API · Chatwoot · NIC E-Way Bill automation (review only in MVP)

## 10. Loading, Empty & Error States (summary)

| Condition | Behaviour |
| :--- | :--- |
| Integration down | Job marks run `FAILED`, retries with backoff (max 3), raises a Telegram alert, and does not partially write |
| Partial import | Rows that fail validation are listed as exceptions; valid rows still produce a proposal; run is reported with counts |
| Missing required column | Import is rejected before any row is read; the missing column names are reported |
| Daily AI cap reached | Non-critical jobs halt; digest states the cap was reached |
| Missing source file | Job exits with a clear message naming the expected file and folder |

## 11. Success Criteria

| Metric | Target | Measured by |
| :--- | :--- | :--- |
| Mis-shipments | Zero per month (scan verification) | Returns with wrong-item reason codes |
| Statutory deadlines | 100% (GSTR-1, GSTR-3B, TDS challan by the 7th) | Compliance calendar |
| MSME invoices past 45 days | Zero | `tds_msme_guard` BREACH count |
| Settlement matching | Above 99% of UTRs auto-matched | Bank-PG reconciliation |
| Live writes without approval | Zero | Audit log |
| AI spend | Within ₹150/day | `usage_log.json` |
| Owner time on routine ops | Under 1 hour/day (target, to validate in pilot) | Owner estimate after 4 weeks |

## 12. Assumptions & Decisions

**Assumptions**

- A1: ERPNext v15 is the system of record for all accounting and inventory data.
- A2: Meesho has no suitable API for this scale; CSV ingestion is the method.
- A3: The company is a single-promoter OPC or Private Limited entity; the exact type is pending (D7).
- A4: Hosting is one Ubuntu 24.04 VPS in Mumbai.
- A5: All tax rates, thresholds, due dates and the TDS base are structural defaults pending CA sign-off (D9).
- A6: The Section 43B(h) scope and the 45-day reference date are as stated in `CLAUDE.md` §3A.5. Micro and Small suppliers get priority. Medium enterprises are flagged for CA review and are not auto-prioritised (see §3.1 M4). Days run from the acceptance date where recorded, else the invoice date. The 15-day limit without a written agreement is flagged, not enforced.

**Decisions**

| ID | Decision | Status | Recommendation / next step |
| :--- | :--- | :--- | :--- |
| D1 | MVP scope: six modules (M1–M6) | **Resolved** (owner, 2026-12-18) | Build order in §3.1. Post-MVP items in §3.2 are not built until the owner moves them in |
| D2 | Storefront: ERPNext Webshop or Next.js | **Locked (promoter, 2026-12-25)** | ERPNext webshop with Frappe payments (Razorpay, COD). Next.js deferred to Post-MVP |
| D3 | Meesho integration method | **Locked (promoter, 2026-12-25)** | Supplier CSV upload via `sync_meesho_csv.py` |
| D4 | Flipkart ingestion | **Resolved** (owner, 2026-12-18) | XLSX/CSV fallback for MVP (`sync_flipkart_csv.py`). Live Seller API (`sync_flipkart.py`) deferred to Phase 2 |
| D5 | Deployment path | **Locked (promoter, 2026-12-25)** | Single Ubuntu 24.04 VPS: Docker ERPNext and MinIO, Python .venv engine. Executor timer ships disabled until staging verification. Earlier path note:  `/opt/ecommerce-brain/` on the VPS, updated by `git pull` from `main` after review. Scripts live in the repo under `scripts/` |
| D6 | Current Anthropic model lineup | **Resolved** | `claude-haiku-5-5` (parsing, digests), `claude-sonnet-5-5` (standard operations), `claude-opus-5-5` (complex multi-state GST and CFO audits). Per `context.md` §5 and `CLAUDE.md` §2B |
| D7 | Legal entity type and remaining `[REPLACE_…]` placeholders in `context.md` | **Policy locked (ENV_AND_PROFILE_ONLY); values pending on the VPS** | Real values only in `.env` and `data/company_profile.json`. Live execution is refused while a placeholder remains |
| D8 | Approval gate for auto-staged changes | **Resolved** | Auto-adjustments (±2% price, POs under ₹15,000) create `PENDING` records only. Zero silent live writes. `CLAUDE.md` §2A and `context.md` §4 |
| D9 | CA sign-off on tax rates, thresholds, due dates, TDS base and retention | **Pending CA** | Structural defaults until the CA signs off. Items to confirm: 194C/194J rates and the 194J 2% sub-case; 7th and March 30-April due dates; TDS base; 43B(h) scope for Medium enterprises and reference date; retention period |
| D10 | Safe Pause Mode | **Locked (SAFE_PAUSE_POLICY_V1, 2026-12-25)** | Pauses on AI spend at 85%, three consecutive API failures, or a margin or D9 breach. Explicit promoter resume only. Marketplace holiday-mode calls are not built

