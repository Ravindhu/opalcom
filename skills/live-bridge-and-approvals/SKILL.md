---
name: live-bridge-and-approvals
description: Use for three tools that cut manual work and stay behind the D8 gate. A read-only ERPNext schema probe (GET only, no writes), a marketplace rate-card CSV importer that writes verified:true only from an APPROVED proposal, and a Telegram approval bot with digest-bound Approve, Reject and Hold buttons. The bot refuses CA-locked (D9) packets. Dry-run is the default. Live paths need --live and OPALCOM_LIVE_ENABLED=1.
---

# Live bridge and approvals (dry-run playbooks)

Three scripts. Each one is dry-run by default, writes PENDING packets or reports only, and exits 3 when a live path is requested without its gates. Run from the repository root. Staging output goes to `data/staging_approvals/` (git-ignored). Fixtures are synthetic and marked FIXTURE ONLY.

## 1. Read-only ERP schema probe (`scripts/erpnext_schema_probe.py`)

**Dry-run (default):** `python3 scripts/erpnext_schema_probe.py --dry-run`
- Compares `scripts/config/erp_schema_manifest.json` (every DocType and field opalcom relies on) with the fixture `scripts/tests/fixtures/erp_schema/doctypes.json`.
- Writes `schema_probe_report.json` to the staging folder. It holds field names and types only. `writes_performed` is always 0.

**Live (read-only):** `python3 scripts/erpnext_schema_probe.py --probe-live` with `OPALCOM_LIVE_ENABLED=1` and ERP credentials in `.env`.
- Issues `GET /api/resource/DocType/<name>` only, through `ErpClient.get_doctype_meta`. No other ERP method is used.
- Without the flag, the env var, or credentials it refuses (exit 3).

Statuses: `MATCHED`, `MISSING_CUSTOM_FIELD`, `MISSING_FIELD` (standard field), `TYPE_MISMATCH`, `MISSING_DOCTYPE`. `--strict` exits 1 when there are findings.

Limit: the manifest's standard fieldnames are unverified. Run the live probe once and confirm them before relying on the report.

## 2. Marketplace rate-card importer (`scripts/import_rate_cards.py`)

**Stage (dry-run default):** `python3 scripts/import_rate_cards.py --input <fee_schedule.csv>`
- Parses a fee schedule for amazon, flipkart or meesho. One channel per file.
- Stages `rate_card_update_<YYYYMMDD>_<channel>.json` as PENDING, with `verified: false`, and prints the diff against the current card.
- The file name includes the channel, so one day can hold several channels. That differs from the plain `rate_card_update_<YYYYMMDD>.json` in the plan.

CSV columns: `channel, category, commission_pct, closing_fee_inr, fixed_fee_inr, collection_fee_inr, fee_gst_pct, shipping_up_to_kg, shipping_inr, source, as_of`. One row per shipping slab. Fee columns must match across the channel's rows. A `default` category is required.

Refused as invalid (exit 2): a placeholder, blank or TODO source; non-numeric or out-of-range values; a conflicting price for the same slab; a bad `as_of` date.

**Apply (only after approval):** `python3 scripts/import_rate_cards.py --apply-approved <proposal.json>`
- Accepts only a record whose status is `APPROVED`. Any other status is refused (exit 3) and nothing is written.
- Recomputes the payload hash. A changed payload is refused.
- Writes `data/rate_cards/<channel>_fees.json` with `verified: true`, `verified_at`, `verified_by` (the approver ID) and `approval_file`. The `return_penalty_inr` value is kept.
- Once verified, `scripts/rate_card_drift.py` (FR-16) can raise alerts for that channel.

Owner note: a verified card is only as good as its source. Check the figures against the seller fee schedule before approving (O4 in `doc/agent/IMPLEMENTATION_PLAN.md`).

## 3. Telegram approval bot (`scripts/telegram_approval_bot.py`)

It builds on `telegram_approver.py`, which already handles `/pending`, `/approve`, `/reject`, the allowlist and replay protection. This bot adds the packet view and the digest-bound buttons.

**Render and replay (dry-run default):**
`python3 scripts/telegram_approval_bot.py --callbacks-file <updates.json> --chat-id <id> --allowed-user <id>`
- Prints each PENDING packet as a message with buttons, and the decision each callback would produce.
- Writes nothing and makes no network call. `WOULD_APPROVED` and `WOULD_REJECTED` mean the transition would happen in live mode.

**Live poll (`--poll-once --live`) and send (`--send-pending --live`):** both need `OPALCOM_LIVE_ENABLED=1` and `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `TELEGRAM_ALLOWED_USER_IDS` in `.env`. An empty allowlist refuses everyone. The poll records the last update ID in `data/telegram_approval_state.json`.

Button data is `approve|reject|hold:<digest16>:<packet file name>`, at most 64 bytes. If a name is too long, the packet gets no buttons. The digest is the first 16 hex characters of the packet's SHA-256 payload hash.

Decision order for each press:
1. Sender in the allowlist and chat matches. Otherwise `REFUSED_UNAUTHORISED`.
2. Button format valid. Otherwise `REFUSED_BAD_DATA`.
3. Payload hash matches its record. Otherwise `REFUSED_TAMPERED`, and nothing changes.
4. Button digest matches the current version. Otherwise `REFUSED_STALE`. The owner should ask for a fresh packet.
5. **D9 CA lock:** a payload or record with a `ca_verified` key that is not true cannot be approved or rejected. Such a press gets `REFUSED_CA_LOCKED`. Hold is still allowed.
6. Status is PENDING. Otherwise `NO_CHANGE`.

Approve and reject go through `approval_store.decide()`, which records the timestamp, the actor ID and the transition in the audit log. Hold writes an audit line only. Nothing executes from a button. Execution stays a separate, explicit step.

## 4. Digest acknowledgement (`telegram_approval_bot.py`)

- `--stage-digest --digest-file F` (dry-run) stores the digest in `data/staging_approvals/digests/` and prints its message with an **Acknowledge** button. The button carries the first 16 hex characters of the digest's SHA-256.
- Tapping Acknowledge records the promoter's timestamped receipt through `safe_pause.acknowledge()`. That resets the 48-hour D10 clock (CLAUDE.md §2C). It does **not** lift a pause; only `safe_pause.py --resume` does.
- Refused: a tampered digest (`REFUSED_TAMPERED`), an unknown digest, or a sender outside the allowlist. Digest files are kept out of the approval queue.
- `--send-digest --live` sends the digest. It needs `OPALCOM_LIVE_ENABLED=1` and the Telegram credentials, or it exits 3.

## 5. Monthly CA review pack (`scripts/ca_review_pack.py`)

`--period YYYY-MM --gst-dir D --tds-dir D --msme-dir D --recon-dir D` bundles one period's packet outputs into `data/staging_approvals/ca_review_pack_<YYYYMM>/`:
- `gst/`, `tds_194o/`, `msme/`, `reconciliation/` hold copies of the source files, each with a SHA-256.
- `manifest.json` lists every file, with `status: PENDING_CA_REVIEW` and `ca_verified: false`.
- `SHA256SUMS.txt` holds the same hashes in standard format.
- `CA_SIGN_OFF_CHECKLIST.md` lists the review items, marks any missing section, and has blank sign-off lines. The pack records no sign-off.

Refused (exit 3, nothing written): any source that claims `ca_verified: true`, at any depth. Each source folder must hold one period only. A missing section is reported in the checklist, not hidden.

## 6. Amazon SP-API order ingest (`scripts/sync_amazon_spapi.py`)

Dry-run only. Input is an SP-API Orders payload (fixture or a saved response). It normalises FBA (`AFN`) and merchant-fulfilled (`MFN`, including Easy Ship) lines through the shared ingest, stages a PENDING `ORDER_IMPORT`, and skips Canceled orders.

- **Idempotent across runs:** for every channel (`amazon`, `meesho`, `flipkart`, `webstore`), a line already in a PENDING or APPROVED `ORDER_IMPORT` for that channel is skipped, keyed on `channel_order_id` and `sku` via `channel_ingest.staged_keys()`. A REJECTED proposal does not block re-ingest. Within one file, duplicates are skipped by `channel_ingest`. Re-uploading the same export returns `NOTHING_NEW` and writes no proposal.
- **`--live` (read-only fetch)** needs `OPALCOM_LIVE_ENABLED=1` and `AMAZON_SP_REFRESH_TOKEN`, `AMAZON_SP_CLIENT_ID`, `AMAZON_SP_CLIENT_SECRET` and `AMAZON_SP_MARKETPLACE_ID`, none a placeholder. Otherwise it exits 3 before any network call. When allowed, it does the LWA token exchange (one POST), pages through `GET /orders/v0/orders` with `NextToken`, and calls `GET /orders/v0/orders/{id}/orderItems` once per order. The India marketplace is on the EU endpoint. Results are staged as PENDING `ORDER_IMPORT` with `source: live`. Nothing is written to Amazon. Tokens and response bodies are never printed.
- The field mapping is still provisional (`verified: false`). The proposal carries `mapping_verified`, and the summary warns. Check one live sandbox response before relying on the mapping (O3).

## 7. Holiday-mode payloads for Safe Pause (`scripts/marketplace_holiday_mode.py`, PRD FR-20)

- While Safe Pause is stored, one `HOLIDAY_MODE_SET` payload per channel (amazon, flipkart, meesho, webshop) is staged as PENDING. Each payload says `api_status: NOT_CALLED`. The paused run engine stages these automatically.
- `--live` and `--apply-approved` always exit 3. Live channel handling-time changes need verified credentials and API schemas (O3, O4). Nothing is sent to a marketplace.

## 8. Razorpay webhook receiver (`scripts/razorpay_webhook_receiver.py`, O8)

- **Signature:** `X-Razorpay-Signature` must equal the HMAC-SHA256 hex of the raw body with the webhook secret. Comparison is constant-time. A bad or missing signature returns 401 and stages nothing.
- **Events:** `payment.captured` becomes a payment row and `settlement.processed` becomes a settlement row. Both use the exact headers of the reconciler inputs (`razorpay_payments_<period>.csv`, `razorpay_settlements_<period>.csv`). `order.paid` and other events return `IGNORED`. Contact and email fields are never copied.
- **Staging:** each accepted delivery becomes one PENDING `RAZORPAY_EVENT_IMPORT`. Payments and settlements already in a PENDING or APPROVED proposal are skipped, so Razorpay redeliveries return `NOTHING_NEW`.
- **Dry-run (default):** verifies the fixture `scripts/tests/fixtures/recon/razorpay_webhooks_sample.json`, which is signed with a fixture-only secret. The real `RAZORPAY_WEBHOOK_SECRET` is never used in dry-run.
- **`--serve-live`** binds `127.0.0.1:8787` only when `OPALCOM_LIVE_ENABLED=1` and `RAZORPAY_WEBHOOK_SECRET` is set and not a placeholder. Otherwise it exits 3 before binding. TLS is terminated by the VPS reverse proxy (O8). `--live` is always refused.

## 9. Shiprocket AWB tracking (`scripts/shiprocket_awb_sync.py`, O6)

- **Read-only.** The only calls are `POST /v1/external/auth/login` and `GET /v1/external/courier/track/awb/<awb>`. No order, booking or cancel endpoint is ever called.
- **Events:** an event fires only on a transition into NDR or RTO, compared with the stored state. NDR becomes a PENDING `NDR_FOLLOWUP` shaped like `whatsapp_support_engine.py` events. The engine needs the customer phone, which must be resolved from ERP at approval time and is never stored here. RTO becomes a PENDING `RTO_TRACKING` that triggers `rto_claims_prep.py`. The warehouse scan log is still what grades the return, so the return station writes that row on receipt.
- **Status mapping** (`classify`) is UNVERIFIED against a live account. Treat the first live run as a supervised check.
- **Dry-run (default)** reads fixture responses and writes no state. **`--live`** needs `OPALCOM_LIVE_ENABLED=1`, `SHIPROCKET_EMAIL` and `SHIPROCKET_PASSWORD` (not placeholders). A login failure stages nothing and leaves the state file unchanged. Per-AWB errors are counted by class only. The state file `data/shiprocket_awb_state.json` is git-ignored.

## 10. Full synthetic business simulation (`scripts/simulate_e2e_business.py`)

- **What it does:** generates a seeded, cross-linked synthetic business (Amazon, Flipkart, Meesho, webshop and B2B) and runs the real pipeline end to end: ingest with re-upload dedupe, margin and coupon guards, buy-box and ad checks, warehouse scan-to-seal and wave picks, Shiprocket NDR and RTO, WhatsApp and RTO prep, Razorpay webhooks and bank reconciliation, inventory and D2C, GST, TDS, MSME, the CA review pack, and the CEO digest.
- **Isolation:** `scripts/` and the tracked `data/rate_cards/` are copied into `<out-dir>/sandbox/`. Every module runs from that copy, so its default staging queue, usage log, safe-pause state and audit log stay inside the run folder. The real `data/staging_approvals/` is never touched.
- **Zero live calls:** every module runs in dry-run with a scrubbed environment (no `OPALCOM_LIVE_ENABLED`, no credentials). The harness refuses to pass `--live`, `--serve-live`, `--apply`, `--notify` or `--send-digest`.
- **Run it:**
  - `python3 scripts/simulate_e2e_business.py --days 7` (default output: `data/simulation_run_<timestamp>/`, git-ignored)
  - `python3 scripts/simulate_e2e_business.py --days 3 --out-dir <new-empty-folder> --seed 20261225 --as-of 2026-12-25`
  - `--days` is 1 to 31. The window stays inside one month, because recon and GST are monthly. A window that crosses the month start is clipped and the report says so.
- **Outputs:** `simulation_report.md` (human-readable: channel results, financials, step table, PENDING approvals by module, guardrails, checks, digest) and `simulation_summary.json` (the same data, machine-readable).
- **Limits:** fee percentages, shipping and RTO logistics are simulation assumptions, not verified schedules (O4). Some inputs are copied from tracked fixtures, and the report lists them. Contribution excludes ads and overheads. Every tax output stays `ca_verified: false` (D9), and every proposal stays PENDING (D8).
- **Tests:** `scripts/tests/test_simulate_e2e_business.py` (10 tests) runs a seeded 3-day simulation twice and checks: clean completion, zero live calls, report and summary written, identical results for the same seed, and the tracked repo untouched. The verifier runs a 2-day version in `check_simulation_harness()`.

## Tests and verification (transports)

- `scripts/tests/test_live_transports.py` (21 tests): Amazon gates, token failure, pagination and read-only GETs; Razorpay HMAC valid, tampered and wrong-secret cases, redelivery, column headers against the reconciler CSVs; Shiprocket classification, gates, read-only calls and transitions; owner confirmations.
- `scripts/verify_vps_dryrun.py` runs `check_live_transports()`: each live path refuses without its gate, and each dry-run stages PENDING with the expected result.

## Tests and verification

- `python3 -m unittest discover -s scripts/tests -t scripts/tests` includes `test_live_bridge_tools.py` (31 tests). They cover exact probe findings, a GET-only live probe, the refused live path, CSV validation, stage and apply, tamper and stale checks, D9 refusal, unauthorised senders and the live refusal paths.
- `python3 scripts/verify_vps_dryrun.py` runs `check_live_bridge_tools()`: a dry-run for each tool with its fixture result, and a refusal check for each live path.

## Still owner or CA items

- O5: live ERP schema check. Run `--probe-live` once and update the manifest.
- O7: Telegram bot token and allowlist. Without them the live paths refuse.
- O4: verified marketplace fee schedules before any card is approved.
- D9: CA sign-off for any tax or GST packet. Those packets are locked from Telegram by design.
