# ARCHITECTURE.md — Opalcom AI Operations Brain

| Field | Value |
| :--- | :--- |
| Status | Draft v1 |
| Date | 2026-12-18 |
| Source of truth for | Stack, components, data flow, folder layout, security boundaries, deployment |
| Depends on | `PRD.md`, `DESIGN.md` |

---

## 1. Architecture Principles

1. **One system of record.** ERPNext holds all business data. Scripts and AI skills read from it and propose changes into it. They do not keep a parallel database.
2. **Propose, then apply.** AI and scripts write *proposals*. A separate, small executor applies only approved proposals.
3. **Dry-run by default.** Every write-capable script runs with `--dry-run` unless told otherwise.
4. **Boring and self-hosted.** Use Frappe's own job queues, MariaDB, and Redis. Add no new infrastructure to reach MVP.
5. **Idempotent integrations.** Every import and webhook is keyed on the channel's own ID so replays do not duplicate.

## 2. Tech Stack

| Layer | Choice | Reason |
| :--- | :--- | :--- |
| ERP | ERPNext v15 + Frappe India Compliance | Already chosen; provides GST, e-way bill, GSTR and accounting out of the box |
| Runtime | Python 3.11+ (Frappe), Python 3.12 for scripts | Frappe's native language; scripts use the same language for shared libraries |
| Database | MariaDB (Frappe default) | Required by Frappe |
| Cache & queues | Redis; Frappe workers on `short`, `default` and `long` queues | Frappe's built-in job model |
| App server | Gunicorn behind Nginx | Frappe standard |
| Edge | Cloudflare Pro (CDN, WAF, bot protection) | Caches MinIO media; blocks abuse |
| Object storage | MinIO (S3 API) | Self-hosted; holds SKU images, return evidence, compliance vault |
| Support desk | Chatwoot | Self-hosted; channel inbox for WhatsApp and email |
| Monitoring | Uptime Kuma | Self-hosted; pings and alerts |
| Backups | `bench backup` + `rclone` to Backblaze B2 or S3 | Encrypted, off-site |
| AI | Claude Code CLI with `CLAUDE.md` and `SKILL.md` playbooks; Anthropic API via `ai_cost_governor.py` | `claude-haiku-5-5` for routine parsing and digests; `claude-sonnet-5-5` for standard operations; `claude-opus-5-5` for deep tax, CFO and legal audit (`context.md` §5, D6 resolved) |
| Alerts & digest | Telegram Bot (primary); WhatsApp Business API (COD and customer messages) | Telegram is free and reliable for the owner digest |
| Language for custom code | Python for scripts and Frappe apps | One language across the stack |

**Not used in MVP:** Kubernetes, microservices, a message broker beyond Redis, a separate analytics warehouse, a custom frontend framework for desk screens.

## 3. Deployment Topology

```
                        Cloudflare Pro (CDN · WAF)
                                   │
          ┌────────────────────────┼─────────────────────────┐
          │                        │                         │
   erp.<domain>            media.<domain>            support.<domain>
          │                        │                         │
┌─────────▼──────────────────────────────────────────────────▼──────────┐
│ Ubuntu 24.04 VPS · Mumbai · 12–16 vCPU · 24–32 GB RAM · 240 GB NVMe   │
│                                                                       │
│  Nginx ──► Gunicorn (prod site) ──► MariaDB                           │
│        └─► Gunicorn (staging site) ─┘      ▲                          │
│                                            │                          │
│  Frappe workers (short/default/long) ──────┤  Redis                   │
│  Scheduler (cron jobs for daily/weekly)    │                          │
│                                                                       │
│  MinIO · Chatwoot · Uptime Kuma                                       │
│  /opt/ecommerce-brain/  (scripts, skills, data queue)                 │
└───────────────────────────────────────────────────────────────────────┘
          │                        │                         │
   Off-site backups (rclone) → Backblaze B2 / S3
```

**Environments**

- **Production:** `erp.<domain>` — live data, live channel APIs.
- **Staging:** `staging.<domain>` — same schema, synthetic or anonymised data, sandbox channel credentials where available. Every migration and new script runs here first.
- Both sites share the VPS for MVP (D5 asks whether to split them onto separate VPSs later).

## 4. Components

| Component | Responsibility | Runs as |
| :--- | :--- | :--- |
| ERPNext (prod, staging) | Accounting, inventory, GST, approvals, UI | Frappe sites |
| `ai_cost_governor.py` | Chooses model, tracks spend, enforces daily cap | Python module; called by every AI job |
| Import scripts (`sync_flipkart_csv.py`, `sync_meesho_csv.py`; shared `channel_ingest.py`) | Validate marketplace exports and write `ORDER_IMPORT` PENDING proposals | Run on demand, or by scheduled job; dry-run only in MVP |
| Live Flipkart API sync (`sync_flipkart.py`), Amazon SP-API job | Pull orders, settlements and fees directly | Phase 2 (Flipkart, D4); Amazon per PRD §3.1 |
| TDS and MSME guard (`tds_msme_guard.py`) | Monthly 194C/194J challan schedule and MSME 43B(h) AP ordering; writes `TDS_CHALLAN` and `AP_BATCH` PENDING proposals | Run weekly and before the 3rd; dry-run only in MVP |
| `courier_webhook.py`, `retention_qr_webhook.py`, COD webhook handler | Receive external events, verify signature, write to ERPNext via approval rules | Frappe whitelisted endpoints |
| `wave_picker.py`, `cycle_count_generator.py`, `image_formatter.py` | Warehouse and catalog preparation | Scripts; output in `data/staging_approvals/` |
| `margin_simulator.py` | Fee, slab, RTO and coupon simulation | Library + CLI |
| Skills (`skills/*/SKILL.md`) | Playbooks the Claude Code agent follows | Read by Claude Code |
| **Approval executor** (`apply_approved.py`, to be built) | Applies only records with `APPROVED`; writes audit log | Single entry point for live writes |
| `backup_and_digest.py` | Backup job and 8 AM digest | Scheduled job |

## 5. Data Flow

### 5.1 Ingestion → proposal → approval → apply

```
Channel (Amazon / Flipkart / Meesho CSV / Webstore / Gateway / Courier)
        │  API pull, webhook, or CSV drop in data/imports/
        ▼
Ingestion script ── validates ──► ERPNext documents (orders, invoices, receipts)
        │                              (idempotent on channel IDs)
        ▼
AI skill / script analyses ERPNext data
        │  writes PROPOSAL only
        ▼
AI Proposed Changes  (status = PENDING)  +  data/staging_approvals/*.json (dry-run diff)
        │
        ▼  Owner approves in ERPNext (or Telegram button → same record)
AI Proposed Changes  (status = APPROVED)
        │
        ▼
apply_approved.py  ── re-validates margin, deal lock, filing lock ──► live API or ERPNext write
        │
        ▼
Status = APPLIED or FAILED · audit log · digest line
```

### 5.2 Rules on this path

- The executor re-checks guardrails at apply time. A proposal approved yesterday must still pass today's margin floor and deal-lock check.
- `FAILED` proposals never retry automatically if they change money or prices. They retry only after a human clears the cause.
- The executor refuses to apply anything whose target period is filed or closed (`CLAUDE.md` §3A.3).

### 5.3 Daily timing (IST)

| Time | Job |
| :--- | :--- |
| Every 15 min | Stock sync across channels; order intake if no webhook |
| 08:00 | Digest; daily OD sweep calculation; AI spend check |
| 13:00 | Second dispatch check; claim deadline alerts |
| 14:00 / 16:00 / 17:00 | Courier cutoffs (Amazon / Flipkart / Own store and Meesho) |
| 23:30 | Daily backup run and usage log close-out |

Monthly and weekly timings follow `Opalcom-implementation-plan-v12.md` §5 and are not repeated here.

## 6. Database Interaction

- All business reads and writes go through ERPNext: the REST API for external callers, and the Frappe Python API for code running inside the bench.
- **No direct SQL writes** to ERPNext tables from scripts. Read-only SQL is allowed for heavy reports, through a read-only DB user.
- Custom fields and custom DocTypes are created through fixtures or patches, never by editing core apps.
- Schema details are in `DATABASE.md`.

## 7. Authentication & Authorization

| Actor | Method | Scope |
| :--- | :--- | :--- |
| Owner | ERPNext login + 2FA | System Manager |
| Staff | ERPNext login | Restricted roles (see `PRD.md` §2) |
| CA | ERPNext login | Read-only on compliance and accounting |
| AI Operator / scripts | ERPNext API key and secret for a dedicated integration user | Least privilege. Cannot approve its own proposals |
| Webhooks | Per-provider signature (HMAC or documented scheme) checked before any write | Rejected if signature fails |
| Channel APIs | OAuth or provider-issued credentials, stored outside the repo | Scoped to the seller account |

**Separation of duties:** the user that creates an `AI Proposed Changes` record cannot be the user that approves it. The executor checks this.

## 8. API Architecture

- Frappe REST API for CRUD on ERPNext documents.
- Whitelisted Frappe methods for webhooks and bespoke actions.
- All external calls go through one HTTP client wrapper per provider with timeouts, rate-limit handling and retries (detail in `API.md`).
- No endpoint is exposed to the browser that performs an external write directly.

## 9. Error Handling

| Failure | Handling |
| :--- | :--- |
| Transient network or 5xx | Retry with exponential backoff, max 3, jittered |
| Rate limit (429) | Honour `Retry-After`; queue the job |
| Validation error | Record in `ExceptionList`; do not retry |
| Duplicate event | Detected by channel ID; no-op and logged |
| Partial batch failure | Process valid rows; mark run `PARTIAL`; list exceptions |
| Unknown error during apply | Mark `FAILED`; stop; alert owner; do not retry |
| Daily AI cap reached | Halt non-critical AI jobs; digest reports it |

All errors include a run ID. Logs never contain secrets, full bank account numbers, PAN, card numbers or raw customer phone numbers.

## 10. Security Boundaries

| Boundary | Control |
| :--- | :--- |
| Internet → VPS | Cloudflare WAF; only 80/443 open; SSH key-only, non-root |
| Admin UI | ERPNext 2FA; optional IP allowlist for admin paths (decision D5-related, optional) |
| Secrets | Environment file outside repo, mode `600`, owned by the service user; rotated on staff change |
| Repo | No secrets committed; secret scanning enabled on the GitHub repo |
| Client → server | Client input treated as untrusted; authorization enforced server-side |
| LLM → data | Models receive only the fields needed for the task; no bank, PAN or card numbers |
| Staff → data | RBAC in ERPNext; packers cannot see prices or margins |
| Backups | Encrypted at rest (rclone crypt); restore tested monthly |

## 11. Configuration

- `context.md` holds business parameters (margin floors, caps, GSTINs, cutoffs). Scripts read these at start-up.
- Environment variables hold secrets and endpoints. Names are listed in `API.md` §9.
- Rate cards are versioned JSON under `data/rate_cards/` with an effective-from date. Old versions are kept.
- Feature flags are set in ERPNext Single DocType `Opalcom Settings` (proposed), not in code.

## 12. Repository & Folder Structure

Source repo (`github.com/Ravindhu/opalcom`):

```
opalcom/
├── CLAUDE.md                     # Operating rules and guardrails (read every session)
├── context.md                    # Business parameters (fill placeholders before go-live)
├── Opalcom-implementation-plan-v12.md
├── README.md
└── doc/
    └── agent/                    # Source-of-truth docs for the build (this folder)
        ├── README.md
        ├── PRD.md
        ├── DESIGN.md
        ├── ARCHITECTURE.md
        ├── DATABASE.md
        ├── API.md
        ├── AGENTS.md
        └── PROMPT_LIBRARY.md
```

Deployed workspace on the VPS (`/opt/ecommerce-brain/`) — matches `CLAUDE.md` §4 and the plan:

```
/opt/ecommerce-brain/
├── CLAUDE.md, context.md          # copied or git-pulled from the repo
├── skills/<name>/SKILL.md         # 22 playbooks; see plan §3
├── scripts/                       # Python scripts; see plan §3
└── data/
    ├── rate_cards/                # versioned fee JSON
    ├── imports/                   # drop folder for CSVs and bank files
    ├── staging_approvals/         # dry-run diffs and approval queue
    └── usage_log.json             # daily AI spend
```

**Decision D5:** the repo is the source; the VPS pulls from `main` after review. Data folders are never committed.

## 13. Testing Approach

| Level | Tool | What |
| :--- | :--- | :--- |
| Unit | pytest | Margin calculator, fee slabs, TDS and TCS maths, UTR matcher, MSME priority sort |
| Fixture | pytest with recorded sample files (sanitised) | Meesho CSV, Flipkart settlement, courier bill parsing |
| Integration | ERPNext test site on staging | Doctype validation, custom fields, approval state machine |
| Contract | Recorded provider responses; mocked HTTP | Channel API wrappers |
| Dry-run review | Diff files in `staging_approvals/` | Owner or CA reviews before first live run of any script |
| Regression | Re-run dry-run on last month's data | Before any change to a rate card or tax rule |

Tests use no live credentials. Test data is anonymised.

## 14. Deployment

1. Branch from `main`; open a pull request (see `AGENTS.md` §11).
2. CI runs lint, type-check and unit tests.
3. Merge to `main`.
4. On staging: `git pull`, run migrations (`bench migrate`), run smoke tests.
5. Owner reviews staging diff output.
6. Take a backup of production (`bench backup --with-files`) and confirm it is uploaded.
7. On production: `git pull`, `bench migrate`, restart workers.
8. Run health checks (Uptime Kuma monitors green; a test digest arrives).

Rollback: restore the previous git tag and the pre-migration backup. Migrations that drop or rename fields are not allowed in MVP.

## 15. Observability

- **Uptime Kuma:** HTTP checks on ERP, media, support, and the AI job heartbeat.
- **Logs:** Frappe logs plus structured JSON logs from scripts, rotated daily. Retention 30 days on the VPS; longer copies in the backup bucket.
- **Business alerts:** failed syncs, stale data (no order sync for 60 minutes), backup failure, AI cap at 85%.
- **Usage:** `usage_log.json` and an `AI Run Log` DocType.

## 16. Capacity Targets (MVP)

| Metric | Target |
| :--- | :--- |
| Orders per day | 150 peak |
| Items | 30 active; under 200 total including retired |
| Concurrent staff | 4 |
| Storage | Under 100 GB in year one (media + DB) |
| Database size | Under 10 GB in year one |

These are sized for the 240 GB VPS disk with headroom. Revisit when orders exceed 300/day.

## 17. MVP vs Future

| Topic | MVP | Future |
| :--- | :--- | :--- |
| Storefront | ERPNext Webshop | Next.js (D2) |
| Hosting | Single VPS | Split prod and staging; managed DB backups |
| Queue | Frappe workers + Redis | Dedicated queue service only if load demands it |
| AI | Claude Code + API | Scheduled agents on managed infrastructure |
| Analytics | ERPNext reports + dashboards | Warehouse, if reporting outgrows ERPNext |

