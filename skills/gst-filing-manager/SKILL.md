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

## Packet contents

| File | What it is |
|---|---|
| `gstr1_summary_<YYYYMM>.json` / `.csv` | Tables 4 (B2B), 5 (B2C large), 6A (exports), 7 (B2C small, state-wise, net of credit notes), 12 (HSN). Marketplace TCS by GSTIN and channel. Excluded exceptions listed. |
| `gstr1a_amendments_<YYYYMM>.json` / `.csv` | Deltas between the filed GSTR-1 snapshot and current records: missed invoices, late credit notes, revised B2B GSTIN, shipping bill updates, value changes, removed invoices. `gstr1a_required` is false when there is no snapshot or zero deltas. |
| `gstr2b_itc_recon_<YYYYMM>.csv` | One row per ITC line (purchases and BoE IGST). Status: `MATCHED_ELIGIBLE`, `MISSING_IN_2B`, `AMOUNT_MISMATCH` (variance over ₹1.00), `INELIGIBLE_17_5`. |
| `gstr3b_draft_<YYYYMM>.json` / `.md` | Table 3.1, Table 4, Table 6.1 per head, net PMT-06 cash payable. Carries the D9 warning. |
| `packet_manifest.json` | Index of the packet with `status: PENDING_CA_REVIEW` and `ca_verified: false`. |

## Monthly timeline (Tamil Nadu multi-channel)

1. **11th of the month:** run `gst_filing_prep.py`. The CA reviews `gstr1_summary` and the exceptions list. GSTR-1 is filed
   through the GST portal or India Compliance by the CA or the promoter after CA sign-off.
2. **14th of the month:** sync GSTR-2B and the ICEGATE BoE data, then re-run `gst_filing_prep.py` to check
   `gstr1a_amendments`. File GSTR-1A only if the CA confirms deltas exist.
3. **18th to 20th of the month:** the CA signs off on `gstr3b_draft`. Generate the PMT-06 challan from the portal and pay the
   net tax. File GSTR-3B. Do not upload or pay until the CA approves (D9).
4. **Multi-state FBA note:** APOB and VPOB state GSTINs (Karnataka 29, Maharashtra 27, Haryana 06, if applicable) generate
   separate state-wise packets. Run the compiler once per branch GSTIN folder, and never merge branch liabilities.

## Rules the compiler enforces

- Post-filing lock (CLAUDE.md §3A.3): deltas are reported only. No filed invoice is edited.
- Exports need a shipping bill number, shipping bill date, and an allowed port code (`INMAA1`, `INMAA4`, `INTUT1`).
  Otherwise the row is excluded and listed.
- Tax split must match place of supply. Intrastate sales carry CGST and SGST; interstate sales carry IGST.
- B2C large is an interstate B2C invoice over ₹2,50,000 (strictly over). Everything else B2C is aggregated state-wise by rate.
- ITC matches GSTR-2B within ₹1.00 (strictly over is a mismatch). Section 17(5) categories are blocked.
- BoE with `PENDING_CHA_FILING` cannot match GSTR-2B and is held, not claimed.
- `ca_verified` is written as `false` everywhere. The compiler refuses to write `true`, and it refuses a rules file with
  `ca_verified: true`.

### ITC offset order (Sec 49(5), 49A, 49B, Rule 88A)

Implemented in `settle()`. The same order applies to the ITC step and then to the cash ledger step.

1. IGST credit pays IGST liability first, then CGST liability, then SGST liability.
2. CGST credit pays CGST liability first, then IGST liability.
3. SGST/UTGST credit pays SGST liability first, then IGST liability.
4. CGST and SGST never offset each other, in either direction. Tests check every combination.

Each step runs only on what the earlier steps left over. The trail is written to `gstr3b_draft` under `table_6_1.offset_trail`.
Ordering is implemented as stated here. The CA confirms it before any payment.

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
- Interest, late fees, and any waiver for past periods are not computed. CA to confirm.
- Historical waivers and any statutory change after the rules file was last reviewed are CA items.
- `scripts/reconcile_settlements.py` is referenced in the source request but does not exist in the repo. Settlement
  reconciliation is not part of this packet.
- All statutory rates, thresholds and the rules above remain under CA sign-off (D9). `ca_verified` stays `false`.
