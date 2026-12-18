---
name: gst-filing-auditor
description: Use in the GSTR-1 window (1st to 11th) and the GSTR-2B/3B window (14th to 20th) to check state-wise sales, the Section 52 TCS and 194-O ledgers, and the channel order files against ERPNext. Prepares a review; never files.
---

# GST Filing Auditor (MVP Module 3)

## Purpose

Before the promoter submits GSTR-1 or GSTR-3B, check that the sales for each state GSTIN match the channel order exports, that TCS and 194-O receivables are recorded, and that nothing in a filed period has changed. The output is a review for the promoter and the CA. This skill never files, never generates an OTP, and never changes a filed document.

**Status:** structural template. Tax positions are for the CA to confirm (`CLAUDE.md` §2D, D9). This is not a tax opinion.

## Model routing

Use `claude-opus-5-5` for the multi-state audit. This is one of the tasks `CLAUDE.md` §2B reserves for it.

## Inputs

- Channel order files for the period, already ingested: output of `sync_meesho_csv.py` and `sync_flipkart_csv.py`, in `data/staging_approvals/`.
- ERPNext Sales Invoice list for the period, filtered by state GSTIN branch.
- Marketplace TCS and 194-O statements, where available.
- `context.md` §2: the GSTIN for each state and the e-way bill thresholds.

## Steps

1. **Confirm the period.** Check that the period is not filed. A filed period is read-only (`CLAUDE.md` §3A.3). If it is filed, audit only and do not propose corrections in that period.
2. **Match sales to channel files.** For each channel and state:
   - Order count and taxable value in the channel export, against Sales Invoices in ERPNext for the same state GSTIN.
   - Any difference is an exception. List the order IDs, never guess the cause.
3. **Check the branch mapping.** FBA and FBF orders must map to the state branch GSTIN. Any Stock Entry (Material Transfer) classified as a taxable sale is a blocking exception (`CLAUDE.md` §3A.1).
4. **Check pre-invoice and post-sale discounts.** Trade discounts must reduce taxable value on the invoice line. Marketplace rebates must not be in the taxable value (`CLAUDE.md` §3A.2).
5. **Check TCS (Section 52) and 194-O.** Confirm each has its own receivable ledger and that the running totals match the marketplace statements.
6. **Check the e-way bill candidates.** List any interstate transfer or B2B consignment above the threshold in `context.md` §2 that has no e-way bill. Do not generate one from this skill.
7. **Stage the review.** Write the findings as a review report in `data/staging_approvals/`. Any correction to a document is a `PENDING` `AI Proposed Changes` record, not a direct edit.
8. **Report** in the `AGENTS.md` §13 format. State clearly that nothing was filed and nothing was changed.

## Rules

- Never submit GSTR-1 or GSTR-3B. Never enter an EVC OTP.
- Never change an invoice in a filed or closed period. Propose a credit note in the open period instead, and tell the CA.
- Never classify an interstate stock transfer as a taxable B2C sale.
- Never include GSTIN, PAN or customer personal data in the report beyond what the CA needs. Use invoice numbers.
- Treat a rate or threshold that is not in `context.md` as unknown. Ask the CA. Do not assume it.

## Known gaps (MVP)

- No automated GSTR-2B reconciliation in the MVP. It is a manual step until the India Compliance API flow is built.
- Marketplace TCS and 194-O statements are not imported by any MVP script. Reconcile them manually.
- Matching by state uses the ship-to state from the channel file. Confirm this is the correct basis with the CA.
