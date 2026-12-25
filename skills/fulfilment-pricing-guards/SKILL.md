---
name: fulfilment-pricing-guards
description: Use for four dry-run guards. Barcode scan verification before a parcel is sealed (only exact matches are sealable), coupon and discount margin checks (deal locks and channel margin floors), marketplace fee drift alerts above 1.5% against verified rate cards, and own-webstore order CSV ingest with a provisional mapping. Every output is PENDING under D8. Nothing is sealed, published, disputed or posted.
---

# Fulfilment and Pricing Guards (dry-run playbooks)

All four scripts share three rules. They write staging files only, with `status: PENDING` (D8). `--live` prints a refusal and exits 3 (CLAUDE.md §2A, D8). None of them seals a parcel, publishes a coupon, files a fee dispute, or writes to ERPNext. Run everything from the repository root. Outputs go to `data/staging_approvals/` (git-ignored). Fixtures are synthetic: fake order IDs (`ORD-FAKE-…`, `WEB-FAKE-…`), and fake GTIN codes with valid GS1 check digits.

## 1. Barcode scan verification before seal (FR-08)

**Script:** `python3 scripts/scan_pack_verifier.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR]`
**Inputs:** `pick_list.csv` (order_id, sku, barcode, qty) and `scan_log.csv` (order_id, scanned_barcode, scanned_at)
**Output:** `scan_verify_YYYYMMDD.json`, with `orders`, `sealable`, `blocked`, `counts` and `digest_lines`.

- Each barcode must pass the GS1 check digit and a GTIN length (8, 12, 13 or 14). A mistyped code is caught here, before it reaches a courier.
- Each order's scanned units must match its pick list exactly, unit for unit.
- Statuses: `VERIFIED` (the only sealable status), `INCOMPLETE_SCAN`, `WRONG_ITEM_SCANNED` (also extra units beyond the picked quantity), `NOT_SCANNED`, `BAD_BARCODE`, `UNKNOWN_ORDER`.
- **Gate:** sealing stays a bench action. This script only says which orders may be sealed.

## 2. Coupon and discount margin guard (FR-19)

**Script:** `python3 scripts/coupon_margin_guard.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR]`
**Inputs:** `sku_economics.csv` (price, GST %, fee %, variable cost, `campaign_deal_lock`) and `coupons.csv` (coupon_code, sku, channel, discount_pct, stackable)
**Output:** `coupon_guard_YYYYMMDD.json`, with `coupons`, `counts` and the channel floors used.

- `BLOCKED_DEAL_LOCK`: the SKU has `campaign_deal_lock = 1`. No coupon, stackable or not (CLAUDE §2A.3).
- `BLOCKED_MARGIN_FLOOR`: the post-discount net margin falls below the channel floor, STOREFRONT 28% or MARKETPLACE 25% (CLAUDE §2A.4, `automation_rules.json`).
- `PENDING`: passes both checks. The post-discount price is rounded up to the paisa. The packet also gives the lowest allowed price for the channel.
- Also refused: `UNKNOWN_SKU`, `INVALID_DISCOUNT` (must be above 0 and below 100), `INVALID_CHANNEL`.
- **Gate:** each passing coupon needs promoter approval (D8). Nothing is published.

## 3. Marketplace fee drift vs rate cards (FR-16)

**Script:** `python3 scripts/rate_card_drift.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR] [--rate-card-dir DIR]`
**Inputs:** `settlement_fee_lines.csv` (channel, order_id, sku, order_value_inr, weight_kg, fee_deducted_inr) and the rate cards in `data/rate_cards/<channel>_fees.json`
**Output:** `rate_drift_YYYYMMDD.json`, with `card_status`, `lines`, `alert_count` and `digest_lines`.

- Expected fee = order value × commission % + closing fee + fixed fee + collection fee + the shipping slab for the weight, then plus fee GST.
- Alert when the variance is strictly above 1.5% (`automation_rules.json` → `rate_drift.alert_pct`). Exactly 1.5% is not an alert.
- **Gate:** a rate card is used only when `verified` is true. The placeholder cards in `data/rate_cards` give `BLOCKED_UNVERIFIED_RATE_CARD`, so the script raises no alert from placeholder rates. A missing card gives `BLOCKED_NO_RATE_CARD`. A weight above the last slab gives `NO_SLAB_FOR_WEIGHT`.
- This is a structural model. Verify the rate card against the seller fee schedule before acting on an alert.

## 4. Own webstore order ingest (M1, provisional)

**Script:** `python3 scripts/sync_webstore_csv.py --input data/imports/webstore/orders.csv [--staging-dir DIR]`
**Output:** a PENDING `ORDER_IMPORT` proposal in the staging folder, through the same normaliser as the marketplace imports.

- Duplicates are skipped on (channel order ID, SKU) (FR-07). A conflicting duplicate is held for review.
- The staged payload carries `mapping_verified`. It is `false` until the column mapping is checked against a real webstore export (`config/channel_mappings.json`, `webstore`). The run summary also warns.
- Column names are guesses from the Flipkart layout. Do not set `verified: true` until a real export confirms them.

## Tests and verification

- `python3 -m unittest discover -s scripts/tests -t scripts/tests` runs `test_implementation_gaps.py` with the rest of the suite.
- `python3 scripts/verify_vps_dryrun.py` runs `check_implementation_gaps()`: a dry-run check for each script with fixture results, the drift gate on placeholder rate cards, and `--live` exit 3 for the three guards.

## Owner and CA items still open

- Verified marketplace fee schedules for Amazon, Flipkart and Meesho (O4 in `doc/agent/IMPLEMENTATION_PLAN.md`). Without them the drift alerts stay blocked.
- A real webstore order export, to verify the column mapping.
- The floors (28% storefront, 25% marketplace) are the confirmed values in `automation_rules.json`. Any change is an owner decision.
