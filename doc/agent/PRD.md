# PRD — Opalcom AI Operations Brain

| Field | Value |
| :--- | :--- |
| Status | Draft v2 — D6 and D8 resolved; D1, D4, D7, D9 pending owner or CA; D2, D3, D5, D10 open |
| Date | 2026-12-18 |
| Derived from | `Opalcom-implementation-plan-v12.md`, `context.md` (updated, §1 Build Gate), `CLAUDE.md` |
| Source of truth for | Product scope, users, requirements, success criteria |

---

## 1. Problem & Value

A solo promoter runs a 30-SKU Indian e-commerce business across Amazon, Flipkart, Meesho, an own webstore and B2B/corporate gifting. Revenue target is ₹25 lakh/month with roughly 80–150 orders/day.

The work that keeps this business solvent is mostly operational and deadline-driven: GST filings per state, TCS and TDS recovery, MSME payment timing, bank overdraft reporting, marketplace fee audits, return claims, and pick-pack-dispatch accuracy. Missed deadlines and errors cost money through penalties, interest, disallowed expenses, fee overcharges and lost claims.

**Value proposition:** one system of record (ERPNext v15 + Frappe India Compliance) plus an AI operations layer that prepares work, flags exceptions and proposes changes. **The human approves. The system never writes live without an `APPROVED` record** (`CLAUDE.md` §2A).

## 2. Target Users & Roles

| Role | Who | Primary use | ERPNext role |
| :--- | :--- | :--- | :--- |
| Promoter (Approver) | Owner | Approves proposals, reads the 8 AM digest, signs off payments and filings | System Manager |
| Warehouse Packer | Warehouse staff | Scan-pack, cycle counts, return uploads | `Warehouse Packer` (restricted) |
| Catalog & Support Executive | Staff | Listings, keywords, support replies | `Catalog & Support Executive` (restricted) |
| External CA | Chartered accountant | Read-mostly access to GST, TDS, DP and close packs | `External CA` (read-only) |
| AI Operator | Claude Code agent (non-human) | Prepares drafts, reconciliations and proposals | Integration user, least privilege, writes `PENDING` records only |

## 3. Scope

### 3.1 MVP — Five Modules (per `context.md` §1, D1)

`context.md` §1 proposes these five modules as the first build. D1 is still bracketed in that file and needs the owner's explicit "CONFIRMED" or adjustment.

| Module | Contents |
| :--- | :--- |
| M1 Core Order & Multi-Channel Inventory Sync | Order intake from Amazon SP-API, Flipkart (per D4), Meesho CSV and webstore; idempotent on channel order ID; stock sync every 15 minutes; orders book to the correct state GSTIN branch |
| M2 Barcode Wave-Picking & Packaging BOM | Batching by courier cutoff; barcode scan verification before sealing; automatic packaging BOM deduction; AWB generation |
| M3 Multi-State GST & Settlement Reconciliation | Multi-GSTIN sales and credit notes; filed-period lock; TCS (Section 52) and 194-O receivable ledgers; bank and gateway UTR matching; rate-card drift alerts above 1.5% |
| M4 Margin, Price & Deal-Lock Guard | Margin floor check (`custom_min_margin_pct`); deal-lock check (`custom_campaign_deal_lock`); coupon and price proposals staged as `PENDING` |
| M5 Daily CEO Digest & AI Cost Governor | 8 AM digest (pending approvals, deadlines, yesterday's sales, exact AI spend); `ai_cost_governor.py` with ₹150/day cap and 85% halt |

**Foundation (required by all five modules, not a separate module):** ERPNext v15 and India Compliance installed on production and staging; restricted RBAC roles; dry-run and `AI Proposed Changes` approval queue; 30 SKU master records; warehouse and bin setup.

### 3.2 Post-MVP (deferred — owner may move items into MVP, see D1)

| Item | Why deferred | Risk of deferral |
| :--- | :--- | :--- |
| COD confirmation firewall and high-RTO pincode hold | Not in the five modules | Higher RTO rate on COD orders |
| Vendor and contractor TDS (194C / 194J) by the 3rd | Not in the five modules | **Compliance risk: challan due by the 7th.** Until automated, the CA computes manually. Flagged for D1 |
| MSME 43B(h) AP batching | Not in the five modules | **Compliance risk: disallowance if paid after 45 days.** Flagged for D1 |
| Drawing-power statement and daily OD sweep advice | Not in the five modules | Manual bank submission until built |
| Return claims, volumetric weight disputes, return QC | Not in the five modules | Lost claims within 48–72 hour windows |
| Blind ABC cycle counts | Not in the five modules | Shrinkage visible later |
| Compliance evidence vault and account-defense POA drafts | Not in the five modules | Manual evidence gathering |
| Product-selection simulator | Manual sheet until built | Weaker sourcing decisions |
| Dead-stock liquidation automation | Manual markdown rules until built | FBA/FBF storage penalties |
| B2B quoter automation | Manual quotes until built | Slower wholesale quoting |
| QR warranty and repeat-coupon retention | Not in the five modules | Lower repeat purchase |
| Chatwoot automation and review analysis | Not in the five modules | Manual support |
| Safe Pause Mode (48-hour rule) | Needs holiday-mode API calls confirmed (D10) | LDR penalties if the owner is unreachable |
| Next.js custom storefront | D2 | — |
| ESIC/EPF headcount watch | Activate when headcount approaches thresholds | — |
| Multi-VPS, read replicas, high availability | Scale not reached | — |

The other build documents describe the full target design. Components for post-MVP items are marked as such where they appear.

### 3.3 Out of Scope

- Replacing ERPNext with a custom ERP or custom database schema
- Any automated tax filing without a human OTP and review step
- Any live price, coupon, PO, listing or bank AP write without an `APPROVED` record
- Tax determinations, accounting advice or legal opinions (the CA and advocate own these; see `CLAUDE.md` §2D)

## 4. Core User Journeys

**J1 — Order to dispatch (daily, M1 and M2).** Order arrives → idempotency check → added to a courier-cutoff wave → picker scans bins → packer scans barcodes before sealing → AWB generated → stock and BOM deducted → order status synced back to the channel.

**J2 — Settlement reconciliation (twice weekly, M3).** Bank and gateway statements and courier sheets imported → UTRs matched to invoices → gateway fees booked with GST ITC → exceptions listed → rate-card variances above 1.5% flagged.

**J3 — Price, coupon or PO change (M4).** AI computes margin impact and deal-lock status → writes an `AI Proposed Changes` record with `PENDING` status → owner approves or rejects → executor applies only if `APPROVED` → result logged.

**J4 — Monthly compliance calendar (M3, post-MVP items marked).**

| Date | Action | Owner |
| :--- | :--- | :--- |
| 11th | GSTR-1 per state submitted via EVC OTP | Promoter |
| 14th–20th | GSTR-2B pulled; GSTR-3B summary drafted | AI draft, promoter pays |
| 3rd / 7th *(post-MVP)* | 194C/194J TDS computed; challan paid | AI draft, promoter approves |
| 5th / 7th *(post-MVP)* | Close pack and DP statement drafted; bank submission | AI draft, CA reviews |
| 15th (Jun/Sep/Dec/Mar) | Advance tax | Promoter with CA |

**J5 — Digest (daily, M5).** 08:00 IST digest lists pending approvals, deadlines, yesterday's sales, and today's AI spend against the cap.

## 5. Functional Requirements

| ID | Requirement | Priority |
| :--- | :--- | :--- |
| FR-01 | The system maintains exactly 30 active SKUs; adding one requires retiring one (1-in, 1-out) | MVP (M1 / foundation) |
| FR-02 | Each Item carries `custom_min_margin_pct` and `custom_campaign_deal_lock`; the system enforces both | MVP (M4) |
| FR-03 | Orders from every channel book against the correct state GSTIN branch | MVP (M1, M3) |
| FR-04 | Every script that proposes changes to external or accounting state supports `--dry-run` and writes a diff to `data/staging_approvals/` | MVP (foundation) |
| FR-05 | Staging creates `PENDING` records only. No live write occurs without `status = APPROVED` (D8, resolved) | MVP (M4) |
| FR-06 | Submitted GST documents in a filed period cannot be modified, cancelled or backdated | MVP (M3) |
| FR-07 | Channel order IDs are unique; re-importing a file or webhook does not create duplicates | MVP (M1) |
| FR-08 | Barcode scan is required before a packed order can be sealed | MVP (M2) |
| FR-09 | COD orders receive a WhatsApp confirmation; unconfirmed orders are held | Post-MVP |
| FR-10 | Daily token spend is tracked; non-critical jobs halt at 85% of the daily cap | MVP (M5) |
| FR-11 | The 8 AM digest shows pending approvals, deadlines, yesterday's sales, RTO count and exact AI spend | MVP (M5) |
| FR-12 | TCS (Section 52) and 194-O receivables are recorded in dedicated ledgers | MVP (M3) |
| FR-13 | TDS for 194C and 194J is computed by the 3rd of each month | Post-MVP (flagged for D1) |
| FR-14 | MSME Micro and Small suppliers are paid before day 40 and before 31 March | Post-MVP (flagged for D1) |
| FR-15 | Drawing-power statement applies the hair-cuts in `context.md` §4 | Post-MVP |
| FR-16 | Rate-card variance above 1.5% raises an alert | MVP (M3) |
| FR-17 | Claims show a deadline and an alert 12 hours before expiry | Post-MVP |
| FR-18 | Blind cycle counts hide system quantity; variance above 0.5% is flagged | Post-MVP |
| FR-19 | Coupons and discounts are checked against the margin floor and deal locks before proposal | MVP (M4) |
| FR-20 | Safe Pause Mode is proposed after 48 hours without digest acknowledgement | Post-MVP (D10) |
| FR-21 | Dead-stock aging alerts at 30, 60 and 90 days | Post-MVP |
| FR-22 | Product-candidate simulator rejects candidates below 28% net margin | Post-MVP |

## 6. Non-Functional Requirements

| Area | Requirement |
| :--- | :--- |
| Availability | Business hours target 99.5%; scheduled jobs retry and alert on failure |
| Freshness | Stock sync across channels every 15 minutes; order intake near real time via webhook, or every 15 minutes where a webhook is unavailable |
| Performance | Wave generation for 150 orders completes in under 2 minutes |
| Security | Secrets only in environment files outside the repo; server-side authorisation on every write; least-privilege integration users |
| Auditability | Every approval, apply and failure is logged with the actor, timestamp and diff |
| Cost | AI spend capped at ₹150/day (`context.md` §5). Halt non-critical jobs at 85% (`CLAUDE.md` §2B) |
| Model routing | `claude-haiku-5-5` for routine parsing and digests; `claude-sonnet-5-5` for standard operations; `claude-opus-5-5` for deep tax, CFO and legal audit (D6, resolved) |
| Backup | Daily encrypted off-site backup; monthly restore test |
| Retention | GST and accounting records retained for the statutory period; exact period confirmed by CA (D9) |
| Privacy | Bank account numbers, PAN and card data are never sent to the LLM or written to logs |

## 7. Pages & Screens

Built in ERPNext desk unless marked otherwise.

| Screen | Purpose | Users | Module |
| :--- | :--- | :--- | :--- |
| Daily Ops workspace | Orders, waves, dispatch exceptions | Promoter, Packer | M1, M2 |
| Scan-Pack screen | Barcode scan and seal confirmation (mobile-friendly) | Packer | M2 |
| AI Proposed Changes list | Pending approvals, sorted by urgency and deadline | Promoter | M4 |
| Compliance workspace | GST, TCS/194-O ledgers, filing calendar | Promoter, CA | M3 |
| Catalog workspace | Item titles, bullets, keywords, listing status | Catalog exec | Foundation |
| Digest (Telegram/WhatsApp) | 8 AM summary | Promoter | M5 |
| Cash workspace (OD, AP, DP) | OD utilisation, AP batches, DP statement | Promoter, CA | Post-MVP |
| Claims workspace | Open claims, deadlines, evidence links | Promoter, Packer | Post-MVP |
| Webstore | Customer storefront | Customers | Post-MVP (D2) |

**States:** every list has loading, empty ("No pending approvals — nothing needs your attention") and error states with a retry action. The digest sends "No data for today" rather than silence.

## 8. Data Requirements

Summary only. Full model is in `DATABASE.md`.

- ERPNext standard DocTypes for items, pricing, invoices, stock, banking, suppliers and customers
- Custom fields on Item and Supplier (margin floor, deal lock, MSME type, Udyam number)
- Custom DocTypes for approvals, channel order mapping, and AI run logs (MVP); claims, rate cards, drawing-power statements and return records (post-MVP unless rate cards are needed for M3)

## 9. Integrations

Summary only. Full detail is in `API.md`.

Amazon SP-API · Flipkart Seller API (per D4) · Meesho (CSV upload, no API assumed — D3) · Shiprocket/Delhivery · Razorpay/Cashfree · Telegram Bot · GST GSP via India Compliance · Anthropic API · MinIO · Backblaze B2 · Uptime Kuma. WhatsApp Business API and Chatwoot are post-MVP.

## 10. Loading, Empty & Error States (summary)

| Condition | Behaviour |
| :--- | :--- |
| Integration down | Job marks run `FAILED`, retries with backoff (max 3), raises a Telegram alert, and does not partially write |
| Partial import | Rows that fail validation are listed in an exceptions report; valid rows still process, and the run is marked `PARTIAL` |
| Daily AI cap reached | Non-critical jobs halt; digest states the cap was reached |
| Missing source file | Job exits with a clear message naming the expected file and folder |

## 11. Success Criteria

| Metric | Target | Measured by |
| :--- | :--- | :--- |
| Mis-shipments | Zero per month (MVP scan-verification) | Returns with wrong-item reason codes |
| Statutory deadlines in MVP scope | 100% (GSTR-1, GSTR-3B) | Compliance calendar |
| Statutory deadlines post-MVP | 100% (TDS, DP statement) once M-post modules are live | Compliance calendar |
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
- A5: Tax rates and thresholds in `context.md` and `CLAUDE.md` are structural defaults pending CA sign-off (D9).

**Decisions**

| ID | Decision | Status | Recommendation / next step |
| :--- | :--- | :--- | :--- |
| D1 | MVP scope: five modules per `context.md` §1 | **Pending owner** | Confirm the five modules (replace the bracketed field with CONFIRMED). **Decide now whether 194C/194J TDS and MSME 43B(h) move into MVP** (§3.2 risks) |
| D2 | Storefront: ERPNext Webshop or Next.js | Open | ERPNext Webshop for MVP; Next.js later if needed |
| D3 | Meesho integration method | Open | CSV ingestion for MVP |
| D4 | Flipkart access: Self-Seller API registered (App ID and Secret active) or XLSX fallback only | **Pending owner** | Choose one. Build `sync_flipkart.py` only for the API option |
| D5 | Deployment path | Open | `/opt/ecommerce-brain/` on the VPS, updated by `git pull` from `main` after review |
| D6 | Current Anthropic model lineup | **Resolved** | `claude-haiku-5-5` (routine), `claude-sonnet-5-5` (standard operations), `claude-opus-5-5` (deep tax, CFO, legal). Per `context.md` §5 and `CLAUDE.md` §2B |
| D7 | Legal entity type and remaining `[REPLACE_…]` placeholders in `context.md` §2–§5 | **Pending owner** | Fill before any live run |
| D8 | Approval gate for auto-staged changes | **Resolved** | Auto-adjustments (±2% price, POs under ₹15,000) create `PENDING` records only. Zero silent live writes. Recorded in `CLAUDE.md` §2A and `context.md` §1 |
| D9 | CA sign-off on tax rates, thresholds and retention | **Pending CA** | Rates, E-Way limits, ESIC/EPF thresholds and retention periods are structural defaults until the CA signs off |
| D10 | Safe Pause Mode: confirm channel holiday-mode APIs and whether it is MVP | Open | Post-MVP. Confirm feasibility before build |

