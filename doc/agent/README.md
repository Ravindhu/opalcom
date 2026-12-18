# doc/agent — Build Documents

These documents are the source of truth for building the Opalcom AI operations brain. Draft v2, updated 2026-12-18 to reflect the revised `context.md` (§1 Build Gate) and `CLAUDE.md`.

## Read Order

| # | File | Purpose | Status |
| :-- | :--- | :--- | :--- |
| 1 | `PRD.md` | What we are building, the five MVP modules, requirements, decisions | Draft v2 — D1, D4, D7, D9 pending |
| 2 | `DESIGN.md` | Visual and UX rules for operator screens and digests | Draft v1 |
| 3 | `ARCHITECTURE.md` | Stack, components, data flow, deployment | Draft v1 |
| 4 | `DATABASE.md` | ERPNext DocTypes, custom fields, constraints | Draft v1 |
| 5 | `API.md` | Internal endpoints, integrations, environment variable names | Draft v1 |
| 6 | `AGENTS.md` | Rules for the coding agent | Draft v1 |
| — | `PROMPT_LIBRARY.md` | Reusable prompts used to generate and run the above | Reference |

## Decision Status (from `PRD.md` §12)

| ID | Topic | Status |
| :-- | :--- | :--- |
| D1 | MVP scope (five modules) | Pending owner confirmation |
| D4 | Flipkart API vs XLSX fallback | Pending owner |
| D6 | Anthropic model lineup | **Resolved** — 5.5 family |
| D7 | Legal entity and `[REPLACE_…]` placeholders | Pending owner |
| D8 | Approval gate for auto-staged changes | **Resolved** — `PENDING` only |
| D9 | CA sign-off on tax rates and retention | Pending CA |
| D2, D3, D5, D10 | Storefront, Meesho method, deploy path, Safe Pause | Open |

## Before Building Anything

1. Owner confirms D1 (the five modules) and decides whether 194C/194J TDS and MSME 43B(h) move into MVP. Both have compliance deadlines; see `PRD.md` §3.2.
2. Owner chooses D4 and fills the remaining placeholders in `context.md` (D7).
3. Build Phase 1 foundations only until D1 is confirmed (`Opalcom-implementation-plan-v12.md` §4, Phase 1).

## Scope Note

Documents describe the full target design. Components, jobs and endpoints for post-MVP items are marked as such, or are listed in `PRD.md` §3.2. Do not build them before D1 is confirmed.

## Governing Order

If documents conflict, the order in `AGENTS.md` §0 applies. The safety and money rules in `CLAUDE.md` §2 and §3 take precedence over everything in `doc/agent/`.

## Changing These Documents

- Edit the relevant file on a `docs/<name>` branch and open a pull request.
- Record each resolved decision in `PRD.md` §12 with the date and the answer.
- Keep the statuses in this file current.
