---
name: tds-payroll-auditor
description: Use before the 3rd of each month to compute 194C and 194J vendor TDS, prepare the challan for the 7th, and review TDS deducted from paid invoices. Structural template pending CA sign-off.
---

# TDS Payroll Auditor (MVP Module 4)

## Purpose

Compute the monthly TDS position for Section 194C (contractors) and 194J (professionals), prepare the challan schedule, and surface anything the promoter must approve before the 7th. Output is a set of `PENDING` proposals. Nothing is paid or filed by this skill.

**Status:** structural operational template. Rates, due dates, the TDS base and thresholds are not formal tax determinations. The CA must confirm them (`CLAUDE.md` §2D, `context.md` §1 D9).

## Model routing

Use `claude-sonnet-5-5` for the reconciliation. Escalate to `claude-opus-5-5` only if the CA asks for a multi-state GST or tax audit check (`CLAUDE.md` §2B).

## Inputs

- Payables CSV exported from ERPNext for the period: `invoice_no`, `invoice_date`, `taxable_amount`, `gross_amount`, required; `supplier`, `msme_type`, `tds_section`, `payee_type`, `paid_date`, optional.
- Rule file: `scripts/config/tds_msme_rules.json`. Confirm `ca_verified` is `true` before any live use.

## Steps

1. **Confirm inputs.** Check that the CSV is for the expected period and that every row has a `tds_section` (`NONE` if not applicable). Stop and report any row the script rejects.
2. **Run the guard in dry-run:**
   ```
   python3 /opt/ecommerce-brain/scripts/tds_msme_guard.py --input data/imports/payables_<YYYY-MM>.csv --as-of <YYYY-MM-DD>
   ```
   Never pass `--live`. The script refuses it.
3. **Read the summary.** Check:
   - `challans[]`: period, section split, total TDS, `ready_by`, `due_date`, status.
   - `accrued_tds_estimate`: TDS on unpaid invoices. This is an estimate. It is deducted at payment.
   - `exceptions[]`: each one needs a human fix in the source data, not a guess.
4. **Check the 3rd-of-month deadline.** If `as_of` is after the 3rd and a challan is `SCHEDULED`, flag it to the promoter as late for internal review.
5. **Stage for approval.** The `TDS_CHALLAN` proposal is `PENDING` in `data/staging_approvals/`. The promoter approves it in `AI Proposed Changes`. Only then does the challan get paid through the bank, outside this system.
6. **Report** in the format of `AGENTS.md` §13: what changed, verification, what was not done, what needs approval, risks.

## Rules

- Never mark a challan as paid. Payment and the challan itself are the promoter's action.
- Never alter a paid invoice or a filed period (`CLAUDE.md` §3A.3).
- TDS on a paid invoice is counted in the month of `paid_date`. Do not use the invoice month.
- March deductions are due 30 April (CA to confirm). Do not apply the 7th-of-month rule to March.
- Do not compute TDS on GST. The base is `taxable_amount` unless the CA says otherwise.
- Do not add an ESIC or EPF watch to this skill. It is post-MVP (`PRD.md` §3.2).

## Known gaps (MVP)

- 194J 2% sub-case (technical services) is not modelled. Flag any such invoice to the CA.
- No lower-deduction certificate handling.
- No threshold logic. Every invoice in the file is assessed.
