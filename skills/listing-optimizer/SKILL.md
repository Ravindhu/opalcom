---
name: listing-optimizer
description: Draft Amazon, Flipkart, Meesho and webstore listing copy from SKU specs and the keyword bank, stage it as PENDING for promoter approval, and export approved listings only.
---

# Listing optimizer

## Scope
- Writes listing copy only (title, 5 bullets, backend keywords, description). It never changes a price.
- Copy is drafted with `claude-sonnet-5-5` (CLAUDE.md §2B). The call is logged through `log_ai_usage.py`.
- Nothing goes live from this skill. Export is for approved records only, and live publishing is not built.

## Before running
1. Check the token budget: `python3 scripts/ai_cost_governor.py status`. Stop if the state is `HALT_NON_CRITICAL`.
2. For live drafting, confirm `.env` has a real `ANTHROPIC_API_KEY` and `scripts/config/ai_pricing.json` has every price filled in. Until the owner fills in the prices, live runs refuse (fail closed).
3. Confirm the specs source with the owner. Use `--from-erp` only after the `Keyword Bank` doctype and its fields are verified on the live ERP.

## Steps
1. Dry run (no model call, no ERP write):
   `python3 scripts/optimize_listing.py --specs data/imports/listing_specs.json --dry-run`
   Each SKU is staged to `data/staging_approvals/listings_<SKU>.json` with `"status": "PENDING"` and `"model_called": false`. Review the `issues` list.
2. Live drafting, after the checks above:
   `python3 scripts/optimize_listing.py --specs data/imports/listing_specs.json`
   Or read specs from ERPNext: `--from-erp --skus SKU1,SKU2` (read-only).
3. The promoter reviews each `listings_<SKU>.json`. Only the promoter sets `"status": "APPROVED"` and `"approved_by"`. Editing `content` after approval invalidates it (`content_hash` check), so it must be approved again.
4. Export approved records: `python3 scripts/optimize_listing.py --publish-approved --dry-run`
   This writes `flipkart_bulk_PROVISIONAL.xlsx` and `meesho_bulk_PROVISIONAL.xlsx` to `data/staging_approvals/exports/`. Those layouts must be checked against the live bulk templates before upload.

## Rules enforced in code
- Amazon bullets: at most 200 characters each, exactly 5 bullets.
- Title: at most 150 characters.
- Backend keywords: at most 249 bytes, no commas.
- Banned phrases: `#1 Best`, `100% Guaranteed`, `Miracle`.
- Deal lock: `custom_campaign_deal_lock == 1` blocks any price change (`validate_price_change`).
- Margin floor: any proposed price must keep net margin at or above `custom_min_margin_pct`.

## Not built (stop and ask the owner, AGENTS.md §12)
- Amazon SP-API listing push and Webshop push. `--publish-approved` without `--dry-run` exits 3.
- Flipkart and Meesho bulk XLSX templates are provisional.
- The `Keyword Bank` doctype and its field names are not verified against the live ERP.
