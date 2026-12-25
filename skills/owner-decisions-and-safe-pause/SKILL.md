---
name: owner-decisions-and-safe-pause
description: Use to check the promoter's locked decisions (D2, D3, D5, D7, D10), run the D7 identity gate before any live run, or handle a Safe Pause (D10) halt. Covers how to read a pause, how to acknowledge the digest, and how to resume. Read-only except the explicit resume, acknowledge and evaluate commands.
---

# Owner decisions and Safe Pause (D10)

## Locked decisions

Recorded in `scripts/config/owner_decisions.json`. Check them with `python3 scripts/owner_decisions.py --validate`.

- D2 storefront: ERPNext webshop with Frappe payments (Razorpay, COD). Next.js is Post-MVP.
- D3 Meesho: supplier CSV upload via `sync_meesho_csv.py`.
- D5 deployment: one Ubuntu 24.04 VPS. Docker runs ERPNext and MinIO, and the Python .venv runs the engine. The executor timer ships disabled until staging verification.
- D7 identity: policy locked. Real `COMPANY_*` values live only in git-ignored `.env` and `data/company_profile.json`. Values are still pending on the VPS.
- D10 Safe Pause: policy locked as `SAFE_PAUSE_POLICY_V1`.

No company identifier (GSTIN, LUT ARN, AD code, IEC, PAN, company name) goes in this file or in any tracked file.

## D7 gate (before any live run)

`python3 scripts/owner_decisions.py --d7-check` lists the `COMPANY_*` variables that are blank or still a placeholder (`[REPLACE_`, `TODO_`, `CHANGE_ME`, `your_`). It prints names only. Exit 0 means READY, and exit 3 means REFUSED.

Live execution (`execute_approved.py --live`) checks the same gate and refuses. The refusal names the variables and never their values.

## Safe Pause triggers

| Trigger | Fires when |
| :--- | :--- |
| `AI_SPEND_AT_85_PERCENT` | Today's AI spend reaches the halt level (`ai_cost_governor.halt_signal`) |
| `API_FAILURES_3_CONSECUTIVE` | Three full cycles in a row have an API or network error |
| `MARGIN_OR_D9_BREACH` | A breach was queued with `safe_pause.record_breach()`. No step emits one yet, so this trigger is armed but has no data source today |
| `DIGEST_UNACK_48H` | 48 hours pass after the last digest acknowledgement (CLAUDE.md §2C). It is checked only after the first acknowledgement |

Effects:
- `python3 scripts/run_engine.py --mode full-cycle --notify` (operational) records triggers and stops proposals. It still sends a digest that names the pause.
- `--dry-run` only reads the stored pause and honours it. It never records a trigger, so a dry-run cannot change the owner's state.
- `execute_approved.py --live` refuses while paused.

## Commands

- `python3 scripts/safe_pause.py --status`: read-only. Exit 3 while paused.
- `python3 scripts/safe_pause.py --acknowledge --actor-id ID`: records the digest acknowledgement. Needed for the 48-hour trigger.
- `python3 scripts/safe_pause.py --resume --actor-id ID --reason "TEXT (10+ characters)"`: the only way to lift a pause. It clears the triggers and the failure count, and audits the actor.

A resume does not fix the cause. If AI spend is still at or above 85% of the cap, the next operational run pauses again.

## Still open

- O1 and O9 in `doc/agent/IMPLEMENTATION_PLAN.md`: the real D7 values on the VPS, and the promoter's confirmation of the 48-hour trigger.
- Marketplace holiday-mode calls (PRD FR-20) are not built. The guard halts this system's own proposals and executions. It does not change any marketplace's handling-time setting.
