---
name: gst-filing-manager
description: Use each month to compile the GST filing packet (GSTR-1, GSTR-1A deltas, GSTR-2B and ICEGATE BoE ITC reconciliation, GSTR-3B draft and PMT-06 cash payable) for the CA. Dry-run only. Never uploads, never pays. Run on the 11th, 14th and 18th to 20th.
---

# GST Filing Manager (monthly packet and CA handover)

## Purpose

Compile the monthly GST packet for the CA from the sales, purchase, marketplace TCS, GSTR-2B and BoE data, so that the
CA can review one folder rather than many files. The output is a draft for CA verification (D9). Nothing is filed,
uploaded, or paid by this skill.

**Status:** structural template. Every statutory rate, threshold, table placement and offset rule is for the CA to confirm.
This is not a tax determination. The companion skill `gst-filing-auditor` reviews the channel data before filing. This
skill compiles the packet.

## Command

```bash
python3 scripts/gst_filing_prep.py --period 2026-12 --dry-run
```

- `--dry-run` is the default. It reads the fixtures in `scripts/tests/fixtures/gst/` unless `--input-dir` is given.
- `--live` is refused (exit 3). Live ERPNext and GST portal reads and submissions are not built.
- Output folder: `data/staging_approvals/gst_packet_<YYYYMM>/` (git-ignored, never committed).
- `--registration-source profile` (default) reads `gst_registration_date` from the git-ignored `data/company_profile.json`.
  A profile that is absent, or has no valid date, is refused. Nothing falls back silently. `--registration-source fixture` uses
  the fixture date in `gst_rules.json` and is the explicit opt-in for fixture packets, tests, and local dry runs. The manifest
  and `filing-figures.md` record which source was used.
- `gstr2b_<period>.json` may be the internal fixture shape or the GSTN offline layout (`data.docdata`). The GSTN layout is
  parsed by `scripts/parse_gstr2b.py`. Its field names are UNVERIFIED (see below).
- ERP adapter (dry-run only; live refused until the staging schema is verified):

```bash
python3 scripts/erp_gst_adapter.py --dry-run
```

  Field mappings: `doc/agent/ERP_GST_FIELD_MAPPINGS.md` (all UNVERIFIED).
- Gateway and bank reconciliation for direct webstore sales (Razorpay-style CSV, dry-run only):

```bash
python3 scripts/reconcile_settlements.py --period 2026-12 --dry-run
```

  Output: `data/staging_approvals/gateway_recon_<YYYYMM>/`. `--live` is refused (exit 3).

## Packet contents

| File | What it is |
|---|---|
| `gstr1_summary_<YYYYMM>.json` / `.csv` | Tables 4 (B2B), 5 (B2C large), 6A (exports), 7 (B2C small, state-wise, net of credit notes), 12 (HSN). Marketplace TCS by GSTIN and channel. Excluded exceptions listed. |
| `gstr1a_amendments_<YYYYMM>.json` / `.csv` | Deltas between the filed GSTR-1 snapshot and current records: missed invoices, late credit notes, revised B2B GSTIN, shipping bill updates, value changes, removed invoices. `gstr1a_required` is false when there is no snapshot or zero deltas. |
| `gstr2b_itc_recon_<YYYYMM>.csv` | One row per ITC line (purchases and BoE IGST). Status: `MATCHED_ELIGIBLE`, `MISSING_IN_2B`, `AMOUNT_MISMATCH` (variance over ₹1.00), `INELIGIBLE_17_5`. |
| `gstr3b_draft_<YYYYMM>.json` / `.md` | Table 3.1, Table 4, Table 6.1 per head, net PMT-06 cash payable. Carries the D9 warning. |
| `foreign_rcm_<YYYYMM>.csv` | Foreign services and ads under reverse charge (`type: import`): base INR, forex markup excluded, RCM IGST, eligible or blocked ITC. |
| `filing-figures.md` | One-page summary for owner and CA review, headed `DRAFT — PENDING CA REVIEW`. Every figure matches the JSON files. |
| `packet_manifest.json` | Index of the packet with `status: PENDING_CA_REVIEW` and `ca_verified: false`. |
| `gateway_recon_<YYYYMM>/` (separate command) | Gateway sales with place of supply, settlement and bank cross-check, and exceptions. |

## Manual gst.gov.in filing runbook (human steps only)

Every portal action below is done by a person, with the CA. This compiler never calls gst.gov.in, never enters an OTP,
never submits a return, and never pays a challan.

1. **11th of the month, GSTR-1.** Run the packet. The CA reviews `filing-figures.md` and `gstr1_summary_<YYYYMM>.json`,
   including the exceptions list. After CA sign-off, the person files GSTR-1 on the portal, or through India Compliance.
   Save the ARN in the compliance vault. Do not store it in the repo.
2. **14th of the month, GSTR-2B.** Download GSTR-2B from the portal by hand and place it in the input folder as
   `gstr2b_<YYYY-MM>.json`. Re-run the packet and check `gstr2b_itc_recon` and `gstr1a_amendments`. File GSTR-1A only if the CA
   confirms the deltas, and save its ARN.
3. **18th to 20th, GSTR-3B and PMT-06.** The CA signs off `gstr3b_draft` and `filing-figures.md`. A person generates the PMT-06
   challan on the portal and pays the net cash payable only after CA approval. Then the person files GSTR-3B. Save the ARN and
   the challan CIN in the compliance vault.

**Prohibited, always:**
- Automated OTP entry, or any automation that reads an OTP from email or SMS.
- Automated final filing of GSTR-1, GSTR-1A or GSTR-3B.
- Automated payment of PMT-06 or any other challan.
- Storing portal usernames, passwords, DSC or GSP credentials in the repo or in `data/`.
- Automated retries of portal submissions.

**Multi-state FBA note:** APOB and VPOB state GSTINs (Karnataka 29, Maharashtra 27, Haryana 06, if applicable) generate
separate state-wise packets. Run the compiler once per branch GSTIN folder, and never merge branch liabilities.

## Rules the compiler enforces

- Post-filing lock (CLAUDE.md §3A.3): deltas are reported only. No filed invoice is edited.
- Exports need a shipping bill number, shipping bill date, and an allowed port code (`INMAA1`, `INMAA4`, `INTUT1`).
  Otherwise the row is excluded and listed.
- Tax split must match place of supply. Intrastate sales carry CGST and SGST; interstate sales carry IGST.
- B2C large is an interstate B2C invoice over ₹2,50,000 (strictly over). Everything else B2C is aggregated state-wise by rate.
- ITC matches GSTR-2B within ₹1.00 (strictly over is a mismatch). Section 17(5) categories are blocked.
- BoE with `PENDING_CHA_FILING` cannot match GSTR-2B and is held, not claimed.
- Foreign services and ads (`type: import`) under reverse charge: RCM IGST is computed on the base INR value. Bank forex
  markup is excluded. The liability goes to GSTR-3B 3.1(d) and is always payable. The eligible ITC goes to 4A(2).
  An invoice dated before GST registration keeps its liability but its ITC is blocked. The registration date is set in
  `gst_rules.json` and is a fixture value until the CA confirms it from the company profile.
- Gateway (direct webstore) sales: only `captured` and `refunded` payments are included. Amounts arrive in paise and are
  converted to rupees. A missing buyer state is assumed to be the supplier state and flagged. A GSTIN whose first two
  digits do not match the place of supply is a warning, not an automatic correction. A refund for a payment captured in an
  earlier month is flagged for a credit note in the current period. The filed original is never amended.
- Each settlement is checked twice: its net against the payments, and its UTR against the bank credit. Both use the ₹1.00
  tolerance. A variance above the tolerance, a settlement with no bank credit, and a bank credit with no settlement are
  `REVIEW` items. Nothing is auto-corrected.
- `ca_verified` is written as `false` everywhere. The compiler refuses to write `true`, and it refuses a rules file with
  `ca_verified: true`.

### ITC offset order (Sec 49(5), 49A, 49B, Rule 88A)

Implemented in `settle()`. The same order applies to the ITC step and then to the cash ledger step.

1. IGST credit pays IGST liability first, then CGST liability, then SGST liability.
2. CGST credit pays CGST liability first, then IGST liability.
3. SGST/UTGST credit pays SGST liability first, then IGST liability.
4. CGST and SGST never offset each other, in either direction. Tests check every combination.

Each step runs only on what the earlier steps left over. The trail is written to `gstr3b_draft` under `table_6_1.offset_trail`.
**Verification status: implemented, NOT verified.** Sources checked: CBIC Circular 98/17/2019-GST (dated 23 April 2019),
read as a summary of the circular PDF, and a secondary commentary on Section 49A and Rule 88A. The two conflict on one point.
The circular summary says CGST credit may pay only CGST liability, and SGST credit only SGST liability. The commentary says
CGST and SGST credit may pay IGST once IGST credit is exhausted. The module follows the commentary reading. The CA must confirm
against the official text of Section 49(5)/49A and Rule 88A before any payment.

### Export placement and Table 9B

- WPAY (IGST paid) and WOPAY (LUT zero-rated, no IGST) exports both go to GSTR-1 Table 6A and GSTR-3B Table 3.1(b).
  Neither goes to Table 3.1(a). Mode aliases `WPAY` and `WOPAY` normalise to `WITH_IGST` and `LUT_ZERO_RATED`.
- A WPAY export with no IGST, or a WOPAY export with IGST, is an exception and is excluded.
- B2B, export and B2CL credit and debit notes go to GSTR-1 Table 9B, with scope and note type recorded.
  Domestic Table 9B reduces Table 3.1(a) and export Table 9B reduces Table 3.1(b).
- B2C small (B2CS) credit notes are netted in Table 7 by place of supply and rate. They do not go to Table 9B.
- A B2C note whose original invoice is not among the period's valid rows is excluded and flagged for the CA.

### TCS electronic cash ledger heads (Sec 52, Rule 87)

- The TCS statement gives credits under three heads: `igst_tcs_inr`, `cgst_tcs_inr` and `sgst_tcs_inr`.
- Inter-state marketplace net taxable is expected under IGST. Intra-state net taxable is expected as CGST and SGST, half each,
  with the SGST taking the rounding remainder.
- A statement row is credited to the cash ledger under those heads only when every head is within the ₹1.00 tolerance.
  A row outside tolerance is marked `REVIEW` and is not credited. The packet notes it.

## Not verified or not built (owner and CA items)

- ERPNext Sales Invoice and Purchase Invoice field names and export shape are unverified. The CSV fixtures define the shape.
- GSTR-2B portal export shape is unverified. The JSON fixture defines it.
- The Razorpay payments and settlements export shape is unverified. The fixtures in `scripts/tests/fixtures/gateway/` define it.
- ITC offset order (CGST and SGST credit against IGST liability) is NOT verified. See the status note under the offset order.
- GSTR-2B GSTN offline JSON layout (`data.docdata.b2b / cdnr / impg / impgsez`, `inv`, `itms`, `itm_det`, `ntty`, `nt_num`,
  `is_amd`): UNVERIFIED. No primary GSTN sample was reachable. The fixture `gstr2b_official_2026-12.json` is synthetic. The CA
  checks the layout against a real portal download before any reliance.
- ERPNext v15 / Frappe India Compliance doctype and field names: UNVERIFIED. The live path stays refused (exit 3) until the
  owner signs off a staging schema check (`SCHEMA_VERIFIED` in `erp_gst_adapter.py`).
- The RCM treatment (base value, forex markup exclusion, 3.1(d) and 4A(2) placement, pre-registration ITC block) is for CA
  confirmation.
- `gst_rules.json` `gst_registration_date` is a fixture value. The CA confirms the real date from the company profile.
- Gateway fee GST (`gateway_fee_gst_candidate_inr`) is a candidate ITC figure only. CA to confirm before booking.
- Interest, late fees, and any waiver for past periods are not computed. CA to confirm.
- Historical waivers and any statutory change after the rules file was last reviewed are CA items.
- `scripts/reconcile_settlements.py` is a separate dry-run command (see the gateway section above). It is not an input to
  the GST packet totals. Its settlement and bank results go to the CA alongside the packet.
- All statutory rates, thresholds and the rules above remain under CA sign-off (D9). `ca_verified` stays `false`.

## Related skills

- `tds-msme-compliance` covers the TDS deduction packet (194C, 194H, 194I, 194J, 194Q), the Section 194O reconciliation,
  and the MSME 43B(h) 15/45-day aging alerts. Those TDS and MSME figures reach the CA through that skill, not this one.
  Its CA sign-off checklist (D9) lists the items still unverified.
