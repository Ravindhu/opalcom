# Implementation Plan: Gaps, Fixes and Owner Actions

Status: working plan. The closure round builds on `2a01e37` (901 unit tests, verifier 179 checks, 178 pass, 1 warning, 0 fail). The live-wiring round is `b1c7926`; the simulation round builds on it (879 unit tests, verifier 179 checks, 178 pass, 1 warning, 0 fail). Earlier round built on `95390b9` (2026-12-25): 869 unit tests passing, verifier 178 checks (177 pass, 1 warning for the missing `.env`, 0 fail). Owner confirmations for D10 (48-hour digest trigger) and the split UTR tolerances are recorded in `scripts/config/owner_decisions.json`.

This plan scopes work to the six MVP modules in `PRD.md` §3.1 and the foundation. Post-MVP items in `PRD.md` §3.2 stay out of scope until the owner moves them in (D1). Every item is dry-run and PENDING under D8. Tax outputs stay `ca_verified: false` under D9.

## 1. MVP coverage against PRD §3.1 and the FR list

| Module | Requirement | Status | Where | Plan |
| :--- | :--- | :--- | :--- | :--- |
| M1 | Meesho CSV ingest | Built | `sync_meesho_csv.py` | none |
| M1 | Flipkart XLSX/CSV ingest (D4) | Built | `sync_flipkart_csv.py` | none |
| M1 | Own webstore order ingest | Built (provisional) | `sync_webstore_csv.py`, mapping `verified: false` | Needs a real webstore export to verify columns |
| M1 | Amazon SP-API order ingest | Built (live read-only fetch, gated) | `sync_amazon_spapi.py`: LWA token, paginated orders, order items; cross-run idempotent | Needs O3 credentials in `.env` and one verified sandbox response (mapping still `verified: false`) |
| M1 | Idempotent on channel order ID (FR-07) | Built | `channel_ingest.py` (duplicates skipped, conflicts held) | none |
| M1 | Book to state GSTIN branch | Partial | `gst_filing_prep.py`, branch map in profile | Depends on ERP field verification (O5) |
| M2 | Batch by courier cutoff, BOM deduction | Built | `wave_picker.py` (BOM from fixture; ERP Bin read not built) | O5 for live Bin read |
| M2 | Barcode scan verification before seal (FR-08) | Built | `scan_pack_verifier.py` (dry-run) | Bench sealing remains manual by design |
| M2 | AWB generation | Partial | `sync_shiprocket.py` | Check against the live Shiprocket account (O6) |
| M2 | AWB tracking, NDR and RTO detection | Built (read-only, gated) | `shiprocket_awb_sync.py` → PENDING `NDR_FOLLOWUP` and `RTO_TRACKING` | O6 credentials; status mapping unverified until one live run is checked |
| M3 | Multi-GSTIN sales, credit notes, filed-period lock | Built | `gst_filing_prep.py`, `erp_gst_adapter.py` (SCHEMA_VERIFIED=False) | O5 |
| M3 | TCS §52 and 194-O ledgers | Built | `gst_filing_prep.py` (`build_tcs`) | CA sign-off (D9) |
| M3 | Bank and gateway UTR matching | Built, shared matcher | `utr_match.py` used by `reconcile_settlements.py` and `razorpay_bank_recon.py` | Tolerances differ (₹1.00 gateway, ₹0.50 Razorpay): owner decision (see §4) |
| M3 | Rate-card drift alert above 1.5% (FR-16) | Built (gated) | `rate_card_drift.py` | Blocked until rate cards are verified (O4) |
| M4 | 194C/194J challan guard | Built | `tds_msme_guard.py`, `tds_compliance_packet.py` | CA sign-off (D9) |
| M4 | MSME 43B(h) priority, 40 and 45 day flags | Built | `msme_aging_tracker.py`, `ap-payment-batcher` skill | CA sign-off (D9) |
| M5 | Margin floor (`custom_min_margin_pct`) | Built | `margin_rules.py`, `ad_margin_controller.py` | none |
| M5 | Deal-lock guard | Built | `ad_margin_controller.py`, `competitor_buybox_intel.py` | none |
| M5 | Coupon and discount margin check (FR-19) | Built | `coupon_margin_guard.py` (dry-run) | none |
| M6 | 8 AM digest with pending items, sales, AI spend | Built | `run_engine.py`, `send_digest.py` | Telegram live send needs owner token (O7) |
| M6 | AI cost governor, halt at 85% | Built | `ai_cost_governor.py` | none |
| Foundation | Approval executor, PENDING gate | Built | `execute_approved.py`, `approval_store.py` | none |
| M3 | Monthly CA review pack | Built | `ca_review_pack.py` (manifest, SHA-256, checklist, D9 refusal) | CA sign-off (D9) |
| FR-20 | Holiday-mode payloads on Safe Pause | Built (dry-run) | `marketplace_holiday_mode.py` | Live channel calls not built (O3, O4) |
| FR-07 | Digest acknowledgement resets the 48-hour clock | Built | `telegram_approval_bot.py` (Acknowledge button) | Live send needs O7 |
| M3 | Razorpay settlement intake by webhook | Built (HMAC-verified receiver, gated listener) | `razorpay_webhook_receiver.py` → PENDING `RAZORPAY_EVENT_IMPORT` in recon CSV shape | O8 production HTTPS domain and reverse proxy; the owner's webhook secret |
| Foundation | ERPNext field names verified | **Not done** | `doc/agent/ERP_GST_FIELD_MAPPINGS.md` | O5 (needs live schema) |

## 2. Fixes this round

- **F1 Barcode scan verification (FR-08).** Compares each order's expected units with its scan log. Seal is allowed only for `VERIFIED` orders. Wrong, extra or missing scans block the order. Dry-run; no ERP write.
- **F2 Coupon margin guard (FR-19, CLAUDE §2A.3 and §2A.4).** Blocks any coupon on a deal-locked SKU. Blocks any coupon whose post-discount net margin falls below the channel floor. Stages only passing coupons as PENDING.
- **F3 Rate-card drift (FR-16).** Compares settlement fee deductions with the rate card. Alerts above 1.5%. If the rate card is unverified it refuses to alert and says so. No false comfort from placeholder rates.
- **F4 Webstore order ingest (M1).** A provisional `webstore` mapping and a thin wrapper over `channel_ingest.py`. Marked `verified: false` until a real webstore export is checked.
- **F5 Documentation.** The stale MVP table in `doc/agent/README.md` is updated. Each new module gets a skill section and a verifier check.

## 3. Post-MVP (out of scope, PRD §3.2)

Not built, by design: COD confirmation firewall, drawing-power statement, return claims beyond the existing scripts, blind ABC cycle counts, compliance vault and POA drafts, product simulator, dead-stock liquidation automation, B2B quoter, QR retention, Chatwoot, WhatsApp COD messaging, Safe Pause Mode (needs D10), live Flipkart API, live channel writes, Next.js storefront, ESIC/EPF watch, multi-VPS. The owner moves items in with a PRD §12 decision.

## 4. Bugs and technical debt found

- `doc/agent/README.md` MVP table was stale. Fixed in F5.
- UTR matching is shared (`utr_match.py`). The split tolerances are CONFIRMED by the promoter on 2026-12-25 and are no longer a debt item: marketplace gateway ₹1.00 (tested at the boundary), Razorpay ₹0.50. `owner_decisions.py --validate` checks them against the live constants. A full merge of the two reconcilers still waits for the Razorpay field keys (O5).
- Resolved: cross-run duplicate protection now covers Meesho, Flipkart, webstore and Amazon through one helper, `channel_ingest.staged_keys()`. A re-upload of the same export returns `NOTHING_NEW` and stages nothing. REJECTED proposals do not block re-ingest; PENDING and APPROVED ones do. Keys are scoped per channel.
- Rate cards (`data/rate_cards/*.json`) and the channel mappings are placeholders (`verified: false`). Every marketplace fee output depends on them and must stay gated until the owner loads verified values.
- `scripts/config/export_rules.json` has `TODO_LUT_ARN` and `TODO_AD_CODE`. Export blockers are intended until the CA enters the real values.
- Razorpay Settings and Payment Gateway field keys are not verified against a live schema (labels are confirmed; see `skills/erpnext-payments-setup`).
- Stale "not built" wording exists in several LIVE_REFUSAL messages. These are accurate for dry-run builds; no change needed.

## 5. Owner and CA actions (cannot be automated)

- **O1** D7: legal entity name and `[REPLACE_…]` placeholders in `.env` (`COMPANY_*`). Still open.
- **O2** D9: CA sign-off on GST rates, TDS rates, 43B(h) scope, ITC treatment, export LUT and AD code. Still open. Includes the 194J sub-code split: `194J_PROF` (10%, professional) and `194J_FTS` (2%, technical services). The owner has confirmed the standard bifurcation, and the CA signs off in the monthly `CA_SIGN_OFF_CHECKLIST.md` review (generated per period by `ca_review_pack.py`). `ca_verified` stays false until the CA signs.
- **O3** Amazon SP-API credentials in `.env` (`AMAZON_SP_*`, including `AMAZON_SP_MARKETPLACE_ID`), then one verified sandbox response before the mapping is set to `verified: true`. The live read-only fetch is built and gated.
- **O4** Verified marketplace fee schedules (Amazon, Flipkart, Meesho) and a real webstore order export. Still open.
- **O5** Read access to the live ERPNext schema (or a DocType export) to verify field keys. The GET-only probe is built. Still open.
- **O6** Shiprocket credentials (`SHIPROCKET_EMAIL`, `SHIPROCKET_PASSWORD`) and one supervised live tracking run to confirm the status mapping. The read-only tracker is built and gated.
- **O7** Telegram bot token and chat ID in `.env` (for the live digest). Left unset is safe: sends stay refused. Still open.
- **O8** Production HTTPS domain for the Razorpay webhook, a reverse proxy in front of `127.0.0.1:8787`, and `RAZORPAY_WEBHOOK_SECRET` in `.env`. The receiver is built and gated.
- **O9** Owner decisions. D2, D3, D5 and D10 are LOCKED. The D10 48-hour digest trigger (`DIGEST_UNACK_48H`) is CONFIRMED, and the split UTR tolerances are CONFIRMED (gateway ₹1.00, Razorpay ₹0.50), both recorded 2026-12-25 in `scripts/config/owner_decisions.json`. Still open: the real D7 values on the VPS (O1).

## 6. Live-Wiring Backlog (what turns on when an owner item closes)

Every item below is built and gated. Each one refuses live calls until its owner input exists, and each dry-run stages PENDING proposals only (D8).

1. **Amazon SP-API live order fetch** (`sync_amazon_spapi.py --live`). Built, read-only. Waiting on O3 credentials and one verified sandbox response. Largest manual-work saving: removes the Amazon order export.
2. **Razorpay webhook settlement intake** (`razorpay_webhook_receiver.py --serve-live`). Built, HMAC-verified. Waiting on O8 (domain, reverse proxy, secret). Removes manual settlement downloads.
3. **Shiprocket AWB tracking, NDR and RTO** (`shiprocket_awb_sync.py --live`). Built, read-only. Waiting on O6 and a supervised live check of the status mapping. Feeds the NDR follow-up and RTO claim prep.
4. **Telegram digest and approval buttons, live** (`telegram_approval_bot.py --send-digest --live`). Built, dry-run. Waiting on O7. Lets the owner clear the approval queue from a phone.
5. **ERPNext schema verification** (`erpnext_schema_probe.py --probe-live`). Built, GET only. Waiting on O5. Removes most manual schema checking.
6. **Rate-card import from a seller fee schedule** (`import_rate_cards.py`). Built, verified only through an APPROVED proposal. Waiting on O4 to unblock F3 for real.
7. **Consolidate the settlement reconcilers.** UTR matching is shared, and the tolerance decision is confirmed (split stays). Waiting on O5 for the Razorpay field keys.
8. **Scheduled daily run on the VPS.** An owner decision. The executor timer ships disabled by policy (D5).

## 7. Verification

- Unit suite: `python3 -m unittest discover -s scripts/tests -t scripts/tests`.
- Verifier: `python3 scripts/verify_vps_dryrun.py`, with a check for each new module.
- Each module: dry-run PENDING packet, `--live` refused with exit 3, no secret or PII in fixtures.
- Secret scan on every changed file before commit.

## 8. Fix log

- Closure round (on `2a01e37`): four items closed. (1) Razorpay approved-event export: `razorpay_webhook_receiver.py --export-approved` writes the reconciler CSVs from APPROVED `RAZORPAY_EVENT_IMPORT` proposals only, with receipts in git-ignored `data/razorpay_export_receipts.json` so each id exports once. (2) Simulation NDR and RTO routing: `whatsapp_support_engine.py` and `rto_claims_prep.py` take an opt-in `--staging-dir` and stage one PENDING record each (`WHATSAPP_NDR_DRAFTS`, `RTO_CLAIM_DRAFTS`). The simulation passes it and asserts the routing in `simulation_summary.json` (`routing` block and two checks). Finding: the simulation's synthetic window has no marketplace RTO, so no RTO claim is drafted there. Claim drafting is covered by a unit test against the `rto_claims_prep` fixture, which drafts 3 claims and stages one record. (3) 48-hour digest trigger: `safe_pause.evaluate()` honours the owner's `D10_48h_digest_trigger` confirmation (on unless set to false, and on if the file is missing). `run_engine.py` already calls it on every operational run. The stored field is `last_ack_at`, not `last_digest_ack_at`. The trigger only fires after a first acknowledgement, which is deliberate. An acknowledgement resets the clock; only `--resume` lifts a pause. (4) TDS and MSME views: `tds_msme_guard.py` accrues only on UNPAID invoices, reports accrual by section and the Section-NONE unpaid value, and labels its view. The MSME digest carries that view as `tds_accrual_view`. The TDS packet states that the two views do not add. Also found: the guard's rate table had no 194J sub-codes, so any `194J_PROF` invoice was rejected into exceptions. It now has `194J_PROF` at 10% and `194J_FTS` at 2% (legacy `194J` kept). Tests in `test_round_closures.py` (22 tests). The simulation's repo-untouched test now compares git status before and after the runs, not for harness file names. Verifier unchanged at 179 checks (178 pass, 1 warning, 0 fail).

- Live-wiring round (on `95390b9`): owner confirmations recorded for D10 (48-hour digest trigger) and the split UTR tolerances, enforced by `owner_decisions.py --validate`. Amazon SP-API: gated live read-only fetch (LWA token, paginated orders, order items), refused without `OPALCOM_LIVE_ENABLED=1` and four non-placeholder settings. The live path also needs `AMAZON_SP_MARKETPLACE_ID`, and its refusal message now names that variable. Razorpay webhook receiver: HMAC-SHA256 verification of the raw body, normalisation of `payment.captured` and `settlement.processed` into the reconciler CSV columns, PENDING `RAZORPAY_EVENT_IMPORT` with redelivery dedupe, listener bound to 127.0.0.1 only when gated, and a signed fake fixture with a tampered delivery. Shiprocket AWB tracker: read-only login and AWB tracking, NDR and RTO transitions staged as PENDING, state recorded only after a successful live run. Tests in `test_live_transports.py` (21 tests). Verifier gained `check_live_transports()`.

- Final gap closure (on `e25319f`): Telegram digest Acknowledge button resets the 48-hour D10 clock (not a resume). Shared UTR matcher used by both reconcilers. Monthly CA review pack with manifest, SHA-256 and checklist, refusing any ca_verified true source. Amazon SP-API dry-run adapter with cross-run idempotency, live refused (exit 3). Holiday-mode payloads staged on pause, live and apply refused. Test file `test_final_gap_closure.py` (28 tests). Also corrected a pause test from the previous round that assumed nothing was staged while paused.

- Cross-run ingest dedupe (on `234a460`): `channel_ingest.staged_keys()` is the single implementation, used by Meesho, Flipkart, webstore and Amazon (`sync_amazon_spapi.py` now calls it). Re-uploading the same export stages nothing new; overlapping files stage only the new orders; REJECTED proposals do not block. Tests in `test_crossrun_dedupe.py` (6 tests). Verifier gained a Meesho and Flipkart double-run check.

- End-to-end simulation harness (`scripts/simulate_e2e_business.py`): seeded, cross-linked synthetic business (Amazon, Flipkart, Meesho, webshop, B2B) run through the real modules in an isolated sandbox with zero live calls. Writes `simulation_report.md` and `simulation_summary.json` into a git-ignored run folder. Tests in `test_simulate_e2e_business.py` (10 tests); verifier runs a 2-day version. Findings during build, all fixed in the harness data rather than the modules: wrong GS1 check digits (the verifier correctly blocked them), wrong RTO condition codes, and bare TDS section numbers instead of the rule sub-codes (194I_LB, 194J_PROF).

Filled in as each fix lands.

- F1 done: `scan_pack_verifier.py`. Fixture run: 1 sealable, 5 blocked. Fixed UNKNOWN_ORDER never firing.
- F2 done: `coupon_margin_guard.py`. Fixture run: 1 passing, deal lock and floor blocks.
- F3 done: `rate_card_drift.py`. Placeholder cards blocked, no alert raised. Boundary test at 1.5%.
- F4 done: `sync_webstore_csv.py`, provisional mapping, `mapping_verified` on the staged payload.
- F5 done: README MVP table refreshed; skill `skills/fulfilment-pricing-guards/SKILL.md` added.
- Owner decisions (2026-12-25): D2, D3, D5, D10 LOCKED; D7 policy LOCKED, values pending on the VPS. Recorded in `scripts/config/owner_decisions.json`, validated by `scripts/owner_decisions.py --validate`.
- D10 Safe Pause wired: `scripts/safe_pause.py` (state in git-ignored `data/safe_pause_state.json`). Gates: `run_engine.py` (operational run enforces, dry-run reads only), `execute_approved.py --live`, and `ai_cost_governor.halt_signal`. Resume is explicit: `safe_pause.py --resume --actor-id ID --reason TEXT`.
- D7 gate: live execution refused while any required `COMPANY_*` variable is blank or a placeholder. Only names are printed.
- Tests: 755 OK (suite). Verifier: 153 checks, 152 pass, 1 pre-existing .env warning, 0 fail.
