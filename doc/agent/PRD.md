# PRD — Opalcom AI Operations Brain

| Field | Value |
| :--- | :--- |
| Status | Draft v1 — awaiting owner approval of items in §12 |
| Date | 2026-12-18 |
| Derived from | `Opalcom-implementation-plan-v12.md`, `context.md`, `CLAUDE.md` |
| Source of truth for | Product scope, users, requirements, success criteria |

---

## 1. Problem & Value

A solo promoter runs a 30-SKU Indian e-commerce business across Amazon, Flipkart, Meesho, an own webstore and B2B/corporate gifting. Revenue target is ₹25 lakh/month with roughly 80–150 orders/day.

The work that keeps this business solvent is mostly operational and deadline-driven:

- GST filings per state (GSTR-1, GSTR-2B reconciliation, GSTR-3B)
- TCS (Section 52) and TDS (Section 194-O, 194C, 194J) computation and recovery
- MSME payment timing (Section 43B(h))
- Bank overdraft drawing-power statements
- Marketplace fee and weight-slab audits
- Return claims with short deadlines
- Pick, pack and dispatch accuracy

Missed deadlines and errors cost money through penalties, interest, disallowed expenses, fee overcharges and lost claims.

**Value proposition:** one system of record (ERPNext v15 + Frappe India Compliance) plus an AI operations layer that prepares the work, flags exceptions and proposes changes. **The human approves. The system never writes live without approval.**

## 2. Target Users & Roles

| Role | Who | Primary use | ERPNext role |
| :--- | :--- | :--- | :--- |
| Promoter (Approver) | Owner | Approves proposals, reads the 8 AM digest, signs off payments and filings | System Manager |
| Warehouse Packer | Warehouse staff | Scan-pack, blind cycle counts, return uploads | `Warehouse Packer` (restricted) |
| Catalog & Support Executive | Staff | Listings, keywords, support replies | `Catalog & Support Executive` (restricted) |
| External CA | Chartered accountant | Read-mostly access to GST, TDS, DP and close packs | `External CA` (read-only) |
| AI Operator | Claude Code agent (non-human) | Prepares drafts, reconciliations and proposals | Integration user, least privilege, writes only via approval queue |

## 3. Scope

### 3.1 MVP (proposed — requires approval, see D1)

| Module | Contents |
| :--- | :--- |
| M1 Foundation | Production and staging sites, multi-GSTIN branches, 30 SKU items, warehouses and bins, RBAC, dry-run and approval queue |
| M2 Orders & Fulfilment | Order intake from Amazon, Flipkart, Meesho (CSV) and webstore; wave picking; barcode scan verification; packaging BOM deduction |
| M3 Money & Compliance | Bank and payment-gateway reconciliation by UTR; GST sales and credit notes; TCS and 194-O receivable ledgers; monthly 194C/194J TDS computation; 8 AM digest |
| M4 Cash & Payables | MSME 43B(h) payment batch proposals; daily OD sweep advice; drawing-power statement draft |
| M5 Protection | COD confirmation firewall; rate-card drift alerts; return and claim drafts; compliance evidence vault in MinIO |

### 3.2 Post-MVP (deferred)

- Automated product-selection simulator (manual sheet until then)
- Dead-stock bundle automation (manual markdown rules until then)
- Automated B2B quoter beyond manual quotes
- QR warranty and repeat-coupon retention loop
- Chatwoot automation and review analysis
- Next.js custom storefront (see D2)
- ESIC/EPF headcount watch (activate when headcount approaches thresholds)
- Multi-VPS, read replicas, high availability

### 3.3 Out of Scope

- Replacing ERPNext with a custom ERP or custom database schema
- Any automated tax filing without a human OTP and review step
- Automated price, coupon or PO pushes to live channels without an `APPROVED` record
- Accounting advice or legal opinions (the CA and advocate own these)

## 4. Core User Journeys

**J1 — Order to dispatch (daily).** Order arrives → COD verification if applicable → high-RTO pincode hold check → added to a courier-cutoff wave → picker scans bins → packer scans barcodes before sealing → AWB generated → stock and BOM deducted → order status synced back to the channel.

**J2 — Settlement reconciliation (twice weekly).** Bank and gateway statements and courier COD sheets imported → UTRs matched to invoices → gateway fees booked with 18% GST ITC → exceptions listed (unmatched UTRs, COD remittance delayed beyond 7 days).

**J3 — Marketplace fee audit (weekly).** Settlement deductions compared to versioned rate cards → variances above 1.5% flagged → weight-dispute CSVs drafted for overcharges → owner approves.

**J4 — Monthly compliance calendar.**

| Date | Action | Owner |
| :--- | :--- | :--- |
| 3rd | 194C/194J TDS computed | AI draft, promoter approves |
| 5th | Monthly close pack and DP statement drafted | AI draft, CA reviews |
| 7th | TDS challan paid; DP statement submitted to bank | Promoter |
| 11th | GSTR-1 per state submitted via EVC OTP | Promoter |
| 14th–20th | GSTR-2B pulled; GSTR-3B summary drafted | AI draft, promoter pays |
| 15th (Jun/Sep/Dec/Mar) | Advance tax | Promoter with CA |

**J5 — Price, coupon or PO change.** AI computes margin impact → writes an `AI Proposed Changes` record with `PENDING` status → owner approves or rejects → executor applies only if `APPROVED` → result logged.

**J6 — Return and claim.** Return received → quarantined in `Returns Quarantine / QC` → packing video and weight photo stored in MinIO → claim drafted with a deadline alert 12 hours before the marketplace window closes → owner submits.

**J7 — AP batch.** Due supplier invoices collected → Micro and Small MSME suppliers sorted first → weekly NEFT/RTGS batch file drafted → owner approves before any bank upload.

## 5. Functional Requirements

| ID | Requirement | Priority |
| :--- | :--- | :--- |
| FR-01 | The system maintains exactly 30 active SKUs; adding one requires retiring one (1-in, 1-out) | MVP |
| FR-02 | Each Item carries `custom_min_margin_pct` and `custom_campaign_deal_lock`; the system enforces both | MVP |
| FR-03 | Orders from every channel book against the correct state GSTIN branch | MVP |
| FR-04 | Every script that modifies external or accounting state supports `--dry-run` and writes a diff to `data/staging_approvals/` | MVP |
| FR-05 | No live write occurs without `status = APPROVED` on the matching `AI Proposed Changes` record | MVP |
| FR-06 | Submitted GST documents in a filed period cannot be modified, cancelled or backdated | MVP |
| FR-07 | Channel order IDs are unique; re-importing a file or webhook does not create duplicates | MVP |
| FR-08 | Barcode scan is required before a packed order can be sealed | MVP |
| FR-09 | COD orders receive a WhatsApp confirmation; unconfirmed orders are held | MVP |
| FR-10 | Daily token spend is tracked; non-critical jobs halt at 85% of the daily cap | MVP |
| FR-11 | The 8 AM digest shows yesterday's sales, OD utilisation, pending approvals, claims due and exact AI spend | MVP |
| FR-12 | TCS (0.5%) and 194-O (0.1%) receivables are recorded in dedicated ledgers | MVP |
| FR-13 | TDS for 194C (1%/2%) and 194J (10%) is computed by the 3rd of each month | MVP |
| FR-14 | MSME Micro and Small suppliers are paid before day 40 and before 31 March | MVP |
| FR-15 | Drawing-power statement applies the hair-cuts in `context.md` | MVP |
| FR-16 | Rate-card variance above 1.5% raises an alert | MVP |
| FR-17 | Claims show a deadline and an alert 12 hours before expiry | MVP |
| FR-18 | Blind cycle counts hide system quantity; variance above 0.5% is flagged | MVP |
| FR-19 | Coupons and discounts are checked against the margin floor and deal locks before proposal | MVP |
| FR-20 | Safe Pause Mode is proposed after 48 hours without digest acknowledgement | Post-MVP (see D10) |
| FR-21 | Dead-stock aging alerts at 30, 60 and 90 days | Post-MVP |
| FR-22 | Product-candidate simulator rejects candidates below 28% net margin | Post-MVP |

## 6. Non-Functional Requirements

| Area | Requirement |
| :--- | :--- |
| Availability | Business hours target 99.5%; scheduled jobs retry and alert on failure |
| Freshness | Stock sync across channels every 15 minutes; order intake near real time via webhook, or every 15 minutes where a webhook is unavailable |
| Performance | Wave generation for 150 orders completes in under 2 minutes |
| Security | Secrets only in environment files outside the repo; server-side authorization on every write; least-privilege integration users |
| Auditability | Every approval, apply and failure is logged with the actor, timestamp and diff |
| Cost | AI spend capped at ₹150/day (`context.md`); model routing per `CLAUDE.md` §B |
| Backup | Daily encrypted off-site backup; monthly restore test |
| Retention | GST and accounting records retained for the statutory period; exact period confirmed by CA (D9) |
| Privacy | Bank account numbers, PAN and card data are never sent to the LLM or written to logs |

## 7. Pages & Screens

Built in ERPNext desk unless marked otherwise.

| Screen | Purpose | Users |
| :--- | :--- | :--- |
| Daily Ops workspace | Orders, waves, dispatch exceptions | Promoter, Packer |
| Scan-Pack screen | Barcode scan and seal confirmation (mobile-friendly) | Packer |
| AI Proposed Changes list | Pending approvals, sorted by urgency and deadline | Promoter |
| Compliance workspace | TDS, GST, TCS/194-O ledgers, filing calendar | Promoter, CA |
| Cash workspace | OD utilisation, AP batches, DP statement | Promoter, CA |
| Catalog workspace | Item titles, bullets, keywords, listing status | Catalog exec |
| Claims workspace | Open claims, deadlines, evidence links | Promoter, Packer |
| Digest (Telegram/WhatsApp) | 8 AM summary | Promoter |
| Webstore (post-MVP) | Customer storefront | Customers |

**States:** every list has loading, empty ("No pending approvals — nothing needs your attention") and error states with a retry action. The digest sends "No data for today" rather than silence.

## 8. Data Requirements

Summary only. Full model is in `DATABASE.md`.

- ERPNext standard DocTypes for items, pricing, invoices, stock, banking, suppliers and customers
- Custom fields on Item and Supplier (margin floor, deal lock, MSME type, Udyam number)
- Custom DocTypes for approvals, channel order mapping, claims, rate cards, drawing-power statements, and AI run logs

## 9. Integrations

Summary only. Full detail is in `API.md`.

Amazon SP-API · Flipkart Seller API · Meesho (CSV upload, no API assumed — D3) · Shiprocket/Delhivery · Razorpay/Cashfree · WhatsApp Business API · Telegram Bot · GST GSP via India Compliance · NIC E-Way Bill · Anthropic API · MinIO · Backblaze B2 · Chatwoot · Uptime Kuma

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
| Mis-shipments | Zero per month | Returns with wrong-item reason codes |
| Statutory deadlines | 100% met (TDS, GSTR-1, GSTR-3B, DP statement) | Compliance calendar |
| Digital receipts | Above 98% of receipts | Cash-vs-bank tracking |
| Settlement matching | Above 99% of UTRs auto-matched | Bank-PG reconciliation |
| Live writes without approval | Zero | Audit log |
| AI spend | Within ₹150/day | `usage_log.json` |
| Owner time on routine ops | Under 1 hour/day (target, to validate in pilot) | Owner estimate after 4 weeks |

## 12. Assumptions & Decisions Requiring Approval

**Assumptions**

- A1: ERPNext v15 is the system of record for all accounting and inventory data.
- A2: Meesho has no suitable API for this scale; CSV ingestion is the method.
- A3: The company is a single-promoter OPC or Private Limited entity; the exact type is pending (see D7).
- A4: Hosting is one Ubuntu 24.04 VPS in Mumbai.

**Decisions** (the owner must confirm each before the coding agent builds the related feature)

| ID | Decision | Recommendation |
| :--- | :--- | :--- |
| D1 | Confirm the MVP cut in §3.1 | Accept. The v12 plan lists 20 modules; the MVP covers the revenue- and compliance-critical ones |
| D2 | Storefront: ERPNext Webshop or a Next.js app? | ERPNext Webshop for MVP; Next.js later if needed |
| D3 | Meesho integration method | CSV ingestion for MVP |
| D4 | Flipkart API access has been approved for this seller account | Confirm before building `sync_flipkart.py` |
| D5 | Where the repo is deployed | `/opt/ecommerce-brain/` on the VPS, updated by `git pull` from `main` after review |
| D6 | Model IDs in `context.md` (`claude-haiku-4-5`, `claude-sonnet-4-6`) are older than the current lineup | Update to current IDs before the cost governor goes live |
| D7 | Legal entity type and placeholder values in `context.md` | Fill in before any live run |
| D8 | **Conflict:** `context.md` §3 lets small price changes (±2%) and POs under ₹15,000 be "auto-staged" or "auto-drafted"; `CLAUDE.md` §2A forbids live writes without `APPROVED` | Recommend: auto-staging is allowed (creates `PENDING` only); any live write still requires approval. Owner to confirm |
| D9 | Tax treatment and record retention periods | CA to confirm. This PRD makes no tax determination |
| D10 | Safe Pause Mode (48 hours without digest acknowledgement) | Confirm that setting holiday handling time through each channel's API is acceptable and that the rule should be post-MVP |

