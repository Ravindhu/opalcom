---
name: export-manager
description: Use for any India export: export pricing and margin floors, LUT zero-rated or IGST refund tracking, shipping bill fields, e-BRC/FIRC proof and the FEMA 270/450-day realization window. Covers B2B cargo, Amazon Global FBA (US/UK/UAE) and international courier B2C (CSB-V). All outputs are PENDING and CA-gated (D9).
---

# Export Manager

Structural operational template. The LUT, RoDTEP, Duty Drawback, IGST refund basis, FEMA windows and watchlists are **not** tax or FEMA determinations. Every output carries `ca_verified: false` until the Chartered Accountant and the Customs House Agent (CHA) sign off (CLAUDE.md §2C, D9). Nothing is filed with customs or the bank, posted to ERPNext or sent to a marketplace from this playbook (D8). Each output is a PENDING record for the promoter to review.

## Inputs

- Export manifest: `data/imports/exports/<name>.csv`. Columns are in `scripts/tests/fixtures/export_manifest_sample.csv`. The folder is git-ignored.
- Receivables for the FEMA audit: a CSV with the columns in `scripts/tests/fixtures/export_receivables_sample.csv`. An ERPNext read is not built yet, so supply the file.
- Rules: `scripts/config/export_rules.json`. Read `ca_verified`, `lut.lut_arn`, `margin_floor_pct` and `fema` first.
- Context: `context.md` for margin floors and deal locks.

Never put a real LUT ARN, IEC, GSTIN, PAN, bank account or buyer identity into a fixture or a commit. Use fake values such as `27AAAAA0000A1Z5` and `EBRC-FAKE-0001`.

## Commands

```
python3 scripts/export_calculator.py --mode quote --input data/imports/exports/<name>.csv --dry-run
python3 scripts/export_calculator.py --mode fema-audit --input data/imports/exports/<receivables>.csv --as-of YYYY-MM-DD --dry-run
python3 scripts/export_doc_automation.py --mode cha-packet --input data/imports/exports/<name>.csv --export-id <EXPORT_ID> --dry-run
python3 scripts/export_doc_automation.py --mode parse-doc --file <shipping_bill_or_ebrc>.txt --dry-run
python3 scripts/export_doc_automation.py --mode rfd01-draft --input <ledger>.csv --period YYYYMM --dry-run
```

- `--dry-run` is required. Without it the script refuses with exit 3, because live ERPNext writes are not built.
- `--fx-haircut <0-5>` overrides the default 1.0% haircut on spot rates. Use 0 only when you enter the exact bank realization rate.
- Quote writes `data/staging_approvals/export_costing_<EXPORT_ID>.json`. FEMA audit writes `data/staging_approvals/fema_audit_<DATE>.json`.

## Model 1: B2B container or air cargo

1. **Proforma.** Price in USD, EUR, GBP or AED. The quote applies the FX haircut to the spot rate and the calculator's margin floor (25%).
2. **LUT zero-rated tax invoice.** Use `gst_mode: LUT_ZERO_RATED`. No IGST is charged. The input ITC on the SKU's domestic inputs is tracked as the `RFD-01` refund claim. The LUT ARN must be entered in `export_rules.json`. While it is `TODO_LUT_ARN`, the costing carries a PROMINENT warning, and no zero-rated invoice is raised.
3. **Commercial invoice and packing list.** These come from the PENDING Sales Invoice payload. Field names are unverified against the live ERP.
4. **Shipping bill and EGM.** The shipping bill number and date stay `PENDING_FILING` until the CHA files. The port code comes from `default_port_by_model` (`INMAA1` Chennai sea by default; `INTUT1` Tuticorin is the alternative). CA/CHA confirm the port.
5. **e-BRC and `RFD-01`.** Once the bank confirms realization, record the e-BRC. Claim the refund under `RFD-01` for the unutilised ITC. Realization stays inside the FEMA window (step FEMA below).

## Model 2: Amazon Global Selling (FBA US, UK, UAE)

1. **Stock transfer, not a sale.** Export stock to the overseas FBA warehouse (`Amazon FBA - US`, `Amazon FBA - UK`, `Amazon FBA - AE`). The payload is a Stock Entry, Material Transfer, to that warehouse. No Sales Invoice is raised until the marketplace sells the stock (CLAUDE.md §3A(1)).
2. **Shipping bill for the transfer.** Use the same LUT and shipping bill steps as Model 1. Port and shipping bill fields stay PENDING.
3. **FEMA window.** Overseas warehouse stock has a **450-day** realization window. The warning fires at **day 390**, 60 days before that limit.
4. **Settlement FX reconciliation.** Reconcile the marketplace settlement in USD, GBP or AED to the bank credit. The difference goes to the FX gain or loss account. CA confirms the treatment. Do not change a closed month (CLAUDE.md §3A(3)).
5. **Margin floor.** 25%, applied per SKU from the same quote.

## Margin basis

- Margin % = margin / **net FX realization** (after the haircut). RoDTEP and Duty Drawback are not in the denominator.
- Each line reports `core_margin_pct` (excludes RoDTEP and DBK) and `total_margin_pct` (includes them).
- The floor is always applied to the **core** margin, excluding RoDTEP and DBK. This is an owner decision (2026-12-21) and does not change when the incentive rates are CA-verified.
- RoDTEP and DBK are upside only, reported in `total_margin_pct`. They never lift a SKU over the floor. A SKU whose core margin is below 25% (or 28% for courier B2C) is rejected even if its total margin passes.

## Model 3: International courier B2C (CSB-IV / CSB-V)

1. **Shipping bill.** Use **CSB-V** (courier shipping bill) for consignments up to ₹10 lakh in value (`courier_csbv_value_limit_inr`). The quote warns when the export value is above that limit, and a CSB-IV or another shipping bill type applies. CA/CHA confirm.
2. **Courier and e-BRC.** DHL, FedEx or India Post carries the consignment. Track the e-BRC per order. Missing e-BRC is flagged in the FEMA audit.
3. **Margin floor: 28%** for `B2C_COURIER_CSBV`, which is stricter than B2B. A SKU below 28% is REJECTED_BELOW_FLOOR and is excluded from the ERP payload.
4. **DDP.** Courier B2C is often DDP. The seller bears destination duties and delivery, which are not in this costing. The quote warns, and CA reviews before a DDP listing goes live.

## FEMA realization audit (all models)

- The RBI realization window runs from the shipment (export) date: **270 days** for standard exports and **450 days** for overseas warehouse stock (`AMAZON_GLOBAL_FBA`).
- `AGE_WARNING` raises an ACTION. It fires 60 days before each limit: **day 210** for standard exports (270-day limit) and **day 390** for overseas warehouse stock (450-day limit, `AMAZON_GLOBAL_FBA`).
- `BREACH_REALIZATION_WINDOW` (age above the limit) sets status `ESCALATE_CA`. Escalate to CA the same day.
- `MISSING_EBRC` raises an ACTION for every open item. `MISSING_FIRC` raises an ACTION when any amount is realized without a FIRC.
- Settled items (realized at or above the invoice amount) are skipped and counted.

## Watchlists (per SKU, whole-word match)

- **SCOMET** dual-use goods: HOLD. Do not ship until DGFT and CA clear the export authorisation.
- **DGFT restricted or prohibited**: HOLD until DGFT and CA clear it.
- **FSSAI export** food products: REVIEW. Container words (organizer, rack, holder, stand) are excluded.
- **Phytosanitary or fumigation** (wood, wooden pallets, bamboo, plant goods): REVIEW. CA/CHA confirm the certificate.

The keyword lists are placeholders. CA and DGFT must populate them before they are relied on.

## Document automation (`scripts/export_doc_automation.py`)

All three modes are local. They write PENDING files to `data/staging_approvals/` and never call ICEGATE, DGFT, the bank, the GST portal or ERPNext. Without `--dry-run` the script still runs the local modes, but it adds no external write. The only external call is the optional AI fallback in `parse-doc`.

**Mode A: `cha-packet`** builds `cha_packet_<EXPORT_ID>/` for the CHA:
- `commercial_invoice_<EXPORT_ID>.json` and `.md`. Exporter IEC, GSTIN and AD code are placeholders. Country of origin is INDIA. The LUT zero-rated declaration is included.
- `packing_list_<EXPORT_ID>.csv`. Cartons are filled to `max_carton_gross_kg` minus `carton_tare_kg` in `export_rules.json`. Each carton shows net and gross weight. A TOTAL row gives the total CBM. The product CBM is not carton CBM.
- `cha_checklist_<EXPORT_ID>.csv`. Per SKU: HSN, FOB value, RoDTEP %, DBK %, regulatory flags and the required action. `packet_included` is NO for HOLD or below-floor SKUs.
- `ready_to_send` is false while there are blockers: the `TODO_LUT_ARN` placeholder, any HOLD SKU, or any excluded SKU. The CHA must not receive the packet until it is true and CA has signed off.
- The costing JSON must come from the current `export_calculator.py --mode quote`. Older files without the packing keys are refused.
- A manifest with several exports needs `--export-id`.

**Mode B: `parse-doc`** reads an ICEGATE Shipping Bill or LEO, or a DGFT e-BRC or bank FIRC.
- Extraction is rule-based first. It needs no AI and costs nothing. Required fields missing from the rules mean `extraction_status: NEEDS_REVIEW`.
- Input is `.txt` or `.pdf`. PDF needs `pypdf`, which is pinned in `requirements.txt`. Without it the script refuses with a clear message, and the owner can pass a `.txt` export instead.
- Output is `data/staging_approvals/export_doc_parsed_<DOC_ID>.json`, with `status: PENDING`, `approved_by: null` and an `erp_update_payload` marked `field_names_verified: false`. Nothing is written to ERPNext.
- **AI fallback is opt-in and gated.** It runs only with `--ai-fallback`, only without `--dry-run`, and only for missing required fields. It needs a real `ANTHROPIC_API_KEY` (a blank or `CHANGE_ME…` value refuses), a complete `claude-haiku-5-5` price in `scripts/config/ai_pricing.json`, and governor state OK. Each call is logged with `log_ai_usage.py`. Stop and ask the owner before enabling it on the VPS (AGENTS.md §12).

**Mode C: `rfd01-draft`** builds the CA review files for the period:
- `rfd01_statement3_<YYYYMM>.csv` with the GST portal Statement 3 columns. Export type is WOPAY for LUT zero-rated rows and WPAY for IGST-paid rows. The WPAY eligible ITC is `0.00`. Realized amounts appear as `<CUR> <amount>`.
- `gstr1_table6a_<YYYYMM>.csv`. Zero-rated rows, with the Integrated Tax column `TO_CONFIRM` for WPAY.
- `rfd01_statement3_<YYYYMM>.meta.json` with `ca_verified: false`, the D9 banner, issues, excluded rows and totals.
- Ledger rows are joined to the parsed Shipping Bill and e-BRC files in the staging folder. Blank port, date and realized fields are filled from the parsed record. Disagreements are raised as issues and are not overwritten.
- Rows outside `--period` are excluded and listed. A GSTIN that fails the format check is flagged.
- **CA-only upload.** The CA reviews and signs off the file before any upload to the GST portal. The file is not uploaded by this playbook.

## What must not happen

- No live ERPNext write, FIRC or e-BRC submission, shipping bill filing or marketplace push from this playbook.
- No zero-rated invoice while the LUT ARN is `TODO_LUT_ARN`.
- No price or margin used for listing or quoting until the promoter has set the output to `APPROVED` and CA has signed off the LUT, incentive and FEMA treatment.
- No GST portal upload of the RFD-01 statement or Table 6A until the CA has signed off (`ca_verified` true).
- No CHA handover while `ready_to_send` is false in the packet metadata.
- No AI fallback in `parse-doc` unless `--ai-fallback` is passed, the run is live, the API key is real and the governor is OK.
- No real identifiers in fixtures, prompts or commits.
- Stop and ask the owner before using any new external service or credential (AGENTS.md §12).
