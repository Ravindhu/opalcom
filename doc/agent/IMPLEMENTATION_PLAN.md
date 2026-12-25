# Implementation Plan: Gaps, Fixes and Owner Actions

Status: working plan. This round builds on `e25319f` (2026-12-25): 842 unit tests passing, verifier 174 checks (173 pass, 1 warning for the missing `.env`, 0 fail).

This plan scopes work to the six MVP modules in `PRD.md` §3.1 and the foundation. Post-MVP items in `PRD.md` §3.2 stay out of scope until the owner moves them in (D1). Every item is dry-run and PENDING under D8. Tax outputs stay `ca_verified: false` under D9.

## 1. MVP coverage against PRD §3.1 and the FR list

| Module | Requirement | Status | Where | Plan |
| :--- | :--- | :--- | :--- | :--- |
| M1 | Meesho CSV ingest | Built | `sync_meesho_csv.py` | none |
| M1 | Flipkart XLSX/CSV ingest (D4) | Built | `sync_flipkart_csv.py` | none |
| M1 | Own webstore order ingest | Built (provisional) | `sync_webstore_csv.py`, mapping `verified: false` | Needs a real webstore export to verify columns |
| M1 | Amazon SP-API order ingest | Built (dry-run, provisional mapping) | `sync_amazon_spapi.py`, cross-run idempotent | Live fetch not built; needs O3 credentials and a verified mapping |
| M1 | Idempotent on channel order ID (FR-07) | Built | `channel_ingest.py` (duplicates skipped, conflicts held) | none |
| M1 | Book to state GSTIN branch | Partial | `gst_filing_prep.py`, branch map in profile | Depends on ERP field verification (O5) |
| M2 | Batch by courier cutoff, BOM deduction | Built | `wave_picker.py` (BOM from fixture; ERP Bin read not built) | O5 for live Bin read |
| M2 | Barcode scan verification before seal (FR-08) | Built | `scan_pack_verifier.py` (dry-run) | Bench sealing remains manual by design |
| M2 | AWB generation | Partial | `sync_shiprocket.py` | Check against the live Shiprocket account (O6) |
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
- UTR matching is shared (`utr_match.py`). The two reconcilers still differ on tolerance: the gateway keeps its documented ₹1.00 rule (tested at the boundary); Razorpay uses ₹0.50. Unifying them changes gateway outcomes at the boundary, so it needs an owner decision. Full merge of the two reconcilers still waits for the Razorpay field keys (O5).
- Resolved: cross-run duplicate protection now covers Meesho, Flipkart, webstore and Amazon through one helper, `channel_ingest.staged_keys()`. A re-upload of the same export returns `NOTHING_NEW` and stages nothing. REJECTED proposals do not block re-ingest; PENDING and APPROVED ones do. Keys are scoped per channel.
- Rate cards (`data/rate_cards/*.json`) and the channel mappings are placeholders (`verified: false`). Every marketplace fee output depends on them and must stay gated until the owner loads verified values.
- `scripts/config/export_rules.json` has `TODO_LUT_ARN` and `TODO_AD_CODE`. Export blockers are intended until the CA enters the real values.
- Razorpay Settings and Payment Gateway field keys are not verified against a live schema (labels are confirmed; see `skills/erpnext-payments-setup`).
- Stale "not built" wording exists in several LIVE_REFUSAL messages. These are accurate for dry-run builds; no change needed.

## 5. Owner and CA actions (cannot be automated)

- **O1** D7: legal entity name and `[REPLACE_…]` placeholders in `.env` (`COMPANY_*`).
- **O2** D9: CA sign-off on GST rates, TDS rates, 43B(h) scope, ITC treatment, export LUT and AD code.
- **O3** Amazon SP-API credentials and go-ahead (AGENTS §12).
- **O4** Verified marketplace fee schedules (Amazon, Flipkart, Meesho) and a real webstore order export.
- **O5** Read access to the live ERPNext schema (or a DocType export) to verify field keys.
- **O6** Shiprocket account details for AWB checks.
- **O7** Telegram bot token and chat ID in `.env` (for the live digest). Left unset is safe: sends stay refused.
- **O8** Webhook domain for Razorpay (production HTTPS).
- **O9** LOCKED by the promoter on 2026-12-25: D2, D3, D5, D10 (recorded in `scripts/config/owner_decisions.json`). Still open: the real D7 values in `.env` and `data/company_profile.json` on the VPS (O1). The promoter should also confirm the 48-hour digest trigger carried from CLAUDE.md §2C into D10.

## 6. Recommended features (ranked by reduction of manual work)

1. **[Built, dry-run] Read-only ERP schema probe.** `erpnext_schema_probe.py`, GET only. Live run still needs O5. A script that calls the DocType metadata endpoint and reports field keys against `ERP_GST_FIELD_MAPPINGS.md`. It flags mismatches automatically. It writes nothing. This removes most manual schema checking (O5). Effort: small.
2. **[Built, gated] Rate-card import from a seller fee-schedule CSV.** `import_rate_cards.py`. Verified only through an APPROVED proposal. The owner drops one file. The script diffs it against the current card, stages the change as PENDING, and marks `verified: true` only after an owner approval record. Effort: medium. Unblocks F3 for real.
3. **[Built, dry-run] Telegram approval buttons.** `telegram_approval_bot.py` (digest-bound, D9 aware). Live needs O7. `telegram_approver.py` exists. Wiring approve and reject to `decide()` lets the owner clear the queue from a phone. Effort: small. Needs O7.
4. **[Built, dry-run] CA review pack per period.** `ca_review_pack.py`. Sign-off remains a CA action (D9). One folder per month with the GST, TDS, TCS and Razorpay outputs, a checklist and the D9 flags, so the CA signs one document. Effort: medium.
5. **[Partly built] Consolidate the settlement reconcilers.** UTR matching is shared (`utr_match.py`). A full merge still needs the Razorpay field keys (O5) and the tolerance decision (§4). Removes duplicate UTR logic. Effort: small, after O5.
6. **Scheduled dry-run cycle.** `run_engine.py` already runs the daily set. Scheduling it on the VPS is an owner decision (the executor timer ships disabled by policy). Effort: small.
7. **[Built, dry-run] Amazon SP-API order ingest.** `sync_amazon_spapi.py`. Live fetch still needs O3 and a verified mapping. The largest manual-work saving (order exports by hand today). Needs O3. Effort: large.

## 7. Verification

- Unit suite: `python3 -m unittest discover -s scripts/tests -t scripts/tests`.
- Verifier: `python3 scripts/verify_vps_dryrun.py`, with a check for each new module.
- Each module: dry-run PENDING packet, `--live` refused with exit 3, no secret or PII in fixtures.
- Secret scan on every changed file before commit.

## 8. Fix log

- Final gap closure (on `e25319f`): Telegram digest Acknowledge button resets the 48-hour D10 clock (not a resume). Shared UTR matcher used by both reconcilers. Monthly CA review pack with manifest, SHA-256 and checklist, refusing any ca_verified true source. Amazon SP-API dry-run adapter with cross-run idempotency, live refused (exit 3). Holiday-mode payloads staged on pause, live and apply refused. Test file `test_final_gap_closure.py` (28 tests). Also corrected a pause test from the previous round that assumed nothing was staged while paused.

- Cross-run ingest dedupe (on `234a460`): `channel_ingest.staged_keys()` is the single implementation, used by Meesho, Flipkart, webstore and Amazon (`sync_amazon_spapi.py` now calls it). Re-uploading the same export stages nothing new; overlapping files stage only the new orders; REJECTED proposals do not block. Tests in `test_crossrun_dedupe.py` (6 tests). Verifier gained a Meesho and Flipkart double-run check.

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
