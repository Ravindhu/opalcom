# doc/agent — Build Documents

These documents are the source of truth for building the Opalcom AI operations brain. They were generated on 2026-12-18 from `Opalcom-implementation-plan-v12.md`, `context.md` and `CLAUDE.md`.

## Read Order

| # | File | Purpose | Status |
| :-- | :--- | :--- | :--- |
| 1 | `PRD.md` | What we are building, for whom, and what is in MVP | Draft v1 — decisions D1–D10 open |
| 2 | `DESIGN.md` | Visual and UX rules for operator screens and digests | Draft v1 |
| 3 | `ARCHITECTURE.md` | Stack, components, data flow, deployment | Draft v1 |
| 4 | `DATABASE.md` | ERPNext DocTypes, custom fields, constraints | Draft v1 |
| 5 | `API.md` | Internal endpoints, integrations, environment variable names | Draft v1 |
| 6 | `AGENTS.md` | Rules for the coding agent | Draft v1 |
| — | `PROMPT_LIBRARY.md` | Reusable prompts used to generate and run the above | Reference |

## Before Building Anything

1. Owner reviews `PRD.md` §12 and answers the open decisions (D1–D10).
2. Fill the placeholders in `context.md` (D6, D7).
3. Resolve the conflict in D8 (auto-staging vs approval gate).

Until D1 and D8 are answered, build only Phase 1 foundations (`Opalcom-implementation-plan-v12.md` §4, Phase 1).

## Governing Order

If documents conflict, the order in `AGENTS.md` §0 applies. Safety and money rules in `CLAUDE.md` take precedence.

## Changing These Documents

- Edit the relevant file in a `docs/<name>` branch and open a pull request.
- Keep statuses in the table above current.
- Record each resolved decision in `PRD.md` §12 with the date and the answer.
