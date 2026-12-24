# ERPNext v15 + Frappe India Compliance: GST field mappings

**Status: UNVERIFIED.** Every doctype and field name below is the expected name from the project request and the
India Compliance app. None has been checked against the live or staging ERP. The live path in
`scripts/erp_gst_adapter.py` is refused (exit 3) while `SCHEMA_VERIFIED = False`. Flip it only after the owner signs off a
staging schema check and the CA reviews the mappings.

| Doctype | ERP field | Internal field | Notes (UNVERIFIED) |
|---|---|---|---|
| Sales Invoice | `name` | `invoice_no` | |
| Sales Invoice | `posting_date` | `invoice_date` | |
| Sales Invoice | `customer_gstin` | `buyer_gstin` | Empty for B2C. |
| Sales Invoice | `place_of_supply` | `place_of_supply` | Expected format `NN-State Name`, for example `33-Tamil Nadu`. The code is checked against the state table. |
| Sales Invoice | `gst_category` | `channel` | `Overseas` maps to `export`. Other values map to `webshop`. |
| Sales Invoice | `ecommerce_gstin` | `channel` | When set, the channel is `marketplace_erp`. TCS applies to marketplace net taxable. |
| Sales Invoice | `is_reverse_charge` | warning | Outward reverse charge is not handled by the packet. CA to route. |
| Sales Invoice | `is_return`, `return_against` | `is_credit_note`, `original_invoice_no` | Return amounts are negative. |
| Sales Invoice Item | `gst_hsn_code` | `hsn` | |
| Sales Invoice taxes | `account_head` (`IGST - ...`) and `tax_amount` | `igst`, `cgst`, `sgst` | The head is the text before ` - `. |
| Purchase Invoice | `supplier_gstin` | `supplier_gstin` | |
| Purchase Invoice | `is_reverse_charge` | `reverse_charge` | Foreign services under RCM are handled by `gst_filing_prep.build_rcm` from the foreign services file. |
| Purchase Invoice | `ineligibility_reason` | `category` | `Ineligible As Per Section 17(5)` maps to `section_17_5_ineligible`. `ITC Restricted Due To PoS` maps to `ineligible_pos`. `Ineligible Other` maps to `ineligible_other`. All three are blocked. |
| Purchase Invoice Item | `item_group` | `category` | Used when there is no ineligibility reason. |
| Payment Entry | `paid_amount` | `credit_inr` | |
| Payment Entry | `reference_no` | `utr` | Expected to hold the bank UTR. Confirm. |
| Customs Bill of Entry | `boe_number`, `posting_date`, `igst_amount` | `boe_number`, `boe_date`, `igst_itc` | Compare with the GSTR-2B import section. |

Items not verified and needing a staging check: the exact doctype names, the custom field names
(`ecommerce_gstin`, `ineligibility_reason`), the `place_of_supply` string format, and whether the Bill of Entry doctype
exists in the installed India Compliance version.
