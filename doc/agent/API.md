# API.md — Opalcom Internal & External Interfaces

| Field | Value |
| :--- | :--- |
| Status | Draft v1 |
| Date | 2026-12-18 |
| Source of truth for | Internal endpoints, webhook handling, external integrations, conventions, rate limits, environment variable names |
| Depends on | `PRD.md`, `ARCHITECTURE.md`, `DATABASE.md` |

---

## 1. Principles

1. **Only what is needed.** Endpoints exist only for a defined journey in `PRD.md` §4.
2. **Server-side authorisation.** Every endpoint checks the caller's role and document permissions. The client is never trusted.
3. **Secrets stay server-side.** No API key, secret or token is sent to a browser or written to a log.
4. **Idempotent by key.** Writes that can repeat carry the channel's own ID as the key.
5. **Fail safe.** A failed external call never leaves a half-written accounting record.

## 2. Internal Conventions

### 2.1 Request & response format

- JSON for all request and response bodies (`Content-Type: application/json`), except CSV uploads.
- Dates: ISO 8601 with offset, for example `2026-12-18T15:02:00+05:30`. Stored in UTC by ERPNext; displayed in IST.
- Money: decimal strings in JSON (`"1250.00"`), never floats. Currency is always INR unless a field says otherwise.
- IDs: ERPNext `name` values; channel IDs are kept as strings (never coerced to integers).

### 2.2 Success envelope

ERPNext's standard envelope is used as-is:

```json
{ "data": { ... } }
```

### 2.3 Error envelope

```json
{
  "error": {
    "code": "VALIDATION_FAILED",
    "message": "Udyam number is required for Micro suppliers.",
    "run_id": "RUN-20261218-0815-0042",
    "field": "custom_udyam_no"
  }
}
```

| HTTP | Code | Meaning |
| :--- | :--- | :--- |
| 400 | `VALIDATION_FAILED` | Input invalid; `field` names the problem |
| 401 | `UNAUTHENTICATED` | Missing or invalid credentials |
| 403 | `FORBIDDEN` | Authenticated but not allowed |
| 404 | `NOT_FOUND` | Document does not exist or is not visible to the caller |
| 409 | `DUPLICATE` | Idempotency key already processed; response includes the existing record |
| 409 | `CONFLICT_FILED_PERIOD` | Write blocked because the period is filed or closed |
| 422 | `GUARDRAIL_BLOCKED` | Margin floor, deal lock or approval rule blocked the action |
| 429 | `RATE_LIMITED` | Back off per `Retry-After` |
| 503 | `UPSTREAM_UNAVAILABLE` | External provider down; safe to retry later |

Errors never include stack traces, secrets or personal data.

### 2.4 Pagination & filtering

- ERPNext list endpoints: `limit_start` (default 0) and `limit_page_length` (default 20, maximum 100).
- Filters as JSON in the `filters` parameter, for example `filters=[["status","=","PENDING"]]`.
- Sorting via `order_by`, for example `modified desc`.

## 3. Internal Endpoints

Base path: `https://erp.<domain>/api`

### 3.1 Standard ERPNext resource API

Used by scripts and by the Claude Code agent through its integration user. Permissions apply as normal.

| Method | Path | Purpose | Caller |
| :--- | :--- | :--- | :--- |
| GET | `/resource/Item` | Read SKUs | Scripts, CA (read) |
| GET | `/resource/AI Proposed Changes` | List proposals | Scripts, owner |
| POST | `/resource/AI Proposed Changes` | Create proposal | AI integration user only |
| PUT | `/resource/AI Proposed Changes/<name>` | Edit a `PENDING` proposal | AI integration user only |
| GET | `/resource/Channel Order Map` | Check idempotency before import | Ingestion scripts |
| POST | `/resource/Claim` | Create a claim draft | AI integration user |

**Restriction:** the AI integration user cannot set `status` to `APPROVED`, `APPLIED` or `REJECTED`. Only the owner (approval UI) and `apply_approved.py` (running as the executor user) can.

### 3.2 Approval actions

| Method | Path | Purpose | Caller |
| :--- | :--- | :--- | :--- |
| POST | `/method/opalcom.api.approvals.approve` | Approve one proposal | Owner (ERPNext UI or Telegram button) |
| POST | `/method/opalcom.api.approvals.reject` | Reject with reason | Owner |
| POST | `/method/opalcom.api.approvals.apply_batch` | Run executor for approved items | Scheduler (executor user) |

Telegram approval buttons call `approve` with the owner's signed session token. The bot never holds ERPNext admin credentials.

### 3.3 Webhooks (inbound)

Every webhook endpoint:

1. Reads the raw body.
2. Verifies the provider signature before parsing.
3. Rejects requests older than the provider's replay window.
4. Records the event ID in a received-events table; duplicates return `200` without action.
5. Returns `200` quickly; heavy work is queued to the `short` worker queue.

| Method | Path | Provider | Purpose | Verification |
| :--- | :--- | :--- | :--- | :--- |
| POST | `/method/opalcom.webhooks.payment` | Razorpay / Cashfree | Payment and settlement events | Provider's documented signature scheme (HMAC over raw body with webhook secret) |
| POST | `/method/opalcom.webhooks.courier` | Shiprocket / Delhivery | AWB status, NDR, RTO updates | Provider's documented scheme; if none, IP allowlist plus shared token in header |
| POST | `/method/opalcom.webhooks.whatsapp` | WhatsApp Business API | Delivery receipts and COD confirmation replies | Meta's `X-Hub-Signature-256` HMAC check |
| POST | `/method/opalcom.webhooks.qr_warranty` | Own package-insert QR landing | Warranty registration (post-MVP) | Signed short-lived token in the QR URL |

Confirm each provider's exact verification scheme against its current documentation before implementing; do not rely on this table alone.

### 3.4 Scheduled jobs (internal)

Not HTTP endpoints. Triggered by the Frappe scheduler or cron. Listed here so the schedule is visible.

| Job | Schedule (IST) | Writes |
| :--- | :--- | :--- |
| `sync_stock` | Every 15 min | Pushes stock counts to channels (after approval-policy check) |
| `sync_orders_fallback` | Every 15 min | Pulls orders where webhooks are not available |
| `daily_digest` | 08:00 | Telegram/WhatsApp message; no ERP writes |
| `od_sweep_advice` | 08:00 | `AI Proposed Changes` (AP or sweep advice) |
| `claim_deadline_check` | 13:00 and 20:00 | Digest lines only |
| `backup` | 23:30 | Off-site upload |

## 4. External Integrations

For each integration: purpose, authentication, operations used, and failure handling. Use the provider's current documentation for exact field names and quotas.

### 4.1 Amazon India — SP-API

- **Purpose:** orders, inventory, fees, settlement reports, FBA transfers, listing status, Brand Registry signals.
- **Auth:** Login with Amazon (LWA) refresh token plus AWS credentials for signing; role assumption as configured for the seller account.
- **Operations:** `getOrders`, `getInventorySummaries`, `createReport` / `getReport` (settlement and fee reports), `getListingsItem` (read only in MVP).
- **Brand Registry filing:** checklist and dry-run staging only (`scripts/brand_registry_filing.py`). It checks `scripts/config/brand_profile.json` for placeholders and `data/compliance_vault/` for required documents, then stages a PENDING summary. Live submission runs only through the executor (`execute_approved.py --live`, dual gate, APPROVED record). It sends the filing summary (brand, marketplaces, document keys and file names), never document contents. It refuses until `scripts/config/brand_registry_endpoint.json` is verified by the owner and `BRAND_REGISTRY_TOKEN` is set in `.env`; until then the record stays APPROVED. `brand_profile.json` must also be `verified: true`.
- **Writes:** listing and price updates only via executor after approval. Listing writes are post-MVP.
- **Rate limits:** per-operation token buckets; honour response headers; back off on 429.
- **Failure:** retry idempotent reads with backoff; report-based pulls are retried by creating a new report if the previous one fails.

### 4.2 Flipkart — Seller API

- **Purpose:** orders, shipments, settlement and fee data, FBF inventory (where the seller API allows).
- **Auth:** application ID and secret, access token refreshed per Flipkart's documentation.
- **Operations:** order list and details, shipment updates, settlement report pulls.
- **Rate limits:** per-endpoint; honour `429`.
- **Decision D4 (resolved):** MVP uses the XLSX/CSV fallback (`scripts/sync_flipkart_csv.py`, §4.2a). The live Seller API is deferred to Phase 2 and is built only after the seller account's API access is confirmed.

### 4.2a Flipkart — XLSX/CSV import (MVP)

- **Purpose:** orders and settlement data from the Flipkart Seller Hub export.
- **Method:** the owner exports the order file and drops it in `data/imports/flipkart/`. `sync_flipkart_csv.py` validates the columns, normalises the rows and writes an `ORDER_IMPORT` `PENDING` proposal.
- **Mapping:** `scripts/config/channel_mappings.json` → `flipkart`. Provisional until verified against a real export (`verified: false`).
- **Idempotency:** `(channel_order_id, sku)`; conflicting duplicates are exceptions.

### 4.3 Meesho — CSV ingestion

- **Purpose:** orders, RTO and settlement data.
- **Method:** manual download from the supplier panel, dropped into `data/imports/meesho/`.
- **Validation:** header check against a stored template; reject the file if a required column is missing; rows keyed on Meesho order ID.
- **Decision D3:** CSV only for MVP.

### 4.4 Shiprocket / Delhivery

- **Purpose:** AWB generation, pickup scheduling, tracking, NDR, RTO, COD remittance sheets.
- **Auth:** provider token, stored server-side.
- **Operations:** create shipment, generate AWB, track, download remittance report.
- **Writes:** AWB creation is automatic after pick-and-scan (it is not a price or accounting change). Any change to money (COD remittance) is a proposal.
- **Failure:** AWB creation is idempotent on the sales order reference; a retry never creates a second AWB.

### 4.5 Razorpay / Cashfree — payment gateway

- **Purpose:** payment capture events, settlements (T+2), refunds, fee breakdown.
- **Auth:** key ID and secret (server-side only); webhook secret for signature verification.
- **Operations:** settlement report download, payment and refund webhooks.
- **Accounting:** gateway fees booked as expense with 18% GST ITC after UTR match. Fee postings are proposals first in MVP.

### 4.6 WhatsApp Business API

- **Purpose:** COD confirmation messages, repeat-order reminders (post-MVP), shipping updates where approved.
- **Auth:** system user access token, stored server-side.
- **Constraint:** only pre-approved message templates may be sent to customers outside the 24-hour service window.
- **COD flow:** template sent → customer replies `YES` / `NO` or taps a button → webhook records `CONFIRMED` or `CANCELLED` on Channel Order Map. No reply by the cutoff → order held (`HELD_COD`).
- **Opt-out:** honour STOP replies immediately and record it.

### 4.7 GST — India Compliance (GSP)

- **Purpose:** GSTR-1 upload, GSTR-2B download, GSTR-3B summary, e-way bill generation.
- **Auth:** GSP credentials configured in India Compliance settings per GSTIN; OTP (EVC) handled by the owner.
- **Operations:** the app's standard functions. Filing is never automatic: the system prepares, the owner submits with OTP.
- **Rate limits:** API credits per the India Compliance tier (see plan §2); the job checks remaining credits before a batch.

### 4.8 NIC E-Way Bill

- **Purpose:** E-Way Bill for interstate FBA/FBF transfers and B2B consignments above threshold.
- **Threshold:** ₹50,000 interstate; ₹1,00,000 intra-state in Tamil Nadu (from `context.md`).
- **Method:** generated through India Compliance; owner reviews before generation in MVP.

### 4.9 Anthropic API

- **Purpose:** AI reasoning for skills and scripts that need it.
- **Auth:** API key in environment; never sent to clients.
- **Routing:** `ai_cost_governor.py` picks the model by task class (routine parsing and digests → `claude-haiku-5-5`; standard operations → `claude-sonnet-5-5`; deep tax, CFO and legal audit → `claude-opus-5-5`) per `CLAUDE.md` §2B.
- **Budget:** checked before each batch; halts at 85% of cap; daily spend logged in `usage_log.json` and `AI Run Log`.
- **Data:** minimised per `DATABASE.md` §7.

### 4.10 Telegram Bot API

- **Purpose:** 08:00 digest and approval buttons.
- **Auth:** bot token; chat ID allowlist (owner only).
- **Rule:** the bot sends summaries and links. It does not approve by default unless the button callback passes owner session verification.

### 4.11 MinIO (S3 API)

- **Purpose:** SKU media, return evidence, compliance vault.
- **Auth:** access key and secret scoped to specific buckets.
- **Access:** private buckets; signed URLs with 15-minute expiry for viewing evidence; `sku-media` is public through Cloudflare cache.

### 4.12 Backblaze B2 / AWS S3 (backups)

- **Purpose:** encrypted off-site backups.
- **Auth:** application key scoped to the backup bucket only; no delete permission for the backup user where the provider allows it.

### 4.13 Chatwoot

- **Purpose:** support inbox and reply drafts.
- **Auth:** API access token for the support integration user.
- **Rule:** AI drafts replies; a human sends. Auto-send is not part of MVP.

### 4.14 Uptime Kuma

- **Purpose:** uptime checks and alert routing.
- **Interface:** inbound HTTP heartbeats from jobs; outbound alerts to Telegram.

## 5. Webhook Verification Details

| Step | Requirement |
| :--- | :--- |
| 1 | Read raw body before JSON parsing |
| 2 | Compare signature using constant-time comparison |
| 3 | Reject if timestamp is outside the provider's window (typically 5 minutes) |
| 4 | Store `event_id`; second delivery returns `200` without side effects |
| 5 | Log event type, event ID and outcome. Do not log the body if it contains customer data |

## 6. Rate Limiting

| Scope | Limit | Enforced by |
| :--- | :--- | :--- |
| Public webhook endpoints | Provider IP allowlist where available; Cloudflare rate rule (for example, 60 requests/minute/IP) | Cloudflare |
| Internal ERPNext API for AI user | 120 requests/minute | Frappe rate limit or Nginx |
| Outbound to each provider | Per provider documentation | Per-provider HTTP client with token bucket |
| Telegram bot | Stay within Telegram's per-chat limits; batch digest messages | Bot wrapper |

## 7. Failure Handling Summary

| Situation | Behaviour |
| :--- | :--- |
| Provider timeout | Timeout 10s for reads, 20s for writes; retry reads only |
| Provider 5xx | Retry up to 3 times with backoff; then mark run `FAILED` and alert |
| Provider 4xx validation | No retry; record exception |
| Partial batch | Continue with valid items; mark `PARTIAL`; list failures |
| Duplicate write risk (for example, AWB or payment) | Check idempotency key first; never resend a write without a key |
| Provider outage > 60 minutes | Owner alert; order intake continues from webhook queue; fallback poll when available |

## 8. Data Privacy in APIs

- Responses to the packer role omit price, margin and supplier fields.
- Logs and digests use order IDs and SKU codes, not names, phones or addresses.
- Evidence URLs are signed and short-lived.
- Customer data is not included in prompts to the AI API (see `DATABASE.md` §7).

## 9. Environment Variables

Names only. Values live in `/etc/ecommerce-brain/.env` (mode `600`), never in the repo. Names are proposals; the coding agent must use these exact names.

| Variable | Used by | Notes |
| :--- | :--- | :--- |
| `ERP_BASE_URL` | All ERP clients | e.g. `https://erp.<domain>`; staging uses a separate value |
| `ERP_API_KEY` | Integration user | Per environment |
| `ERP_API_SECRET` | Integration user | Per environment |
| `AMAZON_SPAPI_LWA_CLIENT_ID` | Amazon client | |
| `AMAZON_SPAPI_LWA_CLIENT_SECRET` | Amazon client | |
| `AMAZON_SPAPI_REFRESH_TOKEN` | Amazon client | |
| `AMAZON_SPAPI_AWS_ACCESS_KEY` | Amazon client | |
| `AMAZON_SPAPI_AWS_SECRET_KEY` | Amazon client | |
| `AMAZON_SPAPI_ROLE_ARN` | Amazon client | |
| `AMAZON_MARKETPLACE_ID` | Amazon client | India marketplace ID |
| `FLIPKART_APP_ID` | Flipkart client | Phase 2 only (D4). Not needed for MVP |
| `FLIPKART_APP_SECRET` | Flipkart client | Phase 2 only (D4). Not needed for MVP |
| `RAZORPAY_KEY_ID` / `RAZORPAY_KEY_SECRET` | Payment client | If Razorpay is chosen |
| `RAZORPAY_WEBHOOK_SECRET` | Webhook verifier | |
| `CASHFREE_CLIENT_ID` / `CASHFREE_CLIENT_SECRET` | Payment client | If Cashfree is chosen |
| `CASHFREE_WEBHOOK_SECRET` | Webhook verifier | |
| `SHIPROCKET_TOKEN` or `DELHIVERY_TOKEN` | Courier client | Whichever is used |
| `COURIER_WEBHOOK_TOKEN` | Courier webhook | Used only if the provider has no signature scheme |
| `WHATSAPP_ACCESS_TOKEN` | WhatsApp client | System user token |
| `WHATSAPP_PHONE_NUMBER_ID` | WhatsApp client | |
| `WHATSAPP_VERIFY_TOKEN` | WhatsApp webhook setup | |
| `WHATSAPP_APP_SECRET` | WhatsApp webhook verifier | |
| `TELEGRAM_BOT_TOKEN` | Digest and approvals | |
| `TELEGRAM_OWNER_CHAT_ID` | Digest allowlist | |
| `ANTHROPIC_API_KEY` | `ai_cost_governor.py` | |
| `AI_DAILY_CAP_INR` | Governor | Set to `150` per `context.md` |
| `MINIO_ENDPOINT` | Media client | |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` | Media client | Bucket-scoped |
| `B2_KEY_ID` / `B2_APPLICATION_KEY` | Backup | Backup bucket only |
| `CHATWOOT_BASE_URL` / `CHATWOOT_API_TOKEN` | Support client | |
| `UPTIME_KUMA_PUSH_URL_<JOB>` | Heartbeats | One per scheduled job |
| `APP_ENV` | All | `staging` or `production`; scripts refuse live writes when `staging` |
| `DRY_RUN_DEFAULT` | All write-capable scripts | Must be `true` unless set explicitly per run |

**Rule:** `APP_ENV=staging` must make all external write calls fail closed, even when `--dry-run` is off.

## 10. Versioning

- Internal API changes that remove or rename fields require a version bump in the endpoint path (`/v2/...`) and a note in this file.
- Additive changes (new optional fields) do not require a version bump.

## 11. Open Items

- Confirm each provider's exact webhook verification scheme (§3.3, §5).
- Verify the Flipkart and Meesho column mappings against real exports, then set `verified: true` (`scripts/config/channel_mappings.json`).
- Confirm WhatsApp template approval timeline with Meta before COD flow go-live.

