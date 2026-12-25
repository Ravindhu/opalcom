---
name: erpnext-payments-setup
description: Use to set up ERPNext payments for the webstore. Provisions the INR Razorpay Clearing, COD Courier Remittance Clearing and Payment Gateway Charges ledgers, the Razorpay and Cash on Delivery gateways, the COD mode of payment and Webshop Settings. Covers the Frappe payments app install, the Razorpay webhook (payment.captured and order.paid), and COD courier clearing reconciliation. Dry-run by default. Apply needs an explicit flag, OPALCOM_LIVE_ENABLED=1, and all credentials set.
---

# ERPNext Payments Setup (dry-run by default)

`scripts/setup_erpnext_payments.py` provisions the payment configuration on the ERPNext site. It has two modes.

- **Default (`--dry-run`).** Prints the exact plan and every payload. It makes no ERP calls and never reads the Razorpay
  secret's value. The output shows only `set` or `missing` for each credential.
- **`--apply`.** Writes to the live site. It refuses (exit 3, no ERP write) unless all of the following hold:
  1. the `--apply` flag is given;
  2. `OPALCOM_LIVE_ENABLED=1` is set (CLAUDE.md §2A);
  3. `ERP_BASE_URL`, `ERP_API_KEY` and `ERP_API_SECRET` are set in `.env`;
  4. `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` are set in the environment and are not placeholders;
  5. `COMPANY_IMPORTER_NAME` and `ERP_COMPANY_ABBR` are real values, not placeholders;
  6. the payments DocTypes are installed on the site.

There is no `--live` flag on this script.

Run from the repository root:

```
python3 scripts/setup_erpnext_payments.py --dry-run
OPALCOM_LIVE_ENABLED=1 python3 scripts/setup_erpnext_payments.py --apply
```

## 1. Install the Frappe payments app (one time, on the server)

DocType ownership, checked against the upstream sources in `config/erp_payments.json` (`source_notes`):
- `Payment Gateway` is owned by the Frappe `payments` app. If it is missing, `--apply` refuses and prints the helper below.
  The helper is printed, never run.
- `Payment Gateway Account` is ERPNext core. It has a required link to `Payment Gateway`, so the gateway must exist first.
- `Razorpay Settings` is set up under Integrations > RazorPay Settings (see the ERPNext Razorpay integration guide). If it is
  missing, `--apply` refuses. Confirm which app supplies it on the site before you install anything.
- `Mode of Payment`, `Account` and `Webshop Settings` are ERPNext core.

```
bench get-app payments && bench install-app payments
```

Run it on the server, in the bench directory, on the site's bench. Check the bench directory and site name first. Then run
`--apply` again. Only a missing payments-app DocType triggers the helper. A missing core DocType refuses without it, and the
output says to check the ERPNext version.

**Razorpay is INR-only.** The Razorpay integration works only for a company whose currency is INR. Confirm the company
currency before apply.

## 2. What the provisioner creates or sets

Each step is create-if-missing or a field set. A second run changes nothing that is already correct.

| Step | Target | Notes |
|---|---|---|
| Ledger | `Razorpay Clearing Account - <abbr>` | Under Bank Accounts, type Bank, INR |
| Ledger | `COD Courier Remittance Clearing - <abbr>` | Under Accounts Receivable, no account type (avoids forcing a party), INR |
| Ledger | `Payment Gateway Charges - <abbr>` | Under Indirect Expenses, root type Expense, INR |
| Payment Gateway | `Razorpay`, `Cash on Delivery` | Settings doctype is set for Razorpay only |
| Payment Gateway Account | `Razorpay - INR` (default), `Cash on Delivery - INR` | Razorpay maps to the Razorpay Clearing ledger; COD maps to the COD clearing ledger |
| Mode of Payment | `Cash on Delivery (COD)` | Type Cash, with the COD clearing ledger for the company |
| Razorpay Settings | `api_key` and `api_secret` | Read from `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` at apply time only |
| Webshop Settings | `enable_checkout = 1`, `payment_gateway_account = Razorpay - INR`, `payment_success_url = /orders` | Field set |

**Existing records:** enabling the Razorpay integration in ERPNext creates a Payment Gateway, a Bank-type account head and a
Payment Gateway Account on its own. Check the site for these before apply. The provisioner creates only records that are
missing by exact name. If the integration already made a `Razorpay - INR` account under another name, the provisioner adds a
second one. Remove or rename the duplicate in ERPNext first.

The `<abbr>` suffix comes from `ERP_COMPANY_ABBR`. The company is `COMPANY_IMPORTER_NAME`. Both are in `.env`, and both
placeholders refuse apply.

**Secret handling:** the Razorpay key secret is read from the environment at apply time, sent only in the request body to
Razorpay Settings, and never printed, staged or written to a file. The plan shows `[env RAZORPAY_KEY_SECRET]` in its place.
Store the value in the server's environment (not in `.env` in version control). `.env` is git-ignored.

## 3. Razorpay webhook

Configure this in the Razorpay dashboard, not in ERPNext. Use the URL that the site's payments app exposes for Razorpay
webhooks, and enable the events `payment.captured` and `order.paid`. Set a webhook secret in Razorpay. Keep that secret in
the server environment too. The provisioner does not set it.

The webhook URL must be HTTPS on the production domain. Do not put a real domain or key in this repository. Use the
placeholder in `.env.example` until the owner confirms the domain.

## 4. COD courier clearing reconciliation

Cash on Delivery money is collected by the courier and remitted later. Post it to the COD Courier Remittance Clearing
ledger, then clear it against the courier's remittance statement as it arrives.

- Each COD delivery clears the receivable in the COD clearing ledger. The courier's remittance statement lists the UTR or
  batch ID. The bank credit then clears the clearing ledger.
- Courier charges (COD fee, forward and RTO) are not in this ledger. They go to their own expense ledgers, through the
  courier analyser and reconciliation scripts.
- Any balance left in the clearing ledger after a remittance cycle is an exception for the promoter to review. It is not
  written off automatically.

The reconciliation itself is handled by the existing courier and settlement scripts. This provisioner only creates the
ledgers and the mode of payment.

## 5. Open items (confirm before `--apply`)

Settled from upstream sources:
- Payment Gateway belongs to the payments app. Payment Gateway Account is ERPNext core, with a required link to Payment Gateway.
- Razorpay works only for INR companies. The integration creates a Payment Gateway, a bank account head and a Payment Gateway Account on its own.
- The Razorpay setup fields are labelled API Key and API Secret. The provisioner uses the keys `api_key` and `api_secret`.

Still open (owner or live-site input):
- **Razorpay webhook URL.** Needs the production HTTPS domain, which is not in the repo. Set it in the Razorpay dashboard for
  the events `payment.captured` and `order.paid`. Record the domain in the company profile, not here.
- **Field keys** for Razorpay Settings (`api_key` and `api_secret`), Payment Gateway, Payment Gateway Account, Mode of Payment and Webshop Settings. The labels are confirmed; the schema keys are not. Check them against the live DocType definitions.
- **Parent account group names** (Bank Accounts, Accounts Receivable, Indirect Expenses). Standard ERPNext names; confirm on the site.
- **Payment Gateway Account naming** (`Razorpay - INR`). The autoname rule is assumed.
- **Cash on Delivery gateway.** No settings DocType in config. Confirm what ERPNext expects for a COD gateway.
- **Webshop Settings field names** (enable_checkout, payment_gateway_account, payment_success_url). Not checked against the live site.

Run `--dry-run` first, and check the plan against the live DocType schema before `--apply`.

## 6. Verification

- `python3 -m unittest discover -s scripts/tests -t scripts/tests` runs `test_setup_erpnext_payments.py` with the rest of
  the suite. It covers the dry-run plan, the INR ledger payloads, the gateway and COD mapping, the webshop payload, the apply
  gates, idempotent create-if-missing, the secret appearing only in the Razorpay Settings request body, and the absence of
  hardcoded keys.
- `python3 scripts/verify_vps_dryrun.py` runs `check_erpnext_payments()`. It runs the dry-run only and checks that no ERP call
  is made and no secret value appears. It never runs `--apply`, so the verifier cannot write to a live site.
