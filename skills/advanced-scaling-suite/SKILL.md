---
name: advanced-scaling-suite
description: Use for five dry-run scaling workflows. Buy-Box repricing intelligence clamped above the 25% margin floor, SKU contribution quadrants with bundle, ad-cut and liquidation proposals, D2C replenishment and VIP retention campaigns, inter-state stock allocation to APOB and VPOB with GSTIN checks, and e-invoice IRN and e-way bill validation with the GSTR-2B hook. Every output is PENDING under D8 or ca_verified false under D9. Nothing is repriced, shipped, submitted or sent.
---

# Advanced Scaling Suite (dry-run playbooks)

All five scripts share three rules. They default to `--dry-run` and write staging files only. Their output is `status: PENDING`
(D8) and, for tax modules, `ca_verified: false` (D9). `--live` prints a refusal and exits 3 (CLAUDE.md §2A, D8). No script
changes a price, ad budget, listing, coupon, transfer, IRN, e-way bill, or GST portal record.

Run everything from the repository root. Outputs go to `data/staging_approvals/` (git-ignored). Fixtures are synthetic: fake
GSTINs such as `33AAAAA0000A1Z5`, fake PANs such as `ZZZZZ0000Z`, `.invalid` emails and fake phone numbers. Company identifiers
belong only in `data/company_profile.json` (git-ignored) or `COMPANY_*` in `.env`. No script writes a GSTIN value to its output.

Thresholds live in `scripts/config/advanced_scaling_rules.json`. The MARKETPLACE margin floor is read from
`scripts/config/automation_rules.json` (`margin.floor_pct.MARKETPLACE`, 25.0). `load_rules()` asserts it is 25.0.

## 1. Buy-Box repricing intelligence

**Script:** `python3 scripts/competitor_buybox_intel.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR]`
**Output:** `buybox_reprice_YYYYMMDD.json`, with `signals`, `all_results`, `counts` and `digest_lines`.

- **MARGIN_CAPTURE_HIKE:** a competitor is out of stock. Proposed price is our price × 1.05, capped at MRP.
- **BUYBOX_DEFENSE_DROP:** a competitor is in stock and cheaper. Proposed price is the competitor price minus the nudge
  (`buybox.nudge_inr`, ₹1.00), clamped to be strictly above the floor price. If the clamped price is not below our current
  price, the result is NO_SIGNAL.
- **LOCKED:** `custom_campaign_deal_lock == 1`. No price change is proposed (CLAUDE.md §2A.3).
- **Floor:** every proposal must keep net contribution margin at or above 25% (CLAUDE.md §2A.4). Floor prices come from
  `margin_rules.floor_price_inc_gst`.
- **Gate:** the promoter approves each price in the file. Nothing is pushed to a marketplace.
- This is an intelligence layer. `ad_margin_controller.evaluate_buybox` still owns the existing nudge proposals, and the two
  are not merged.

## 2. SKU contribution matrix and portfolio actions

**Script:** `python3 scripts/sku_contribution_matrix.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR]`
**Output:** `sku_portfolio_actions_YYYYMMDD.json`, with `quadrants`, `matrix`, `actions` and `digest_lines`.

- Contribution = net sales − (COGS + landed duty + ad spend + forward courier + RTO loss + marketplace commission + storage
  fee). Every cost line is included.
- Margin = contribution ÷ net sales. Velocity = days of stock.
- **STAR:** margin ≥ 15% and days of stock ≤ 60. No action.
- **CASH_COW:** margin ≥ 15% and days of stock > 60. Bundle proposal (`BUNDLE_TO_CLEAR`). No price change.
- **MARGIN_BLEEDER:** margin < 15% and days of stock ≤ 60. Ad-cut proposal of 50% of ad spend, with the post-cut margin
  reported. Still negative after the cut means COGS and price review is required.
- **DEAD_CASH_TRAP:** margin < 15% and days of stock > 60. Liquidation proposal at a 20% markdown. Status
  `BLOCKED_MARGIN_FLOOR` when the post-markdown margin is below 25%.
- **Gate:** each action needs promoter approval (D8). Nothing is discounted, bundled or cut.
- Unverified: the clearance floor check is a simplified one on net sales, which is an approximation. The exact check, with unit
  selling prices, runs in `margin_rules.py`. Quadrant thresholds (15%, 60 days) and the 50% and 20% percentages are planning
  defaults.

## 3. D2C replenishment and VIP retention

**Script:** `python3 scripts/d2c_retention_engine.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR]`
**Output:** `retention_campaigns_YYYYMMDD.json`, with `campaigns`, `skipped`, `vip_tiers` and `b2b_candidates`.

- Replenishment windows are 30, 60 and 90 days, with a ±5-day tolerance. A customer's median reorder gap must fall within a
  window. The campaign is due when days to due ≤ 7.
- Marketing consent must be `Y`. Otherwise the customer is skipped with `NO_MARKETING_CONSENT`.
- VIP tiers: lifetime spend ≥ ₹20,000 is VIP, and ≥ ₹50,000 is VIP_PLATINUM.
- B2B upgrade candidate: at least 3 orders of at least 20 units each.
- **Storefront link:** `{storefront_base_url}/products/{sku}?ref=retention`. It is empty with `STOREFRONT_URL_NOT_SET` while
  `storefront_base_url` is blank. Placeholder or non-https values give `STOREFRONT_URL_INVALID`. No commission-bearing marketplace
  link is produced.
- **Gate:** the promoter approves each campaign payload. Nothing is sent over WhatsApp or email. The WhatsApp template is not
  approved (see `skills/growth-and-ops-automation`).

## 4. Regional stock allocator (IST proposals)

**Script:** `python3 scripts/regional_stock_allocator.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR] [--profile PATH]`
**Output:** `ist_allocation_YYYYMMDD.json`, with `proposals`, `skipped` and `warnings`.

- Home hub is TN (Tamil Nadu). Regional hubs are APOB (for MH and KA) and VPOB (for DL and UP). Hub-to-state codes (APOB → 27,
  VPOB → 07) are UNVERIFIED placeholders for the owner to confirm.
- For each state, the saving per unit is the home fee minus the regional fee. Stock is allocated in order of total saving. A
  proposal is made only if the saving per unit exceeds the transfer cost per unit (`transfer_cost_per_unit_inr`, ₹4.00, an
  estimate). Units wanted = 30-day units × `cover_months` (1).
- **GSTIN check:** the source and destination branch GSTINs must be present and well-formed in the company profile. A missing
  profile gives `BLOCKED_PROFILE_ABSENT`. A missing value gives `BLOCKED_GSTIN_NOT_CONFIGURED`. A bad format gives
  `BLOCKED_GSTIN_FORMAT`. Any of these sets the proposal to `BLOCKED_GSTIN`. Only status values are written, never a GSTIN.
- **Tax treatment:** `transaction_type: INTER_STATE_STOCK_TRANSFER`, `taxable_sale: false`, `ca_verified: false` (CLAUDE.md §3A.1,
  D9). The e-way bill treatment of an inter-state transfer is a CA item.
- **Gate:** each transfer needs promoter approval (D8). No stock entry or shipment is created.

## 5. E-invoice and e-way bill bridge, GSTR-2B hook

**Script:** `python3 scripts/einvoice_eway_bridge.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR]`
**GSTR-2B normaliser:** `python3 scripts/einvoice_eway_bridge.py --gstr2b PATH --period YYYY-MM`
**Output:** `einvoice_ewb_YYYYMMDD.json` (validation), and `gstr2b_YYYY-MM.json` (normalised, read by `gst_filing_prep.py`).

- **IRN:** required for the supply types in config (B2B, SEZWP, SEZWOP, EXPWP, EXPWOP, DEXP). Checks include buyer GSTIN for B2B,
  HSN of 4, 6 or 8 digits, and total invoice value ≥ taxable value. Missing fields are listed by name.
- **E-way bill:** required only when the consignment value is strictly above ₹50,000. A consignment of exactly ₹50,000 is not
  required; ₹50,000.01 is. Requires distance and a transporter ID or vehicle number.
- **Payload:** the IRN payload is a local shape, marked `_submit: NOT_SUBMITTED`. Nothing is sent to the IRP or GSP.
- **GSTR-2B hook:** the normaliser reuses `parse_gstr2b.parse_official` when the file has a `data` key. It drops malformed supplier
  GSTIN rows to `invalid_rows`, sets `ca_verified: false`, and writes `gstr2b_<period>.json` (hyphenated period) for
  `gst_filing_prep.py`. `write_json` refuses `ca_verified: true`.
- **Gate:** D9. The packet stays `ca_verified: false` until the CA signs off. The module ships with `SCHEMA_VERIFIED = False`.
  Nothing is submitted to the IRP, the e-way bill portal or the GST portal.

Unverified, and must be confirmed before any live work: the NIC IRP and e-way bill key names (a subset only, not checked
against a GSP sandbox); the ERPNext doctype and field names used to build these inputs (see
`doc/agent/ERP_GST_FIELD_MAPPINGS.md`); the GSTR-2B official JSON layout; and the statutory thresholds and supply-type list.

## Tests and verification

- `python3 -m unittest discover -s scripts/tests -t scripts/tests` runs `test_advanced_scaling_suite.py` with the rest of the suite.
- `python3 scripts/verify_vps_dryrun.py` runs `check_advanced_scaling()`: a PENDING dry-run check for each script with fixture
  counts, the IST absent-profile block, a no-GSTIN-in-output check, and `--live` exit 3 for all five scripts.

## Owner decisions still open (CA and promoter)

- Hub-to-state codes for APOB and VPOB, and the transfer cost and cover months.
- Storefront base URL for retention links (blank until set).
- The CA sign-off on all D9 items: IRN, e-way bill, IST treatment, ITC and the GSTR-2B hook.
