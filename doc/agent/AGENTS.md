# AGENTS.md — Coding Agent Rules

| Field | Value |
| :--- | :--- |
| Status | Draft v1 |
| Date | 2026-12-18 |
| Audience | Any AI coding agent (Claude Code or otherwise) working in this repository or on the VPS |
| Depends on | `PRD.md`, `DESIGN.md`, `ARCHITECTURE.md`, `DATABASE.md`, `API.md`, `CLAUDE.md`, `context.md` |

---

## 0. Precedence

When rules conflict, follow this order:

1. Safety and money rules in `CLAUDE.md` §2 (dry-run, approval gate, margin floor, deal lock)
2. Statutory and tax rules in `CLAUDE.md` §3
3. `context.md` parameters
4. This file
5. The other documents in `doc/agent/`

If two sources conflict and the conflict affects money, tax, pricing or filings, **stop and ask** (see §12). Do not pick one silently.

## 1. Before You Change Anything

1. Read `CLAUDE.md`, `context.md`, and the document that governs the task (for example `API.md` for an integration).
2. Inspect the existing code and any `SKILL.md` that covers the workflow. Do not assume a file is unused.
3. Search for an existing pattern, helper or component before writing a new one.
4. Confirm the scope of the task. If the task names a feature, implement that feature only.
5. For anything that touches a live system, state the plan first: what changes, where, and how it is reversed.

## 2. Scope Discipline

- Make the smallest change that completes the task.
- Do not refactor, rename or reformat code outside the task.
- Do not add a feature that is not in `PRD.md` MVP (or the current phase of the plan).
- Do not change a rule in `CLAUDE.md`, `context.md` or these documents without the owner's approval. Propose the change in a pull request description.
- Do not edit ERPNext core apps. Customise through custom fields, custom DocTypes, fixtures, patches and the custom app.

## 3. Safety Rules (Non-Negotiable)

These come from `CLAUDE.md` §2 and are repeated here so they are not missed.

- **Dry-run first.** Any script that changes prices, stock, listings, coupons, POs, accounting entries or bank batches runs in `--dry-run` first and writes a diff to `data/staging_approvals/`.
- **Approval gate.** Auto-staged changes (±2% price adjustments, POs under ₹15,000) create `PENDING` records only (D8, resolved). A live write requires an `APPROVED` record in `AI Proposed Changes`. There are no exceptions for "small" changes.
- **Deal locks.** Never change the selling price or add a stackable discount to an Item where `custom_campaign_deal_lock = 1`.
- **Margin floor.** Reject any change that takes net contribution margin below `custom_min_margin_pct`. Check at proposal time and again at apply time.
- **Filed periods.** Never modify, cancel or backdate a document in a filed GST period or a closed accounting month.
- **Separation of duties.** The agent that proposes a change must not approve it.
- **Staging guard.** When `APP_ENV=staging`, external write calls fail closed.

## 4. Secrets & Data Handling

- Never commit secrets, tokens, keys, passwords or `.env` files. Check before every commit.
- Never print secrets in logs, terminal output, error messages or pull-request descriptions.
- Never paste real customer data, bank numbers, PAN, GSTIN or phone numbers into prompts, tests, fixtures or documentation. Use fake values such as `27AAAAA0000A1Z5`.
- Test fixtures are anonymised. Redact before adding a sample file.
- Use environment variables for every credential. Names are listed in `API.md` §9.
- If a secret is exposed, stop, do not repeat it, and tell the owner so it can be rotated.

## 5. Code Quality & Naming

### 5.1 Python (scripts and Frappe apps)

- Python 3.11+ for Frappe apps; 3.12 for standalone scripts.
- Format with `ruff format`; lint with `ruff check`; type-check with `mypy` in strict mode for new modules.
- Type hints on all public functions. No `Any` without a comment explaining why.
- Names: `snake_case` for functions and variables, `PascalCase` for classes, `UPPER_CASE` for constants.
- Money values use `decimal.Decimal`, never `float`.
- Dates use timezone-aware datetimes. Store UTC; present IST.
- Functions do one thing. Keep functions under about 40 lines where practical.
- No bare `except:`. Catch specific exceptions and log them with a run ID.

### 5.2 Frappe / ERPNext

- Business logic belongs in server-side controller hooks or service modules, not in client JavaScript alone.
- Use `frappe.throw` with a clear message for validation failures.
- Use `frappe.db` parameterised queries. Never build SQL from strings.
- Permission checks use `frappe.has_permission` before any action that changes data.
- Custom fields and DocTypes are created through fixtures, not by hand in production.

### 5.3 JavaScript (only if a Frappe form or the webstore needs it)

- Keep client code small. Do not hold secrets or business rules that must be enforced.
- Follow `DESIGN.md` tokens and components; do not write new colour or spacing values inline.

## 6. Project & Folder Structure

- Follow the structure in `ARCHITECTURE.md` §12.
- Scripts go in `scripts/`. Skills go in `skills/<name>/SKILL.md`. Documents go in `doc/agent/`.
- Keep one responsibility per script. Shared logic goes in a library module, not copy-pasted.
- Do not create new top-level folders without approval.

## 7. Component & Pattern Reuse

- Reuse the shared HTTP client wrapper for every external provider (`API.md` §4). Do not write a new one per script.
- Reuse the `AI Proposed Changes` creator for every proposed write.
- Reuse `ai_cost_governor.py` for every model call.
- Reuse `DESIGN.md` components (`StatusPill`, `ApprovalCard`, `DeadlineBadge`, and others) for every screen.
- Reuse the margin calculator in `margin_simulator.py`. Never re-implement fee maths in another file.

## 8. Dependencies

- Add a dependency only if the existing stack cannot do the job. Justify it in the pull request.
- Pin versions in `requirements.txt` or the lock file.
- Check the licence and the maintenance status before adding.
- Do not add a database, queue, frontend framework or infrastructure component that is not in `ARCHITECTURE.md`.

## 9. Testing

- Every new function that does maths (margin, fees, TDS, TCS, DP, MSME priority) has unit tests, including edge cases: zero, negative, rounding at the paisa level, and threshold boundaries (for example, ₹49,999 vs ₹50,000 for e-way bills).
- Every webhook has tests for: valid signature, invalid signature, replay, and duplicate event.
- Every importer has a test with a sanitised sample file and a test with a malformed file.
- Do not modify production behaviour to make a test pass. If a test fails, find out why.
- Do not delete or skip a failing test without owner approval.
- Run the full test suite before each commit. Report the results in the pull request.

## 10. Documentation

- Update the relevant document in `doc/agent/` when behaviour changes. A code change that contradicts a document is incomplete.
- Document every new environment variable in `API.md` §9.
- Document every new custom field or DocType in `DATABASE.md`.
- Keep comments short and explain *why*, not *what*. Cite the clause for any statutory rule, for example `# CGST s.52 — TCS 0.5%`.
- Do not write comments that repeat the code.

## 11. Git & Change Discipline

- **Branches:** `feature/<short-name>`, `fix/<short-name>`, `docs/<short-name>`.
- **Commits:** small and focused. Message format: `<area>: <imperative summary>`, for example `margin: reject coupons below floor`.
- **Pull requests:** one concern per PR. Describe what changed, why, how it was tested, and what the owner must review (for example, a dry-run diff).
- **Merge to `main`:** only after tests pass and the owner has reviewed. The owner may authorise a direct push for documentation-only changes.
- **Never** force-push to `main`. Never rewrite published history.
- **Never** commit generated data files (`data/imports/`, `data/staging_approvals/`, `usage_log.json`).

## 12. When to Stop and Ask

Stop, explain, and ask the owner before continuing if:

- A requirement is ambiguous in a way that changes money, tax, pricing or filings.
- Two governing documents conflict (see §0).
- The task would write to a live system without an approval record.
- A change would touch a filed period, a closed period or a deal-locked item.
- A decision marked in `PRD.md` §12 is needed and not yet made.
- A new external service, credential or dependency is needed.
- A test fails in a way you cannot explain.
- You are asked to skip a safety rule, even temporarily.

Ask one clear question with the options you see. Do not ask multiple open questions at once.

## 13. Reporting

When a task finishes, report in this order:

1. **What changed:** files and behaviour, in plain words
2. **How it was verified:** tests run, dry-run diffs produced, manual checks
3. **What was not done:** scope left out and why
4. **What needs approval:** decisions, live steps, credentials
5. **Risks:** anything the owner should watch after release

Keep the report short. Do not restate the whole plan.

## 14. Prohibited Actions

- Pushing or applying price, coupon, PO, listing or AP-batch changes without `APPROVED`
- Generating or submitting a GST return, TDS challan or bank DP statement without the owner's OTP or upload step
- Disabling signature checks, rate limits, permissions or the dry-run default
- Sending a customer message outside an approved WhatsApp template
- Deleting submitted accounting documents
- Using test or staging credentials in production
- Bypassing the approval executor to write directly to ERPNext or a channel API
- Enabling a tool, integration or permission that the task does not need

