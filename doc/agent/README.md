# doc/agent — Build Documents

These documents are the source of truth for building the Opalcom AI operations brain. Draft v3, updated 2026-12-18 to reflect the confirmed decisions in `context.md` §1 and the MVP build in `scripts/` and `skills/`.

## Read Order

| # | File | Purpose | Status |
| :-- | :--- | :--- | :--- |
| 1 | `PRD.md` | What we are building, the six MVP modules, requirements, decisions | Draft v3 — D7, D9 pending |
| 2 | `DESIGN.md` | Visual and UX rules for operator screens and digests | Draft v1 |
| 3 | `ARCHITECTURE.md` | Stack, components, data flow, deployment | Draft v1 |
| 4 | `DATABASE.md` | ERPNext DocTypes, custom fields, constraints | Draft v1 |
| 5 | `API.md` | Internal endpoints, integrations, environment variable names | Draft v1 |
| 6 | `AGENTS.md` | Rules for the coding agent | Draft v1 |
| — | `PROMPT_LIBRARY.md` | Reusable prompts used to generate and run the above | Reference |

## Decision Status (from `PRD.md` §12)

| ID | Topic | Status |
| :-- | :--- | :--- |
| D1 | MVP scope: six modules | **Confirmed** (owner, 2026-12-18) |
| D4 | Flipkart: XLSX fallback for MVP, live API in Phase 2 | **Confirmed** (owner, 2026-12-18) |
| D6 | Anthropic model lineup (5.5 family) | **Resolved** |
| D8 | Approval gate: `PENDING` only | **Resolved** |
| D7 | Legal entity and `[REPLACE_…]` placeholders | Pending owner |
| D9 | CA sign-off on tax rates, due dates, TDS base, 43B(h) scope, retention | Pending CA |
| D2, D3, D5, D10 | Storefront, Meesho method, deploy path, Safe Pause | Open |

## MVP Build (what exists now)

| Path | Purpose |
| :--- | :--- |
| `scripts/common.py` | Shared money parsing, IST time, `PENDING` proposal writer. Live mode raises |
| `scripts/channel_ingest.py` | Shared CSV/XLSX normaliser for marketplace order exports |
| `scripts/sync_meesho_csv.py` | Meesho order import (dry-run, `PENDING`) |
| `scripts/sync_flipkart_csv.py` | Flipkart XLSX/CSV order import (D4 fallback) |
| `scripts/tds_msme_guard.py` | 194C/194J challan schedule and MSME 43B(h) AP ordering |
| `scripts/config/*.json` | Column mappings (provisional) and TDS/MSME rules (CA pending) |
| `scripts/tests/` | Unit tests (`python3 -m unittest discover -s scripts/tests -t scripts/tests`) |
| `skills/tds-payroll-auditor/SKILL.md` | Monthly TDS playbook |
| `skills/ap-payment-batcher/SKILL.md` | Weekly AP batch playbook |
| `skills/gst-filing-auditor/SKILL.md` | GSTR-1 and GSTR-3B review playbook |

Every script runs dry-run only. Live writes are refused until the approval executor exists.

## Before Going Live

1. Replace provisional column mappings with verified ones (`channel_mappings.json`, `verified: true`).
2. Owner fills `context.md` placeholders (D7).
3. CA signs off the tax parameters (D9) in `scripts/config/tds_msme_rules.json` and the rates in `context.md`.
4. Build the approval executor, then review a full dry-run cycle with the owner before any live step.

## Scope Note

The documents describe the full target design. Components for post-MVP items are marked as such, or listed in `PRD.md` §3.2. Do not build them until the owner moves them into scope.

## Governing Order

If documents conflict, the order in `AGENTS.md` §0 applies. The safety and money rules in `CLAUDE.md` §2 and §3 take precedence over everything in `doc/agent/`.

## Changing These Documents

- Edit the relevant file on a `docs/<name>` branch and open a pull request.
- Record each resolved decision in `PRD.md` §12 with the date and the answer.
- Keep the statuses in this file current.
