---
name: cash-and-returns-recon
description: Use for two dry-run cash and returns workflows. Razorpay settlement and bank reconciliation (gross collections, MDR, 18% GST on fee split IGST or CGST and SGST, net payout matched by UTR, staged Journal Entry and Payment Entry payloads) and RTO grading with Amazon Safe-T, Flipkart SPF and Meesho claim drafts plus ERPNext stock transfers. Every output is PENDING under D8 and ca_verified false under D9. Nothing is posted, filed or moved.
---

# Cash and Returns Reconciliation (dry-run playbooks)

Both scripts share three rules. They write staging files only, with `status: PENDING` (D8). Tax and accounting outputs stay
`ca_verified: false` (D9). `--live` prints a refusal and exits 3 (CLAUDE.md §2A, D8). No script posts to ERPNext, pulls from
Razorpay, moves money, files a marketplace claim, uploads to MinIO, or submits to the GST portal.

Run from the repository root. Outputs go to `data/staging_approvals/` (git-ignored). Fixtures are synthetic: fake UTRs
(`FAKEUTR-…`), fake AWBs (`FAKEAWB…`), fake order IDs, and the fake gateway GSTIN `29AAAAA0000A1Z5`.

Thresholds and ledger names live in `scripts/config/cash_returns_rules.json`. The file is `ca_verified: false`, and the
scripts refuse to run if that flag changes.

## 1. Razorpay settlement and bank reconciler

**Script:** `python3 scripts/razorpay_bank_recon.py --dry-run --as-of YYYY-MM-DD [--period YYYY-MM] [--input-dir DIR] [--profile PATH]`
**Inputs (per period):** `razorpay_payments_<period>.csv`, `razorpay_settlements_<period>.csv`, `bank_credits_<period>.csv`
**Output:** `razorpay_recon_YYYYMMDD.json`, with `settlements`, `journal_entries`, `payment_entries`, `unmatched_bank_lines`, `totals` and `digest_lines`.

Per settlement, the script computes:
- **Gross customer collections:** sum of captured amounts. Credited to the Razorpay Clearing account.
- **Refunds and lost chargebacks:** debited to the Razorpay Clearing account. Only disputes with status `LOST` are deducted.
- **MDR fee:** the actual `fee_paise` column. It goes to Payment Gateway Charges.
- **GST on fee:** the posted tax. Checked against 18% of the fee within ₹0.50. Split as IGST when the gateway GSTIN state differs from the supplier state (33), and as CGST and SGST (each half, odd paise to SGST) when it matches. Posted to the Input GST ledgers.
- **Net payout:** gross − refunds − lost chargebacks − fee − GST. Compared with the stated settlement amount and with the bank credit matched by UTR.

Exceptions:
- `NET_MISMATCH` (blocking): stated settlement differs from the computed net by more than ₹0.50.
- `GST_RATE_MISMATCH` (blocking): posted GST differs from 18% of the fee by more than ₹0.50.
- `GST_SPLIT_BLOCKED` (blocking): the gateway GSTIN is absent, a placeholder, or malformed. The GSTIN itself is never printed.
- `UNMATCHED_UTR`: no bank credit with the settlement UTR. The JE stays PENDING with this flag.
- `PENNY_VARIANCE`: settlement minus bank credit is above ₹0.50. Exactly ₹0.50 is accepted.
- `OPEN_DISPUTE_EXPOSURE` (information): open disputes are reported, not deducted.
- Bank credits whose description says RAZORPAY and whose UTR matches no settlement are listed as unmatched bank lines. Other bank credits are ignored.

**Journal Entry per settlement:**
- Cr Razorpay Clearing (gross)
- Dr Razorpay Clearing (refunds and lost chargebacks, when present)
- Dr Payment Gateway Charges (MDR fee)
- Dr Input GST (IGST, or CGST and SGST)
- Dr Bank (net)

Each JE is checked for balance. A JE with a blocking exception has status `BLOCKED`. Otherwise it is `PENDING`.

**Payment Entry per B2B payment link:** a receipt against the Sales Invoice in `invoice_ref`, paid to Razorpay Clearing, with
the gross amount. Fee and GST are not repeated here, because the settlement JE posts them. A payment link without an invoice
reference is `BLOCKED`.

**Gate:** D8. The promoter approves each JE and Payment Entry before anything is entered in ERPNext. D9: the CA confirms the
GST treatment of the gateway fee and the ITC eligibility before any entry is posted.

**Approved event export.** `razorpay_webhook_receiver.py --export-approved [--period YYYY-MM]` writes the input CSVs this
reconciler reads (`razorpay_payments_<period>.csv`, `razorpay_settlements_<period>.csv`) into `data/razorpay_recon_input/`.
It reads only records with status `APPROVED` and action `RAZORPAY_EVENT_IMPORT`. PENDING and REJECTED records are never read
into an export. Each `payment_id` and `settlement_id` is exported once: `data/razorpay_export_receipts.json` keeps the exported
rows and the source proposals, so a repeat run reports `NOTHING_NEW` and leaves the files unchanged. Rows outside the period
are counted and skipped. Files are local only. Nothing is posted, and the bank statement is still supplied separately
(`bank_credits_<period>.csv`).

**Overlap:** `reconcile_settlements.py` checks the webstore gateway CSV in paise. This module adds the Razorpay split, the
ERPNext entry payloads and the UTR match.

**Unverified:** the ERPNext account names (placeholders in config), the posting model for B2C collections (the B2C sales
invoice must debit Razorpay Clearing; CA to confirm), the Razorpay settlement and dispute column layout (the fixture
layout is ours, not an export format), and the bank statement format.

## 2. RTO grading and marketplace claim drafts

**Script:** `python3 scripts/rto_claims_prep.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR]`
**Input:** `returns_scan_log.csv` (return unboxing scan log, one row per unit)
**Output:** `rto_claims_YYYYMMDD.json`, with `units`, `claims`, `not_drafted`, `stock_entries`, `bucket_counts` and `digest_lines`.

**Grading.** Each unit's scanner condition code maps to one of three buckets:

| Condition code | Bucket | Defect code | Destination warehouse |
|---|---|---|---|
| `OK_SEALED` | RESELLABLE | none | Good Warehouse |
| `OPENED_USED_GOOD` | REFURBISHABLE | none | QC / Repack Warehouse |
| `OPENED_DAMAGED` | WRITE_OFF_CLAIM | DAMAGED_TRANSIT | Write-Off / Claim Warehouse |
| `EMPTY_BOX` | WRITE_OFF_CLAIM | EMPTY_BOX | Write-Off / Claim Warehouse |
| `WRONG_ITEM` | WRITE_OFF_CLAIM | WRONG_ITEM_RETURNED | Write-Off / Claim Warehouse |

An unknown condition code refuses the run.

**Claim drafts.** A WRITE_OFF_CLAIM unit becomes a claim packet only when every gate passes:
1. The platform has a claim path: AMAZON → `AMAZON_SAFE_T`, FLIPKART → `FLIPKART_SPF`, MEESHO → `MEESHO_CLAIM`. WEBSHOP has no claim path (`NO_CLAIM_PATH`).
2. The unboxing photo key is present and well-formed (`returns/<AWB>/<file>`). Otherwise `NO_PHOTO_EVIDENCE`.
3. The claim window is present (`CLAIM_WINDOW_MISSING`) and still open (`CLAIM_WINDOW_CLOSED` when the as-of date is at or past the window end).
4. The claim value is above zero and no higher than the order value (`CLAIM_VALUE_ZERO`, `CLAIM_VALUE_EXCEEDS_ORDER`).

A packet carries: claim ID, claim type, order ID, AWB, return tracking ID, SKU, defect code, payment mode, photo references
(`s3://opalcom-media/<key>`), claim value, order value, window end, draft-by time (window end minus 12 hours), and status
`PENDING`. If the as-of time is past the draft-by time, the packet carries a `LATE_DRAFT` warning. It is still staged.

**Photo evidence** is an internal MinIO reference. No public URL is written. Public links need `RETURN_EVIDENCE_PUBLIC_BASE_URL`
(see `return_station.py`).

**Stock Entries.** Every unit gets a Stock Entry (Material Transfer) payload from the returns transit warehouse to its
destination warehouse, quantity 1, `NOT_SUBMITTED`, status `PENDING`.

**Staging into the approval queue (opt-in).** `rto_claims_prep.py --staging-dir <dir>` also stages one `PENDING` record of
action `RTO_CLAIM_DRAFTS` holding the claim packets. Without `--staging-dir` only the packet file is written. Nothing is staged
when no claim is drafted. Each record has a unique file name, so an approved record is never overwritten.

**Gate:** D8. The promoter approves each claim before it is filed on a seller portal, and each transfer before it is entered
in ERPNext.

**Unverified:** Safe-T, SPF and Meesho claim field names (not checked against the seller portals); the warehouse names (placeholders in config); the marketplace claim windows (48 to 72 hours; the fixture dates are synthetic).

## 3. Shared UTR matching (`scripts/utr_match.py`)

Both reconcilers use one matcher, so UTR logic is not duplicated:
- `index_bank` indexes bank rows by trimmed UTR. Blank UTRs are skipped. Duplicate bank UTRs are reported, never silently merged.
- `within` checks an amount against a tolerance. Gateway reconciliation (`reconcile_settlements.py`) keeps its documented ₹1.00 rule. Razorpay (`razorpay_bank_recon.py`) uses ₹0.50 from `cash_returns_rules.json`.
- `match_utrs` gives the three-way split: matched, settlement without bank, and bank without settlement.

The tolerances still differ. Unifying them changes gateway outcomes at the boundary, so it is an owner decision (see plan §4).

## Tests and verification

- `scripts/tests/test_round_closures.py` covers the approved-only export (PENDING and REJECTED excluded, header match with the reconciler fixtures, re-run and duplicate-row dedupe, period filter, invalid period) and the opt-in staging of RTO and WhatsApp records (PENDING, never APPROVED, nothing staged without the flag).
- `python3 -m unittest discover -s scripts/tests -t scripts/tests` runs `test_cash_and_returns_recon.py` with the rest of the suite. It covers the split maths, GST rate and split, blocked profile, UTR and penny tolerance, balanced JEs, Payment Entries, the three RTO buckets, every claim gate, stock-entry targets, fixture hygiene and `--live` exit 3.
- `python3 scripts/verify_vps_dryrun.py` runs `check_cash_and_returns()`: a PENDING dry-run for each script with fixture counts, the blocked JEs with no gateway profile, no gateway GSTIN in output, and `--live` exit 3 for both.

## Owner and CA decisions still open

- 194J sub-codes in the TDS and MSME views: `194J_PROF` at 10% (professional) and `194J_FTS` at 2% (technical services), each with a ₹50,000 aggregate threshold. The owner has confirmed this as the standard bifurcation. CA sign-off is still pending under O2. `CA_SIGN_OFF_CHECKLIST.md` is generated per period by `ca_review_pack.py`, and it records no sign-off. `ca_verified` stays `false` until then (D9).
- ERPNext account and warehouse names (placeholders).
- The gateway GSTIN in `data/company_profile.json` (`gateway_gstin`), to unblock the GST split.
- CA sign-off on the GST on gateway fee, ITC eligibility and the B2C clearing posting model (D9).
- Confirmation of the Razorpay settlement and dispute export layout against a real export.
- Confirmation of the marketplace claim windows and seller-portal field names.
