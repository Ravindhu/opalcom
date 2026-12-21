---
name: china-import-manager
description: Use for any China-to-India import shipment: landed-cost per SKU, Bill of Entry fields, USD/CNY PO and FX handling, Legal Metrology label artwork, and BIS/WPC/FSSAI/EPR checks. All outputs are PENDING and CA/CHA-gated (D9).
---

# China Import Manager

Structural operational template. Duty rates, SWS, IGST ITC treatment and landing-charge rules are **not** tax determinations. Every output carries `ca_verified: false` until the Chartered Accountant and the Customs House Agent (CHA) sign off (CLAUDE.md §2C, D9). Nothing is filed with customs, paid to a supplier, received into ERPNext or sent to the factory from this playbook. Each step produces a PENDING record for the promoter to review.

## Inputs

- Shipment manifest: `data/imports/shipments/<name>.csv` or `.json`. This folder is git-ignored. Columns are listed in `scripts/tests/fixtures/china_shipment_sample.csv`.
- Rules: `scripts/config/import_customs_rules.json`. Read `ca_verified` and `importer` first. Importer fields are placeholders until the owner fills them in.
- Context: `context.md` for margin floors (`custom_min_margin_pct`) and deal locks.

Never paste a real GSTIN, IEC, PAN or bank detail into a fixture or a commit. Use fake values such as `27AAAAA0000A1Z5`.

## Step 1: Regulatory and landed-cost check

```
python3 scripts/china_import_calculator.py --input data/imports/shipments/<name>.csv --dry-run
```

- Reads the manifest, applies the rules and writes `data/staging_approvals/import_costing_<SHIPMENT_ID>.json` with status PENDING.
- Refuses (exit 3) when the incoterm is not FOB or EXW, the currency is not USD or CNY, or an allocation does not reconcile to the shipment totals.
- EXW adds a warning: the origin pickup and export clearance costs are not in the manifest and must be added before costing is final.
- Per-SKU output: unit true landed cost, customs IGST (ITC, excluded from COGS), BoE fields, and compliance triggers.
- Compliance `REVIEW` means a watchlist keyword matched. Each one lists the required action (BIS, WPC, FSSAI, CPCB EPR, LMPC). The CHA confirms applicability. Keyword matching is a prompt to check, not a determination.

Feed `margin_simulator_input` from the costing file into `scripts/margin_simulator.py`. Use the thresholds from `product_scout.json`: blended below 25% is AUTO_REJECT, and Own Storefront below 28% is a hard reject (a SKU at or above 25% but below 28% is still rejected for Own Storefront).

## Step 2: PO and FX handling

- Raise the PO in USD or CNY. Record the FX rate used and the date on the PO.
- The costing file applies `default_fx_buffer_pct` (1.5%) to the spot rate. Re-run Step 1 with the actual rate when the payment is made.
- The FX gain or loss on payment is booked against the PO. CA confirms the accounting treatment. Do not change a submitted Purchase Order or Purchase Invoice. Post-filing and closed-month locks in CLAUDE.md §3A(3) still apply.

## Step 3: Legal Metrology label artwork

- For every SKU with `LMPC` in its triggers, the costing file contains an `lmpc_label` block with the label text and any missing fields.
- Send the artwork to the factory before dispatch, and only after the importer name, address, customer care contact, MRP and net quantity are final.
- `status: INCOMPLETE` means the label must not go to the factory. Fill the missing fields first.

## Step 4: Bill of Entry and Landed Cost Voucher

- The BoE is filed by the CHA through the Indian Customs EDI (ICEGATE). Port code, BoE number and BoE date come from the CHA. The costing file holds them as `PENDING_CHA_FILING`.
- The Customs IGST paid on the BoE is claimed as ITC. Match it against GSTR-2B after filing (CA to confirm). Do not put it into COGS.
- The Landed Cost Voucher payload in the costing file is a PENDING draft. The ERPNext field names and the distribution option are unverified against the live ERP. Do not submit it until the owner confirms the fields.
- Arrival port: Chennai (LCV). Set `default_port_code` in the rules once the CHA confirms it.

## What must not happen

- No live filing, payment, goods receipt or ERPNext submit from this playbook.
- No landed-cost value used for pricing until the costing is `APPROVED` by the promoter and the CA has signed off the duty and SWS treatment.
- No real importer identifiers in fixtures, prompts or commits.
- Stop and ask the owner before using any new external service or credential (AGENTS.md §12).
