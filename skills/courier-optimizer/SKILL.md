---
name: courier-optimizer
description: Rank couriers for Own Storefront and self-ship orders by effective landed cost (freight, COD fee and RTO-weighted reverse loss), review zone RTO drift weekly, recommend courier priority and COD blocking rules, and audit courier billing for volumetric weight overcharges. All outputs are PENDING.
---

# Courier optimizer

## Scope
- Offline analysis only. `scripts/courier_rate_analyzer.py` reads `data/rate_cards/courier_rates.json` and local CSVs. It calls no courier API and books, pays or disputes nothing.
- Every output is `PENDING` for the promoter (CLAUDE.md §2A, D8). Dispute sheets go to couriers only after promoter approval.
- The rate card is a **template** (`verified: false`, placeholder rates and RTO baselines) until real carrier rate sheets are entered and reviewed.

## Before running
1. Confirm the rate card is current. Check `as_of` and `verified`. If `verified` is false, say so when reporting any recommendation.
2. For weight audits, confirm the billing export is the courier's own file. Column names are mapped as provisional until checked against each courier's real export.

## A. Quote a single order
```
python3 scripts/courier_rate_analyzer.py --mode quote --dry-run \
  --state TN --payment COD --order-value 1800 --dead-weight-g 900 \
  --length-cm 20 --width-cm 15 --height-cm 10
```
- Chargeable weight is the larger of dead weight and `L×W×H/5000`, rounded up to the next 0.5 kg.
- The zone comes from the destination state (`state_zone_map` in the rate card; unmapped states use `default_zone`).
- Effective landed cost = forward freight + COD fee + zone RTO % × (reverse freight + packaging loss on RTO). Carrier charges include GST.
- Output: `data/staging_approvals/courier_quotes_<YYYYMMDD>.json`, PENDING. The ranking is sorted by effective cost, with policy-blocked couriers last.
- The point of the ranking: a slightly dearer courier with a much lower RTO rate can beat a cheap courier with a high RTO rate. Do not pick on freight alone.

## B. Weekly zone RTO drift review
1. Export last week's delivery and RTO outcomes by courier and zone from ERPNext (Delivery Note status and returns). Until the ERPNext read is built, the owner supplies the export.
2. Update each courier-zone `rto_pct`, `avg_delivery_days` and `pickup_sla_score` in the rate card. Keep the old values in the change note. Do not overwrite history silently.
3. Flag any courier-zone whose RTO rate moved by more than 3 percentage points, or whose pickup SLA dropped below 0.85.
4. Recommend courier priority rules for the next week. Examples: send COD orders above ₹1,500 to couriers whose zone RTO is at or below 10%; route NE and J&K orders to the couriers with the best RTO for that zone.
5. Put the recommendation in a PENDING note. The promoter approves any change to the policy in `courier_rates.json` before it takes effect.

## C. COD blocking policy
- Current rule (`policy` in the rate card): on COD orders above **₹1,500**, a courier whose zone RTO rate is above **10%** is not recommended.
- Changing the threshold needs owner approval and a note in `context.md`.

## D. Weight-dispute audit (volumetric and billed-weight overcharges)
```
python3 scripts/courier_rate_analyzer.py --mode weight-audit --dry-run \
  --billing data/imports/courier_billing/<export>.csv --master-weights data/imports/master_weights.csv
```
- Flags every AWB where billed weight is above the SKU's master packed weight.
- Prices the master weight on the same courier and zone slab. Recoverable overcharge = billed amount − that price, floored at zero.
- Outputs: `weight_disputes_<YYYYMMDD>.csv` (only rows with a recoverable amount above zero) and `weight_audit_<YYYYMMDD>.json` (totals, skipped rows, and the count of rows flagged above master weight).
- Before uploading any dispute, attach the unpacking and weight video or photo from `opalcom-media/returns/`. Claims go out at least 12 hours before the courier's window closes (CLAUDE.md §3C(2)).

## Known gaps (stop and ask the owner, AGENTS.md §12)
- No live courier or aggregator rate API is connected. Rates come only from the rate card.
- The ERPNext master-weight read is not built. Pass a CSV with `--master-weights`.
- Pincode-level zones are not built. Zones are state-based.
- Billing export column names are provisional.
- Carrier GST treatment and the courier contracts need CA review (D9).
