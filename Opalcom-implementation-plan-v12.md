# End-to-End AI E-Commerce Implementation Plan (30 SKUs | ₹25 Lakhs Monthly Volume) — v12 (Complete Enterprise Solo-Promoter Edition)

## 1. Executive Summary & Architectural Fit
Scaling to **₹25,00,000/month (~₹83,000/day | ₹3.0 Cr annualized run rate | ~80–150 orders/day)** across **30 SKUs** as a **single-promoter company** requires institutional-grade operational automation, active working capital optimization, and strict financial/tax guardrails. Your **ERPNext v15 + Frappe India Compliance** instance serves as the **single central database and system of record**, while lightweight open-source add-ons (**MinIO**, **Chatwoot**, **Uptime Kuma**) and **Claude Code** plug directly into it via REST APIs and webhooks on a single tuned VPS fronted by **Cloudflare Pro CDN**.

### Core Channels & Promotion Flows Covered
* **Amazon India** (SP-API + Multi-State FBA Regional Stock Transfers + Brand Registry Defense + Coupons/Vouchers)
* **Flipkart Seller Hub** (API / Settlement Sync + FBF Regional Warehouses + Promotional Offers)
* **Meesho Supplier Panel** (Automated CSV/Excel Ingestion, Price/Offer Sync & RTO Reconciliation)
* **Own Online Store & Direct CRM** (ERPNext Webshop / Next.js + Cloudflare Pro CDN + Razorpay/Cashfree + Coupon Codes + WhatsApp Repeat-Order Loop)
* **B2B / Wholesale & Corporate Gifting** (Tiered Price Lists, Volume Discounts, Proforma Quotes & B2B GST Invoicing)

### Complete End-to-End Modules Covered (v12 — Solo-Promoter ₹25L/Month Scale)
1. **Product Selection & Pre-Sourcing Margin Simulator** (Marketplace demand/competition gap analyzer + landed fee/RTO simulator before sourcing)
2. **Multi-State APOB/VPOB GST & Regional FBA/FBF Stock Transfers** (Multi-GSTIN accounting + automated E-Way Bills)
3. **Barcode-Driven Wave Picking, Scan-Pack Verification & Courier Cutoff Batching** (Zero mis-shipments at 80–150 orders/day)
4. **Weekly ABC Blind Cycle-Count & Inventory Shrinkage Audit** (Barcode cycle counts + >0.5% shrinkage variance alerts)
5. **COD Verification & RTO Prevention Firewall** (WhatsApp confirmation + high-RTO pincode hold)
6. **Product Bundling, Virtual Kits & Batch/Expiry/Serial Tracking** (Dynamic combo stock + FEFO/warranty checks)
7. **Packaging Material & Consumables BOM** (Auto-deducted box, flyer & label costs per SKU)
8. **Damaged Return, Fraud Claim & Volumetric Weight-Dispute Engine** (USB weighing scale + overhead video station + automated courier weight-dispute CSVs + Safe-T/SPF claims)
9. **Marketplace Account Suspension & IP / Trademark Defense Vault** (Compliance evidence vault in MinIO + daily hijacker/suppression alerts + instant POA generator)
10. **End-to-End Multi-State GST Filing, TCS/194-O & Section 44AB Tax Audit Readiness** (Direct GSTR-1 API Filing, GSTR-2B ITC, GSTR-3B Export, 100% Section 52 TCS & 194-O TDS recovery + Form 3CD working papers & >98% digital receipt guard)
11. **Automated Bank, Payment Gateway & COD Remittance Reconciliation** (UTR matching for Razorpay/Cashfree payouts, gateway fee GST ITC & courier COD remittance tracking)
12. **Payroll, EPF/ESIC Threshold Watch & Vendor/Contractor TDS (`Section 194C / 194J`)** (Automated monthly TDS calculation before the 7th deadline + Tamil Nadu ESIC/EPF headcount watch)
13. **Marketplace Policy, Commission & Weight-Slab Drift Monitor** (Versioned rate cards + settlement fee variance alerts)
14. **Automated Purchase Ordering, Regional Reorder, Supplier Rebates & MSME 43B(h) AP Batching** (Velocity POs, supplier volume rebates/credit notes, MSME <45-day payment priority & weekly NEFT/RTGS batches)
15. **Working Capital Credit Line / Overdraft & Monthly Drawing Power (DP) Engine** (Bank CC/OD limit utilization, daily surplus payout sweep & automated 7th-of-month Stock/Book-Debt DP Statement)
16. **Dead-Stock Liquidation & Bundle Clearance Engine** (30/60/90-day inventory aging alerts + automated clearance combos & markdowns before FBA/FBF storage penalties)
17. **Discount, Coupon Code & Promotional Offer Engine (`promo-coupon-manager` Skill)** (ERPNext Coupon Codes, Pricing Rules, margin-guarded webstore & marketplace coupons, bundle discounts, and post-purchase WhatsApp repeat coupons)
18. **B2B / Wholesale & Corporate Gifting Bulk Order Module** (Volume-tiered Price Lists, branded PDF quotes & GSTIN-validated B2B invoicing)
19. **30-Day Cash Flow Forecasting, Quarterly Advance Tax & Monthly CFO Close Pack** (Working capital projections, quarterly Advance Tax estimates, entity-conversion milestones & monthly P&L / Balance Sheet pack)
20. **Master Catalog, Channel Listing, Descriptions, Keyword Bank, Support & AI Cost Governor** (ERPNext custom fields + MinIO + Chatwoot + Uptime Kuma + Haiku/Sonnet token caps + Staging Sandbox)

---

## 2. Infrastructure & Cost Breakdown (₹25L/Month Scale)
Everything runs inside **ERPNext v15** as your core database, supported by open-source companion apps on one high-memory VPS:

| Component | Upgraded Specification (₹25L/Mo Scale) | Estimated Monthly Cost (INR) | Purpose |
| :--- | :--- | :--- | :--- |
| **Cloud VPS** | 12–16 vCPU, 24–32 GB RAM, 240 GB NVMe SSD (Ubuntu 24.04, Mumbai) | ₹4,800 – ₹7,200 | Runs ERPNext (Prod + Staging), MariaDB, Redis, MinIO, Chatwoot & Uptime Kuma |
| **CDN & Edge Caching** | Cloudflare Pro Plan | ₹1,700 | Accelerates Own Online Store, WAF bot protection & caches MinIO SKU images globally |
| **Core ERP & Multi-GST App** | ERPNext v15 + Frappe India Compliance (Open Source) | ₹0 (Self-hosted) | Multi-GSTIN branches, Pricing Rules/Coupons, E-Way Bills, Bank Reco, OD/CC DP, accounting |
| **GST GSP API Credits** | India Compliance API Credits (High-volume tier) | ₹500 – ₹900 | Multi-state GSTR-1 uploads, GSTR-2B syncs & automated FBA/B2B E-Way Bills |
| **Object Storage, Helpdesk & Monitoring** | MinIO + Chatwoot + Uptime Kuma (Open Source on same VPS) | ₹0 (Self-hosted) | SKU media, compliance/trademark vault, return videos, support desk & health alerts |
| **WhatsApp / Telegram Alerts** | Telegram Bot (Free) + WhatsApp Business API | ₹800 – ₹1,600 | 8 AM CEO digest, COD confirmation buttons & post-purchase QR coupon retention flows |
| **AI Brain & Automation** | Claude Pro / Max + Anthropic API (Haiku/Sonnet tiered routing) | ₹2,800 – ₹5,000 | Runs Claude Code CLI & `SKILL.md` workflows under strict daily token budget caps |
| **Off-Site Backups** | Backblaze B2 / AWS S3 (200 GB bucket via `rclone`) | ₹350 – ₹550 | Automated daily encrypted database & media disaster recovery backups |
| **Total Monthly Stack** | **Complete ₹25L/Mo Solo-Promoter System** | **~₹10,950 – ₹16,950/mo** | **~0.44% to 0.68% of your ₹25L monthly revenue** |

---

## 3. System Architecture & Workspace Structure

```text
/opt/ecommerce-brain/
├── CLAUDE.md                         # Master brand voice, GST/44AB rules, margin floors & promo guardrails
├── .mcp.json                         # MCP server configs (ERPNext API, Amazon SP-API, Filesystem)
├── skills/
│   ├── product-scout/SKILL.md            # Evaluates new product candidates (demand gap + landed margin simulator)
│   ├── listing-generator/SKILL.md        # Rules for Amazon bullets, Flipkart specs, Meesho copy
│   ├── keyword-auditor/SKILL.md          # Audits titles & backend search terms against Keyword Bank
│   ├── price-analyzer/SKILL.md           # Checks competitor prices vs. margin floor & Campaign Deal Locks
│   ├── promo-coupon-manager/SKILL.md     # Creates & audits ERPNext Coupon Codes, Pricing Rules & vendor rebates
│   ├── product-analyzer/SKILL.md         # Calculates true net profit (COGS + packaging + fees + discounts + RTO)
│   ├── liquidation-planner/SKILL.md      # Flags 60/90-day aged stock & drafts clearance bundles/markdowns
│   ├── reorder-planner/SKILL.md          # Forecasts 30-day SKU velocity + regional FBA/FBF replenishment
│   ├── ap-payment-batcher/SKILL.md       # Prioritizes MSME 43B(h) <45d invoices & builds NEFT/RTGS batch
│   ├── working-capital-od/SKILL.md       # Generates 7th-of-month Bank DP Statement & daily OD sweep advice
│   ├── b2b-quoter/SKILL.md               # Generates volume-tiered wholesale quotes & checks margin floors
│   ├── cashflow-forecaster/SKILL.md      # Projects 30-day net bank cash inflows vs. payables & OD limits
│   ├── cfo-monthly-close/SKILL.md        # Monthly reconciliation, Advance Tax estimate & Form 3CD pack
│   ├── claim-assistant/SKILL.md          # Prepares Safe-T/SPF claims & courier volumetric weight-dispute CSVs
│   ├── account-defense-poa/SKILL.md      # Monitors hijackers/suppressions & drafts POA/IP appeals from Vault
│   ├── bank-pg-reconcile/SKILL.md        # Reconciles bank UTRs, Razorpay/Cashfree settlements & COD remittances
│   ├── tds-payroll-auditor/SKILL.md      # Computes monthly 194C/194J TDS (by 3rd) & watches ESIC/EPF limits
│   ├── support-health-guard/SKILL.md     # Drafts customer replies, audits reviews & tracks dispatch SLAs
│   ├── settlement-reconcile/SKILL.md     # Matches payouts & audits >1.5% fee/weight-slab rate-card drift
│   ├── gst-filing-auditor/SKILL.md       # Multi-GSTIN GSTR-1/2B/3B + Section 52 TCS & 194-O TDS audit
│   └── security-audit/SKILL.md           # Weekly audit of staff RBAC, blind cycle counts & overrides
├── scripts/
│   ├── ai_cost_governor.py               # Routes tasks (Haiku vs. Sonnet/Opus) & enforces daily API token caps
│   ├── margin_simulator.py               # Simulates exact Amazon/Flipkart/Meesho fees, weight slabs & RTO buffer
│   ├── sync_meesho_csv.py                # Parses Meesho order, RTO & settlement sheets (--dry-run supported)
│   ├── sync_flipkart.py                  # Pulls Flipkart orders & FBF/seller settlements (--dry-run supported)
│   ├── courier_webhook.py                # Connects Shiprocket/Delhivery AWB & NDR updates to ERPNext
│   ├── cod_verifier.py                   # Triggers WhatsApp COD confirmation & holds unverified orders
│   ├── retention_qr_webhook.py           # Registers QR warranty scans into CRM & issues repeat coupon codes
│   ├── wave_picker.py                    # Batches daily orders by courier cutoff slot & warehouse bin
│   ├── cycle_count_generator.py          # Generates weekly blind ABC cycle-count sheets for warehouse staff
│   ├── image_formatter.py                # Resizes MinIO master images for Amazon/Flipkart/Meesho
│   └── backup_and_digest.py              # Runs rclone off-site backup & sends 8 AM Telegram/WhatsApp digest
└── data/
    ├── rate_cards/                       # Versioned amazon_fees.json, flipkart_fees.json, meesho_fees.json
    ├── imports/                          # Drop folder for settlement, courier weight bills, bank/PG & 26AS CSVs
    ├── staging_approvals/                # JSON/CSV queue of dry-run diffs, coupons, POs, AP batches & price edits
    └── usage_log.json                    # Daily LLM token consumption & API spend log
```

---

## 4. Phased 4-Week Implementation Roadmap (₹25L/Month Scale)

### Phase 1: Scaled Infrastructure, Multi-State GST, MSME/Tax Audit Setup & Compliance Vault (Week 1)
**Goal:** Deploy a 12–16 vCPU server with production + staging sites, AI cost controls, multi-GSTIN accounting, Bank OD/CC Drawing Power tracking, MSME 43B(h) supplier fields, Pricing Rules/Coupons, and staff permissions.

1. **Provision Scaled VPS, Staging Sandbox, Cloudflare Pro CDN & AI Cost Governor:**
   * Spin up an Ubuntu 24.04 VPS (**12–16 vCPU, 24–32 GB RAM**, Mumbai region) and install **ERPNext v15 + India Compliance** (`erp.yourdomain.com` + `staging.yourdomain.com`), **MinIO**, **Chatwoot**, and **Uptime Kuma**.
   * Tune Frappe `gunicorn` and `rq` background workers (`short`, `default`, `long` queues) and attach **Cloudflare Pro CDN + WAF**.
   * **AI Cost Governor (`ai_cost_governor.py`) & Dry-Run Guardrail:** Route routine formatting to Claude Haiku and audits to Sonnet/Opus under a hard daily spend cap (`/data/usage_log.json`), requiring `--dry-run` diffs before live marketplace writes.
2. **Configure Multi-State APOB/VPOB GST, Bank OD/CC Ledgers, Tax Audit (44AB) & TDS Categories:**
   * Add Company Branches & GSTINs in ERPNext for your primary state (Tamil Nadu) plus any Amazon FBA / Flipkart FBF APOB/VPOB states (e.g., Karnataka, Maharashtra, Haryana).
   * **Working Capital Credit Line / Overdraft:** Set up Bank OD/CC account ledgers with sanctioned credit limits and margin hair-cut rules (e.g., 25% on paid stock, 40% on receivables <90 days).
   * **Section 44AB Tax Audit & Immutable Ledgers:** Enable monthly accounting period closings, enforce >98% digital receipt tracking (cash vs. bank/UPI/marketplace), and configure **Section 52 GST TCS Receivable (0.5%)**, **Section 194-O TDS Receivable (0.1%)**, and **TDS Withholding Categories (`Section 194C` at 1%/2% and `Section 194J` at 10%)**.
   * Enable **"Restrict Changes to Transactions After Filing"** and **Automated NIC E-Way Bills** for interstate FBA/FBF transfers and B2B consignments crossing ₹50,000 (or ₹1,00,000 intra-state in Tamil Nadu).
3. **Build Marketplace Account & IP Defense Vault (MinIO) + Hardware Bench:**
   * Create `/compliance-vault/` in MinIO storing GST certificates, Trademark (`TM-A`/`R`) filings, Brand Authorization Letters, supplier GST invoices, and LMPC packaging photos.
   * Set up your warehouse packing/return bench with a **USB Digital Weighing Scale + Overhead Barcode/Video Camera** linked to MinIO.
4. **Configure 30 Master SKUs, Virtual Bundles, Discount/Coupon Rules & MSME Suppliers:**
   * Create warehouses with bin locations (`RACK-A1` to `RACK-D4`), `Marketplace FBA/FBF Stock` per state, and `Returns Quarantine/QC`.
   * Generate printable SKU barcodes (`Item Barcode`), configure **Batch/Expiry (FEFO)** or **Serial Number** tracking, define **Virtual Product Bundles**, link **Packaging Material BOMs**, and configure native **ERPNext Pricing Rules & Coupon Codes** (supporting flat/percentage discounts, BOGO/combo offers, first-order coupons, and expiry/usage caps) plus **Wholesale Tier 1/2 Price Lists**.
   * Add mandatory `msme_type` (`Micro`, `Small`, `Medium`, `Non-MSME`) and `udyam_no` fields on every **Supplier** master, plus a `Supplier Rebate / Volume Discount` ledger to track vendor credit notes.
5. **Configure Staff RBAC, Webstore, Courier Bridge & COD Firewall:**
   * Set up restricted ERPNext roles (`Warehouse Packer`, `Catalog & Support Executive`, `External CA`), connect **Shiprocket/Delhivery**, and activate `cod_verifier.py`.

---

### Phase 2: Multi-Channel Sync, Wave Packing, Weight Disputes, Bank Reco & Tax Filings (Week 2)
**Goal:** Handle 80–150 daily orders with zero mis-shipments, automate courier weight disputes and bank/PG reconciliation, and automate GST & TDS filings.

1. **Connect Amazon, Flipkart & Meesho with Branch GSTIN & Promo Accounting:**
   * Map Amazon SP-API, `sync_flipkart.py`, and `sync_meesho_csv.py` so orders book against the exact state GSTIN branch, separate **Pre-Invoice Trade Discounts** (reducing taxable value cleanly under GST Section 15(3)) from **Post-Sale Marketplace Coupons/Rebates**, and capture **E-Commerce Operator GSTINs** (**GSTR-1 Table 14/15**).
   * Route RTOs into `Returns Quarantine/QC` and auto-issue GST Credit Notes.
2. **Deploy Barcode Wave Picking & Weekly Blind ABC Cycle Counts (`wave_picker.py` & `cycle_count_generator.py`):**
   * Batch daily orders by courier pickup cutoff slot, enforce USB/Bluetooth barcode scan verification before sealing, and run **weekly blind ABC cycle counts** (top 10 hero SKUs every Friday; remaining 20 bi-weekly) flagging >0.5% shrinkage variance.
3. **Deploy Bank, Payment Gateway & COD Remittance Reconciliation (`bank-pg-reconcile` Skill):**
   * Reconcile current/OD account statements, **Razorpay/Cashfree** T+2 settlement CSVs, and **Shiprocket/Delhivery** COD remittance sheets in ERPNext—matching every UTR deposit to webstore invoices, auto-booking gateway fee expenses + 18% GST ITC, and flagging delayed courier COD remittances past 7 days.
4. **Deploy Rate-Card Drift, Damaged Return & Volumetric Weight-Dispute Recovery (`settlement-reconcile` & `claim-assistant`):**
   * Audit weekly marketplace fee deductions against `/data/rate_cards/` (>1.5% variance alert), draft **Amazon Safe-T / Flipkart SPF / Meesho Claims** with MinIO video evidence before 48h–72h deadlines, and compare weekly courier weight-billing invoices against master `Packaging BOM` weights to auto-generate bulk **Courier Weight-Dispute CSVs** with stamped SKU weight photos.
5. **Execute Multi-State GST Filing, TCS/194-O Recovery & Monthly 194C/194J TDS (`gst-filing-auditor` & `tds-payroll-auditor`):**
   * Submit GSTR-1 per state via API + EVC OTP, reconcile GSTR-2B ITC and Section 52 TCS cash ledger, export GSTR-3B summaries, reconcile **Section 194-O TDS** quarterly against **Form 26AS / AIS**, compute monthly `194C/194J` TDS by the **3rd** (for payment before the **7th**), and watch Tamil Nadu ESIC (10+ staff) / EPF (20+ staff) thresholds.

---

### Phase 3: Catalog, Account/IP Defense, Discount/Coupon Engine & Retention (Week 3)
**Goal:** Centralize SEO/listing management, automate margin-safe coupons and supplier rebates, protect branded listings, and streamline bulk B2B orders.

1. **Extend ERPNext `Item` DocType & Media Pipeline:**
   * Store channel-specific titles, bullet points, descriptions, `Keyword Bank` child tables, and listing statuses for all 30 SKUs and virtual bundles, backed by MinIO + Cloudflare CDN (`image_formatter.py`).
2. **Deploy Discount, Coupon Code & Supplier Rebate Manager (`promo-coupon-manager` Skill):**
   * **Customer Coupons & Marketplace Vouchers:** Generates single-use or campaign **ERPNext Coupon Codes** (e.g., `WELCOME10`, `REPEAT15`, cart-value thresholds) and Amazon/Flipkart/Meesho promotional vouchers while simulating post-discount net margin against `custom_min_margin_pct` so a coupon never stacks with a `Campaign Deal Lock` to cause a loss.
   * **Supplier Rebates & Volume Discounts:** Tracks quarterly vendor purchase targets and auto-reconciles supplier volume discount Credit Notes / Debit Notes in ERPNext.
3. **Deploy Marketplace Account & IP / Trademark Defense Monitor (`account-defense-poa` Skill):**
   * Daily scan of your 30 SKUs to detect unauthorized hijackers, ASIN suppressions, or listing tampering—automatically assembling **Plan of Action (POA)** drafts or **Brand Registry Infringement Reports** from `/compliance-vault/`.
4. **Deploy Post-Purchase WhatsApp Retention & B2B Wholesale Quoter (`retention_qr_webhook.py` & `b2b-quoter`):**
   * Capture package-insert QR warranty scans into ERPNext CRM for automated replenishment reminders and personalized ERPNext repeat coupon codes, and generate GSTIN-validated B2B bulk quotes with volume discounts and automatic E-Way Bills.
5. **Deploy Customer Support, Review & Account Health Guard (`support-health-guard` Skill):**
   * Connect Chatwoot to auto-draft tracking/warranty replies, analyze 1-star/2-star reviews weekly, and prevent dispatch SLA breaches.

---

### Phase 4: Product Selection, Liquidation, MSME AP Batching, OD Engine & CFO Close (Week 4)
**Goal:** Automate new SKU validation, dead-stock clearance, MSME-compliant vendor AP batches, active OD/CC Drawing Power management, and Section 44AB tax-audit-ready financial closes.

1. **Deploy Product Selection & Pre-Sourcing Margin Simulator (`product-scout` Skill + `margin_simulator.py`):**
   * Evaluates `New Product Candidates` via Amazon SP-API and category rank CSVs, simulating referral fees, weight slabs, packaging BOM, expected coupon/promo burn, and a 15%–25% RTO buffer—rejecting candidates below **25%–30% net contribution margin** before sample ordering.
2. **Deploy True Net Margin & Dead-Stock Liquidation Engine (`product-analyzer` & `liquidation-planner` Skills):**
   * Weekly SKU net profit scorecard (factoring in coupon/discount burn) plus **30 / 60 / 90+ day Inventory Aging** alerts—proposing clearance combos or timed coupon markdowns past 60 days before FBA/FBF storage surcharges hit.
3. **Deploy Competitor Pricing & Deal Event Readiness (`price-analyzer` Skill):**
   * Monitors Buy Box prices while enforcing `custom_min_margin_pct` and respecting `Campaign / Deal Lock` flags.
4. **Deploy Regional Reorder, MSME 43B(h) AP Batching, Working Capital OD Engine & CFO Close (`reorder-planner`, `ap-payment-batcher`, `working-capital-od`, `cashflow-forecaster` & `cfo-monthly-close` Skills):**
   * **MSME `Section 43B(h)` AP Payment Batching (`ap-payment-batcher`):** Groups due supplier, packaging, and courier invoices into weekly NEFT/RTGS payout files while automatically prioritizing **Micro & Small MSME** supplier invoices before **day 40** (and before March 31st) so zero expenses get disallowed under Section 43B(h).
   * **Working Capital Credit Line / Overdraft & Drawing Power (DP) Engine (`working-capital-od`):** Tracks live OD/CC limit utilization, calculates daily surplus marketplace payouts to sweep back into your OD account, and on the **5th of every month** auto-generates the bank-formatted **Stock & Book-Debt Drawing Power (DP) Statement** before the **7th deadline**.
   * **Monthly CFO Close, Advance Tax & Section 44AB Tax Audit Pack (`cfo-monthly-close`):** On the **5th of every month**, compiles a reconciled **Monthly P&L, Balance Sheet, Stock Valuation & Form 3CD Working Paper Pack** (verifying >98% digital receipts, quarterly Advance Tax installments due 15th June/Sept/Dec/March, and Proprietorship/OPC -> Pvt Ltd conversion milestones).
5. **Deploy Security Audit Trails, Monitoring & Human Approval Gates:**
   * **Staff Activity & Cycle-Count Audit (`security-audit` Skill)** + **Uptime Kuma + `rclone` Disaster Recovery** + **8:00 AM Telegram/WhatsApp CEO Digest**, with all high-impact actions gated behind `AI Proposed Changes`.

---

## 5. Operational Cadence (Daily, Weekly, Monthly & Quarterly)

| Frequency | Automated by Claude Code & Scripts | Human Action Required |
| :--- | :--- | :--- |
| **Every 15 Mins** | Syncs stock counts (by state warehouse & virtual bundle) across Amazon, Flipkart, Meesho, and Webstore. | None (Automated) |
| **Real-Time (Orders)** | Validates ERPNext Coupon Codes, sends WhatsApp COD confirmation buttons, holds unverified/high-RTO orders, and processes QR warranty CRM registrations + repeat coupons. | None (Automated) |
| **Daily (8 AM & 1 PM)** | Sends 8 AM CEO Digest (with OD utilization & daily LLM API spend); calculates daily OD surplus sweep amount (`working-capital-od`); runs hijacker/suppression check; batches orders into courier cutoff waves (`wave_picker.py`), deducts packaging BOM, and generates AWBs/E-Way Bills. | Scan-verify barcodes during packing, hand over to couriers, execute daily OD sweep transfer if flagged, and record/upload damaged return clips to MinIO. |
| **Twice Weekly** | Scans competitor prices (skipping `Deal Locked` SKUs), reconciles bank/Razorpay/COD UTR deposits (`bank-pg-reconcile`), and drafts margin-safe price/coupon updates, B2B quotes & urgent Safe-T/SPF claims. | Approve prices/coupons/quotes in `AI Proposed Changes` and submit drafted return/POA claims before deadlines. |
| **Weekly (Friday & Monday)** | Generates Friday blind ABC cycle-count sheet (`cycle_count_generator.py`); Monday reconciles payouts, audits >1.5% fee/weight-slab drift & generates bulk courier weight-dispute CSVs, runs 30-SKU Net Margin, Keyword & Aging audits, evaluates `New Product Candidates`, drafts POs, FBA transfers & MSME-prioritized NEFT/RTGS AP batches, and runs RBAC audit. | Warehouse staff completes Friday blind barcode cycle count; Monday you drop payout/weight bills into `/data/imports/` and approve POs, clearance bundles, weight disputes & bank AP batch. |
| **Monthly (3rd–7th)** | Runs `tds-payroll-auditor` (3rd) to compute 194C/194J TDS & check ESIC/EPF headcount; runs `cfo-monthly-close` & `working-capital-od` (5th) to generate the **P&L, Balance Sheet, Stock Valuation, Form 3CD Audit Pack & Bank Drawing Power (DP) Statement**. | Pay monthly TDS challan before the 7th, submit Bank DP Statement before the 7th, and review monthly financial pack with your CA. |
| **Monthly (1st–11th)** | Runs multi-GSTIN `gst-filing-auditor` to verify state-wise sales, pre-invoice discounts, E-Way Bills, and Section 52 TCS against marketplace GST reports. | Review GSTR-1 per state in ERPNext and submit via EVC OTP before the 11th. |
| **Monthly (14th–20th)** | Auto-pulls GSTR-2B per GSTIN via API, reconciles supplier, rebate & marketplace fee ITC, reconciles TCS cash ledger, and drafts GSTR-3B summaries. | Verify net payable tax per state, export GSTR-3B JSON/summary, and complete GST Portal payment before the 20th. |
| **Quarterly (Tax & Advance Tax)** | Reconciles **Section 194-O TDS** against **Form 26AS / AIS**, reconciles supplier volume rebates, estimates quarterly **Advance Tax** (by 5th of June/Sept/Dec/Mar), and checks entity-conversion thresholds. | Pay quarterly Advance Tax before the 15th and review Form 3CD / ITR progress with your CA. |

---

## 6. Immediate Day-1 Checklist (Solo-Promoter ₹25L/Month Scale)
- [ ] Provision a **12–16 vCPU / 24–32 GB RAM** Ubuntu 24.04 VPS (Mumbai region), attach **Cloudflare Pro CDN + WAF**, and install ERPNext v15 + Frappe India Compliance (Production + Staging sites), MinIO, Chatwoot, and Uptime Kuma.
- [ ] Configure primary + APOB/VPOB GSTINs, **Bank Overdraft / CC Account & Drawing Power (DP) rules**, **Section 52 TCS Receivable**, **Section 194-O TDS Receivable**, **TDS Withholding Categories (194C/194J)**, **ERPNext Pricing Rules / Coupon Codes**, and **Wholesale Tier 1/2 Price Lists**; enable NIC E-Way Bill & GSP API access.
- [ ] Upload GST certificates, Trademark (`TM-A`/`R`) filings, Brand Authorization Letters, and supplier tax invoices into MinIO `/compliance-vault/`, and set up your warehouse USB weighing scale + overhead video station.
- [ ] Prepare a master CSV of your **30 SKUs** (SKU Code, Barcode EAN/UPC, HSN Code, GST %, Landed Cost, Packaging BOM items, Selling Price, Wholesale Price, Minimum Margin %, Packed Dead/Volumetric Weight, Supplier MSME Udyam Type & Lead Time, Batch/Serial flag) and initialize `/data/rate_cards/`.
- [ ] Print bin location labels (`RACK-A1` etc.), SKU barcode stickers, and QR warranty/coupon package inserts; set up restricted **RBAC user logins** for warehouse staff and your CA.
- [ ] Initialize `/opt/ecommerce-brain/`, configure `ai_cost_governor.py`, and install **Claude Code CLI** to begin Phase 1 deployment in `--dry-run` mode.
