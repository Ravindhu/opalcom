# context.md — Company Profile, Brand Context & Operational Parameters

> **Note:** Update placeholder values (`[REPLACE_...]`) with your exact company credentials before switching scripts from `--dry-run` to live production.

---

## 1. Company & Legal Entity Profile
* **Company Legal Name:** `[REPLACE_COMPANY_LEGAL_NAME]`
* **Entity Type:** `[REPLACE: One Person Company (OPC) / Private Limited / Sole Proprietorship]`
* **Promoter / Director:** `[REPLACE_PROMOTER_NAME]` (Single Promoter)
* **Primary State & Registered Office:** Tamil Nadu, India (`[REPLACE_CITY_PINCODE]`)
* **Annualized Revenue Target:** ₹3,00,00,000/year (₹25,00,000/month | ~₹83,000/day | ~80–150 orders/day)
* **Active Catalog Cap:** **30 Active SKUs** (Strict 1-In, 1-Out replacement rule via `product-scout`)
* **Chartered Accountant (CA) Contact:** `[REPLACE_CA_NAME_EMAIL]`

### Statutory & Tax Identifiers
* **PAN:** `[REPLACE_COMPANY_PAN]`
* **TAN (for 194C/194J TDS):** `[REPLACE_COMPANY_TAN]`
* **Primary GSTIN (Tamil Nadu - 33):** `[REPLACE_33_PRIMARY_GSTIN]`
* **APOB / VPOB GSTINs (FBA / FBF States):**
  * Karnataka (29): `[REPLACE_29_GSTIN_OR_NA]`
  * Maharashtra (27): `[REPLACE_27_GSTIN_OR_NA]`
  * Haryana (06): `[REPLACE_06_GSTIN_OR_NA]`
* **E-Way Bill Thresholds:**
  * Interstate Transfers / B2B Sales: `₹50,000`
  * Intra-State (Tamil Nadu): `₹1,00,000`
* **ESIC / EPF Headcount Watch (Tamil Nadu):**
  * ESIC Threshold: `10 employees` (Alert at 8 staff)
  * EPF Threshold: `20 employees` (Alert at 17 staff)

---

## 2. Brand Identity & Copywriting Voice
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

## 3. Financial, Margin & Working Capital Thresholds
* **Minimum Net Contribution Margin Floor (Live SKUs):** `25%` (after COGS, Packaging BOM, marketplace referral/closing fees, shipping, coupon/discount burn, and expected RTO cost)
* **Minimum Net Margin for New Product Candidates (`product-scout`):** `28%` (with a `15%–25%` category RTO buffer)
* **Maximum Allowed Promo / Coupon Stack Discount:** `15%` off MRP (never stackable with `Campaign / Deal Lock` items)
* **Auto-Approve Thresholds (Founder Time-Protection):**
  * Price adjustments within `±2%` that keep net margin `>= 28%`: **Auto-Stage / Fast-Track**
  * Restock POs under `₹15,000` for Top-5 Hero SKUs: **Auto-Draft for 1-Click Approval**
  * POs `> ₹15,000`, new product sourcing, AP payment batches & price drops `> 2%`: **Mandatory Human Approval**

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

## 4. Infrastructure, Warehouses & API Endpoints
* **ERPNext Production URL:** `https://erp.[REPLACE_STORE_DOMAIN]`
* **ERPNext Staging Sandbox URL:** `https://staging.[REPLACE_STORE_DOMAIN]`
* **MinIO Endpoint & Buckets:** `https://media.[REPLACE_STORE_DOMAIN]`
  * `sku-media/` (Public CDN-cached product images)
  * `returns-evidence/` (Unpacking videos & weight photos for Safe-T/SPF/weight disputes)
  * `compliance-vault/` (GST certificates, Trademark `TM-A`/`R`, Brand Auth Letters, supplier GST invoices, LMPC packaging proofs)
* **Warehouses & Bin Layout in ERPNext:**
  * `Main Warehouse - TN` (`RACK-A1` through `RACK-D4`)
  * `Amazon FBA - [States]`
  * `Flipkart FBF - [States]`
  * `Returns Quarantine / QC - TN`
* **Courier Daily Pickup Cutoff Slots:**
  * Amazon Easy Ship / Self-Ship: `2:00 PM IST`
  * Flipkart Ekart / FBF: `4:00 PM IST`
  * Own Webstore / Meesho (Shiprocket/Delhivery): `5:00 PM IST`
* **AI Cost Governor Limits (`ai_cost_governor.py`):**
  * Daily API Spend Cap: `₹150/day` (~$1.75/day)
  * Routine Tasks Model: `claude-haiku-4-5`
  * Audit / CFO / Legal Tasks Model: `claude-sonnet-4-6`

---

## 5. Marketplace Rate-Card & SLA Benchmarks
* **Rate-Card Drift Alert Threshold:** Flag any weekly settlement fee or shipping weight-slab charge deviating by `> 1.5%` from `/opt/ecommerce-brain/data/rate_cards/`.
* **Claim Submission Deadlines (Alert 12 Hours Prior):**
  * Amazon Safe-T Claim Window: `48–72 hours` from return receipt
  * Flipkart Seller Protection Fund (SPF): `72 hours` from return delivery
  * Meesho Wrong/Damaged Return Ticket: `48 hours` from return delivery
* **Inventory Aging Liquidation Triggers (`liquidation-planner`):**
  * `30 Days`: Watchlist flag
  * `60 Days`: Auto-propose bundle with Hero SKU or `10%–15%` clearance coupon on Meesho/Webstore
  * `90 Days`: Mandatory clearance markdown before FBA/FBF long-term storage penalties apply
