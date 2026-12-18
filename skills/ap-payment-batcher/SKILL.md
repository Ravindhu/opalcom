---
name: ap-payment-batcher
description: Use weekly to order unpaid supplier invoices for NEFT/RTGS payment, putting Micro and Small MSME invoices first to protect Section 43B(h) deductions. Produces a PENDING batch for approval. Never uploads to the bank.
---

# AP Payment Batcher (MVP Module 4)

## Purpose

Build the weekly payables batch so that Micro and Small MSME invoices are paid first, before the 45-day disallowance limit under Section 43B(h). Produce a `PENDING` `AP_BATCH` proposal for the promoter to approve. The bank file is produced only after approval, outside this skill.

**Status:** structural template. The 40-day internal target, the 45-day statutory limit, and the scope of 43B(h) are for CA confirmation (`CLAUDE.md` §2D, §3A.5).

## Model routing

Use `claude-haiku-5-5` for the file assembly and `claude-sonnet-5-5` for any priority decision the promoter asks to have explained.

## Inputs

- Output of `tds_msme_guard.py`, specifically the `AP_BATCH` proposal in `data/staging_approvals/`.
- Supplier master: `custom_msme_type` and `custom_udyam_no` on each Supplier. A Micro or Small supplier with no Udyam number is an exception.

## Steps

1. **Run the guard** (dry-run) to produce the unpaid list, sorted:
   ```
   python3 scripts/tds_msme_guard.py --input data/imports/payables_<YYYY-MM-DD>.csv --as-of <YYYY-MM-DD>
   ```
2. **Read the `items` in order.** Ordering is fixed:
   1. `MSME_43BH` (Micro and Small), oldest first
   2. `MEDIUM_CA_REVIEW` (Medium) and `OTHER`, together, oldest first. Medium is flagged for CA review and is not auto-prioritised. Include it in the batch, but mark it for CA review.
3. **Group the batch** by `msme_status`:
   - `BREACH` or `PRIORITY_NOW`: pay this week, first in the file.
   - `APPROACHING`: pay this week if cash allows.
   - `WITHIN_TERMS`: next batch unless the supplier is due sooner.
4. **Check cash against the OD position.** Read the OD/CC balance from ERPNext if the CA has enabled it. If the batch would breach the minimum cash buffer (`context.md` §4, ₹1,50,000), stop and show the promoter the shortfall. Do not change the batch to fit.
5. **Check for 31 March.** If `as_of` is January to March, the `fy_end_note` appears on each MSME item. Flag any MSME invoice that will not be paid before 31 March.
6. **Stage the batch.** The `AP_BATCH` proposal is `PENDING` until the promoter sets it to `APPROVED`. A batch is never auto-approved, whatever its size (`context.md` §1 D8).
7. **Report** the totals, the count of BREACH and PRIORITY_NOW items, any exceptions, and the CA-review items.

## Rules

- Never set `APPROVED`. Only the promoter does that.
- Never reorder MSME invoices behind others to suit supplier relationships or cash convenience.
- Never split a single invoice across batches.
- Payment amount = `payable_after_tds`. Never pay the gross amount without the TDS deducted.
- Never send an NEFT or RTGS file to the bank from this skill. The file is produced only after approval.
- Supplier bank details are never written to the proposal or to any log. Reference the supplier by name and invoice number only.

## Known gaps (MVP)

- No bank file format. The NEFT/RTGS file is produced manually from the approved batch until the bank format is confirmed.
- Reference date uses `acceptance_date` when the payables CSV has it, else `invoice_date`. The CA confirms the correct reference date.
- The 15-day limit without a written agreement is flagged (`legal_limit_exceeded`) but not enforced. Check `written_agreement` per supplier.
