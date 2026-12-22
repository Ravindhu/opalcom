# context.md — Company Profile, Brand Context & Operational Parameters

> **Note:** Update placeholder values (`[REPLACE_...]`) and confirm Decision Gates (`D1`, `D4`, `D6`, `D8`, `D9`) before switching scripts from `--dry-run` to live production.

---

## 1. Build Gate & Decision Log (Pre-Phase 2 Sign-Off)
* **D1 (MVP Scope — 6 Modules, CONFIRMED 2026-12-18):** (1) Multi-Channel Order & Inventory Sync (Amazon SP-API, Flipkart XLSX, Meesho CSV, Own Webstore); (2) Barcode Wave-Picking, Scan-Pack & Packaging BOM; (3) Multi-State GST, Settlement Reco & Section 52 TCS / 194-O Ledger; (4) TDS 194C/194J Monthly Challan Guard & MSME Section 43B(h) Payment Priority; (5) Margin Floor, Price & Campaign Deal Lock Guard; (6) Daily 8:00 AM CEO Digest & AI Cost Governor.
* **D4 (Flipkart Ingestion — CONFIRMED 2026-12-18):** XLSX/CSV fallback for MVP (`scripts/sync_flipkart_csv.py`). Live Flipkart Seller API (`sync_flipkart.py`) deferred to Phase 2.
* **D6 (Current Anthropic Model Lineup):** Updated to `claude-haiku-5-5`, `claude-sonnet-5-5`, and `claude-opus-5-5` (see Section 4).
* **D8 (Approval Gate Policy):** Resolved — all automated price adjustments (`±2%`) and restock POs (`< ₹15,000`) create **`PENDING` draft records** in `AI Proposed Changes` for 1-click promoter approval; zero silent live mutations.
* **D9 (CA Tax Sign-Off):** `[PENDING CA SIGN-OFF]` — Tax rates, turnover thresholds, E-Way Bill limits, and retention schedules below are structural defaults awaiting Chartered Accountant confirmation.
* **Dashboard, Media & Export Rules (CONFIRMED 2026-12-18, owner):**
  * **Today's Net Orders:** Sales Order, `docstatus = 1`, `status` not in (`Cancelled`, `Closed`), `transaction_date = Today`.
  * **MSME Invoices Aged 30–45 Days (Query Report):** Purchase Invoice, `docstatus = 1`, `outstanding_amount > 0`, age 30–45 days, supplier `custom_msme_type` in (`Micro`, `Small`). `Medium` is flagged separately for CA review. Age runs from `Purchase Invoice.custom_acceptance_date` when recorded, otherwise from `posting_date` (CLAUDE.md §3A(5); CA to confirm under D9).
  * **Overdue Dispatch SLAs:** Sales Order, `docstatus = 1`, `per_delivered < 100`, `delivery_date <= Today`.
  * **SKU Gross Margin (Pre-Marketplace Fees) (Query Report, last 90 days):** billed amount − qty × `Item.valuation_rate`. This is **gross, not net**. Marketplace fees and RTO losses are excluded. The true **Net Contribution Margin** replaces this report once settlement reconciliation populates `custom_channel_fee_allocated` and `custom_rto_loss_allocated`.
  * **Provisional Book Output GST vs ITC (Query Report):** `Sales Taxes and Charges` (output GST, GST accounts) vs `Purchase Taxes and Charges` (ITC, GST accounts). Subtitle: *Provisional Book Output GST vs. Purchase ITC (Awaiting GSTR-2B & CA Sign-Off)*. These are provisional ledger totals, **not GSTR-3B liability**. Input-credit eligibility is not modelled. CA to confirm (D9).
  * **Report SQL:** read-only `SELECT` statements, checked locally for write keywords. Not yet run against the live ERP.
  * **Custom fields:** `setup_promoter_dashboard.py --apply` checks `Sales Order.custom_channel`, `Supplier.custom_msme_type`, `Supplier.custom_udyam_no` and `Item.custom_campaign_deal_lock` and `Purchase Invoice.custom_acceptance_date`, and creates any that are missing.
  * **Web image (WebP):** 1200×1200 px, under 250 KB.
  * **Flipkart image (JPEG):** 1500×1500 px, under 5 MB.
  * **Bulk XLSX (Flipkart, Meesho):** `verified: false`. Warnings stay on until real portal templates are placed in `data/imports/samples/` and inspected.
* **Product-scout rules (CONFIRMED 2026-12-21, owner):**
  * **Own Storefront 28% hard floor:** any candidate with Own Storefront net contribution margin below `28%` is strictly REJECTED, even when the blended four-channel margin is `>= 25%`.
  * **Git-ignored data:** `data/imports/` stays git-ignored so supplier quotes, competitor review exports and marketplace reports stay local or on the VPS. Committed test fixtures live in `scripts/tests/fixtures/`.
  * **Rate cards:** `data/rate_cards/amazon_fees.json`, `flipkart_fees.json` and `meesho_fees.json` stay `"verified": false`, with placeholder values, until live category referral slabs and Easy Ship / Ekart weight rates are entered and reviewed.
* **Courier rules (CONFIRMED 2026-12-21, owner):**
  * **COD block:** on COD orders above `₹1,500`, a courier whose zone RTO rate is above `10%` is not recommended. The threshold lives in `data/rate_cards/courier_rates.json` (`policy`).
  * **Zones (MVP):** state-based (`state_zone_map`, with `default_zone` for unmapped states). Pincode-level zones are deferred.
  * **Dispute sheets:** `weight_disputes_<YYYYMMDD>.csv` lists only AWBs with a recoverable overcharge above zero. Over-master-weight AWBs with no recoverable amount are counted in the summary, not disputed.
* **Export margin floor (CONFIRMED 2026-12-21, owner):**
  * **Floor basis:** the 25% (B2B Cargo and Amazon Global FBA) and 28% (B2C courier CSB-V) net margin floors apply to `core_margin_pct`, which excludes RoDTEP and Duty Drawback. This holds even after the incentive rates are CA-verified.
  * **Incentives as upside:** RoDTEP and DBK are reported in `total_margin_pct` only. They never lift a SKU over the floor.
  * **FEMA warnings:** standard exports warn at day 210 (270-day limit). Overseas FBA warehouse stock warns at day 390 (450-day limit). Both are 60 days before the limit.

---

## 2. Company & Legal Entity Profile
* **Company Legal Name:** `[REPLACE_COMPANY_LEGAL_NAME]`
* **Entity Type:** `[REPLACE: One Person Company (OPC) / Private Limited / Sole Proprietorship]`
* **Promoter / Director:** `[REPLACE_PROMOTER_NAME]` (Single Promoter)
* **Primary State & Registered Office:** Tamil Nadu, India (`[REPLACE_CITY_PINCODE]`)
* **Annualized Revenue Target:** ₹3,00,00,000/year (₹25,00,000/month | ~₹83,000/day | ~80–150 orders/day)
* **Active Catalog Cap:** **30 Active SKUs** (Strict 1-In, 1-Out replacement rule via `product-scout`)
* **Chartered Accountant (CA) Contact:** `[REPLACE_CA_NAME_EMAIL]`

### Statutory & Tax Identifiers (Subject to D9 CA Verification)
* **PAN:** `[REPLACE_COMPANY_PAN]`
* **TAN (for 194C/194J TDS):** `[REPLACE_COMPANY_TAN]`
* **Primary GSTIN (Tamil Nadu - 33):** `[REPLACE_33_PRIMARY_GSTIN]`
* **APOB / VPOB GSTINs (FBA / FBF States):**
  * Karnataka (29): `[REPLACE_29_GSTIN_OR_NA]`
  * Maharashtra (27): `[REPLACE_27_GSTIN_OR_NA]`
  * Haryana (06): `[REPLACE_06_GSTIN_OR_NA]`
* **E-Way Bill Thresholds (Verify with CA):**
  * Interstate Transfers / B2B Sales: `₹50,000`
  * Intra-State (Tamil Nadu): `₹1,00,000`
* **ESIC / EPF Headcount Watch (Tamil Nadu — Verify with CA):**
  * ESIC Threshold: `10 employees` (Alert at 8 staff)
  * EPF Threshold: `20 employees` (Alert at 17 staff)

---

## 3. Brand Identity & Copywriting Voice
* **Brand Name:** `[REPLACE_BRAND_NAME]`
* **Own Online Store URL:** `https://[REPLACE_STORE_DOMAIN]`
* **Brand Positioning:** `[REPLACE: e.g., Durable, thoughtfully engineered everyday home & utility essentials built for Indian households]`
* **Tone & Style Rules:**
  * Clear, benefit-first, practical Indian English—avoid exaggerated medical/miracle claims or banned superlatives (`#1 Best`, `100% Guaranteed`, `Miracle`).
  * **Amazon India:** 5 structured bullet points (ALL-CAPS benefit header + concise feature detail, max 200 chars per bullet) + backend search terms under 249 bytes (no commas, no competitor brand names).
  * **Flipkart:** Spec-accurate title, crisp feature highlights, and complete attribute mapping for F-Assured eligibility.
  * **Meesho:** Mobile-first, simple everyday language, clear size/dimension callouts to minimize size/expectation RTOs.
  * **Own Webstore & WhatsApp:** Warm, helpful, direct-to-consumer tone focused on warranty registration, usage tips, and repeat replenishment.

---

## 4. Financial, Margin & Staging Thresholds
* **Minimum Net Contribution Margin Floor (Live SKUs):** `25%` (after COGS, Packaging BOM, marketplace referral/closing fees, shipping, coupon/discount burn, and expected RTO cost)
* **Minimum Net Margin for New Product Candidates (`product-scout`):** `28%` (with a `15%–25%` category RTO buffer)
* **Maximum Allowed Promo / Coupon Stack Discount:** `15%` off MRP (never stackable with `Campaign / Deal Lock` items)
* **Fast-Track Staging Thresholds (Creates `PENDING` Approval Records Only — D8):**
  * Price adjustments within `±2%` that keep net margin `>= 28%`: **Stage as `PENDING` (Fast-Track Batch)**
  * Restock POs under `₹15,000` for Top-5 Hero SKUs: **Stage as `PENDING` Draft PO**
  * POs `> ₹15,000`, new product sourcing, AP payment batches & price drops `> 2%`: **Stage as `PENDING` (Detailed Review Required)**

### Banking, Overdraft (OD/CC) & Payment Gateways
* **Primary Bank & OD/CC Account:** `[REPLACE_BANK_NAME]` — Sanctioned Limit: `₹[REPLACE_OD_LIMIT]`
* **Drawing Power (DP) Hair-Cut Rules (7th-of-Month Bank Statement):**
  * Paid Inventory Valuation Hair-Cut: `25%` (75% eligible DP)
  * Eligible Trade Receivables (<90 days) Hair-Cut: `40%` (60% eligible DP)
  * Less: Unpaid Trade Creditors (Sundry Creditors)
* **Minimum Operating Cash Buffer (Before Daily OD Sweep):** `₹1,50,000`
* **Payment Gateways (Own Store):** `[REPLACE: Razorpay / Cashfree]` (T+2 settlement; ~2% fee + 18% GST)
* **Courier Partners:** `[REPLACE: Shiprocket / Delhivery]` (Twice-weekly COD remittance)

---

## 5. Infrastructure, Warehouses & API Endpoints
* **ERPNext Production URL:** `https://erp.[REPLACE_STORE_DOMAIN]`
* **ERPNext Staging Sandbox URL:** `https://staging.[REPLACE_STORE_DOMAIN]`
* **MinIO Endpoint & Buckets:** `https://media.[REPLACE_STORE_DOMAIN]`
  * Single bucket: `opalcom-media` (matches `scripts/media_pipeline.py`)
  * `opalcom-media/skus/` (Public CDN-cached product images)
  * `opalcom-media/returns/` (Unpacking videos & weight photos for Safe-T/SPF/weight disputes)
  * `opalcom-media/compliance-vault/` (GST certificates, Trademark `TM-A`/`R`, Brand Auth Letters, supplier GST invoices, LMPC packaging proofs)
* **Warehouses & Bin Layout in ERPNext:**
  * `Main Warehouse - TN` (`RACK-A1` through `RACK-D4`)
  * `Amazon FBA - [States]`
  * `Flipkart FBF - [States]`
  * `Returns Quarantine / QC - TN`
* **Courier Daily Pickup Cutoff Slots:**
  * Amazon Easy Ship / Self-Ship: `2:00 PM IST`
  * Flipkart Ekart / FBF: `4:00 PM IST`
  * Own Webstore / Meesho (Shiprocket/Delhivery): `5:00 PM IST`
* **AI Cost Governor Limits (`ai_cost_governor.py` — Updated Current Lineup D6):**
  * Daily API Spend Cap: `₹150/day` (~$1.75/day)
  * Routine Parsing / Formatting Model: `claude-haiku-5-5`
  * Standard Operations / Reconciliation Model: `claude-sonnet-5-5`
  * Deep Tax / CFO / Legal Audit Model: `claude-opus-5-5`

---

## 6. Marketplace Rate-Card & SLA Benchmarks
* **Rate-Card Drift Alert Threshold:** Flag any weekly settlement fee or shipping weight-slab charge deviating by `> 1.5%` from `data/rate_cards/`.
* **Claim Submission Deadlines (Alert 12 Hours Prior):**
  * Amazon Safe-T Claim Window: `48–72 hours` from return receipt
  * Flipkart Seller Protection Fund (SPF): `72 hours` from return delivery
  * Meesho Wrong/Damaged Return Ticket: `48 hours` from return delivery
* **Inventory Aging Liquidation Triggers (`liquidation-planner`):**
  * `30 Days`: Watchlist flag
  * `60 Days`: Auto-propose bundle with Hero SKU or `10%–15%` clearance coupon on Meesho/Webstore
  * `90 Days`: Mandatory clearance markdown before FBA/FBF long-term storage penalties apply

## Autonomous operations suite (build spec, CLAUDE.md §2A / D8)

- Every script defaults to dry-run and PENDING. Generating a proposal never executes it.
- Live writes need BOTH the `--live` flag AND `OPALCOM_LIVE_ENABLED=1`. Execution also needs an `APPROVED` record (set through `telegram_approver.py` or the staging file).
- Approval changes status only. Execution is a separate, audited step.
- Shared rules: `scripts/config/automation_rules.json` (margin floors, ad and COD thresholds, DP percentages, dead-stock rules). `ca_verified` stays false until the owner and CA review them.
- Email routing: `scripts/config/email_routes.json`. Ledger: `data/processed_emails.json`.
- Courier to Shiprocket ID map: `scripts/config/shiprocket_couriers.json`. Null IDs refuse live booking.
- Ship-to details for live booking are read from `data/imports/shiprocket_details/<SO>.json`. They are never staged.
- Telegram access: `TELEGRAM_CHAT_ID` plus `TELEGRAM_ALLOWED_USER_IDS`. Empty refuses everyone.
- The Haiku fallback is off unless `--ai-fallback` is passed. It needs confirmed Haiku prices in `scripts/config/ai_pricing.json`, which are null until the owner enters them.
- Bank drawing power is CALCULATED ONLY and is never shown as bank-approved.
