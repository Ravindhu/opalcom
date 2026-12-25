---
name: tds-msme-compliance
description: Use monthly to prepare the TDS deduction and challan packet (194C, 194H, 194I, 194J, 194Q), reconcile Section 194O credits from e-commerce operators, and run the MSME Section 43B(h) 15/45-day payment aging alerts for the CEO Digest. Dry-run only. Never deposits tax, never pays suppliers. Every output is pending CA review.
---

# TDS and MSME 43B(h) Compliance (dry-run packet)

## Purpose

Give the CA one folder per month with the TDS deductions by section, challan totals for the 7th deposit, a 194O
reconciliation against operator statements, and a list of Micro and Small supplier invoices that are approaching or past
their payment limit. Every rate, threshold and date in this skill is a structural default pending CA sign-off (D9).
Nothing is deposited, paid, filed or written to an ERP or bank.

## Scripts and outputs

| Purpose | Command | Output (under `data/staging_approvals/`, git-ignored) |
|---|---|---|
| Monthly TDS packet | `python3 scripts/tds_compliance_packet.py --period YYYY-MM --dry-run` | `tds_packet_YYYYMM/` with `tds_deductions_YYYYMM.csv`, `challan_totals_YYYYMM.json`, `recon_194o_YYYYMM.csv`, `tds-summary.md`, `tds_packet_manifest.json` |
| MSME 43B(h) aging | `python3 scripts/msme_aging_tracker.py --as-of YYYY-MM-DD --dry-run` | `msme_aging/` with `msme_aging_YYYYMMDD.csv` and `msme_digest_YYYYMMDD.json` |
| MSME cross-check | add `--guard-proposal PATH` to the aging run | same digest, plus `guard_cross_check` and `guard_disagreements` |

Both tools refuse `--live` with exit code 3. Live ERP, bank, GST-portal and TRACES writes are not built (CLAUDE.md §2A).
The packet takes its input from `scripts/tests/fixtures/tds/` by default. The real vendor payments and operator statements
go into the git-ignored `data/imports/` folder and are passed with `--input-dir`.

Config: `scripts/config/tds_sections.json` (TDS sections and rates, `ca_verified: false`) and
`scripts/config/msme_rules.json` (15/45-day limits, `ca_verified: false`).

## Monthly workflow

1. **By the 1st:** the bookkeeper exports the month's vendor payments (with taxable value, section, payee type and
   payment date) and the operator 194O statements. Files go to `data/imports/`.
2. **By the 3rd (internal challan ready-by):** run the TDS packet for the month. Check:
   - `challan_totals_YYYYMM.json` gives the totals by section and the deposit due date (7th of the following month).
   - `recon_194o_YYYYMM.csv` has no `REVIEW` rows. Any `REVIEW` row is a variance above ₹1.00 between the 0.1% expected
     and the amount the operator credited. Raise it with the operator before the CA signs.
   - `tds-summary.md` still carries the `DRAFT — PENDING CA REVIEW` header.
3. **Run the MSME aging** on the same day, with `--as-of` set to the run date. Pass the guard's AP_BATCH proposal with
   `--guard-proposal` (see below).
4. **CEO Digest:** use `digest_lines` from `msme_digest_YYYYMMDD.json` for the MSME alerts. Use the challan totals for the
   TDS line. Mark both as draft until the CA has signed.
5. **Deposit by the 7th:** the CA confirms the rates and the challan. The owner deposits manually through the government
   portal. Nothing in this workspace deposits tax.

## Rules encoded (all pending CA sign-off)

**TDS sections** (`tds_sections.json`):
- 194C: 1% for individual or HUF payees, 2% for others. Single payment above ₹30,000, or aggregate above ₹1,00,000 in the FY.
- 194H: 2%, aggregate above ₹20,000 in the FY (conservative basis; CA to confirm).
- 194I plant and machinery: 2%. Land and building: 10%. Monthly threshold ₹50,000, deducted when strictly exceeded.
- 194J fees for technical services (FTS): 2%. Professional fees: 10%. Aggregate threshold ₹50,000.
- 194Q: 0.1% on the purchase value above ₹50,00,000 per seller per FY. Only the excess is deducted, using the cumulative
  FY total, which includes prior periods. This applies only while `buyer_turnover_gt_10cr_for_194q` is `true`. That flag is an
  assumption and is switched off by config.
- Catch-up: once an aggregate or monthly threshold is crossed, every in-period payment for that vendor and section is
  deducted. This is the conservative reading. CA to confirm.
- 194O is not a deduction we make. Operators deduct it from our receipts and credit it back, so the packet only reconciles it.

**Section 194O reconciliation:** expected credit = gross taxable amount net of returns × 0.1%. `OK` when the variance is
₹1.00 or less. `REVIEW` otherwise.

**MSME Section 43B(h) aging** (Micro and Small Udyam suppliers only):
- Limit: 15 days without a written agreement, 45 days with one (CA to confirm against the MSMED Act and Section 43B(h)).
- Reference date: acceptance date when recorded, otherwise the invoice date.
- Alerts: `BREACHED` (past the limit), `DUE_WITHIN_7` and `DUE_WITHIN_15` (days left), `PAID_LATE_43BH_RISK` (paid after the
  limit). Each invoice gets one line in the digest.
- Medium suppliers are flagged `MEDIUM_CA_REVIEW` only and never alerted automatically.
- Guard cross-check: `tds_msme_guard.py` writes its own `legal_limit_exceeded` flag for the same invoices. The tracker
  compares the two for each unpaid Micro or Small invoice and reports `AGREE`, `MISMATCH`, `MISSING_IN_GUARD` or
  `MISSING_IN_TRACKER`. A `MISMATCH` means the two reference dates or limits differ, and it needs checking before the digest
  is signed.

## CA sign-off checklist (D9)

Every item below is `ca_verified: false` in the config files. The CA signs each one before the packet is relied on.

- [ ] 194C rates (1% individual or HUF, 2% others) and the ₹30,000 single and ₹1,00,000 aggregate thresholds.
- [ ] 194H aggregate basis (₹20,000) and whether the per-payment reading applies instead.
- [ ] 194I plant and machinery (2%) and land and building (10%), and the ₹50,000 monthly threshold.
- [ ] 194J FTS (2%) and professional (10%) rates, and the ₹50,000 aggregate threshold.
- [ ] 194Q: the 0.1% rate, the ₹50,00,000 cumulative threshold, and the buyer-turnover precondition (flag).
- [ ] 194Q interaction: whether 194Q is switched off where another TDS section applies to the same purchase.
- [ ] Catch-up mechanics (conservative reading) for aggregate and monthly thresholds.
- [ ] 194O applicability to our seller receipts, and the 0.1% expected-credit rule.
- [ ] New-Act references: Income-tax Act 2025 section numbers and payment codes as printed on challans and TRACES.
- [ ] 7th-of-next-month deposit date, and the March 31 challan rule.
- [ ] MSMED Act limits: 15 days without a written agreement, 45 days with one.
- [ ] Section 43B(h) reference under the Income-tax Act 2025.
- [ ] Reference date (acceptance date, else invoice date) and whether an unpaid balance at 31 March carries a year-end disallowance.
- [ ] Digest alert threshold: the tracker's 15/45-day bands versus the guard's 35/40/45 watch band.
- [ ] Record retention periods.

## Do not

- Do not deposit, pay, file or upload. Do not use the `--live` flag (it exits 3).
- Do not edit `ca_verified` or the DRAFT headers. The CA changes these after sign-off, not this workflow.
- Do not use real PANs, GSTINs or bank details in fixtures. Use only fake values such as `ZZZZZ0000Z`.
- Do not commit anything from `data/imports/` or `data/staging_approvals/`.
