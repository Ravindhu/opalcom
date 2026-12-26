"""Safe Pause Mode state (owner decision D10, CLAUDE.md §2C). Local state only: no network, no marketplace or ERP call.

Triggers (state is stored in git-ignored data/safe_pause_state.json)
- AI_SPEND_AT_85_PERCENT: the daily AI spend reached the halt level (ai_cost_governor.halt_signal).
- API_FAILURES_3_CONSECUTIVE: three or more consecutive cycles had an API or network error (run_engine records this).
- MARGIN_OR_D9_BREACH: a critical margin-floor or D9 breach was recorded with record_breach().
- DIGEST_UNACK_48H: no digest acknowledgement for 48 hours (CLAUDE.md §2C). Only checked after the first acknowledgement.

Lifecycle
- evaluate() turns any active trigger into a paused state and audits it. Triggers stay until a resume.
- enforce() raises SafePauseActive while paused. run_engine and execute_approved call it before proposals or live execution.
- resume() needs an actor ID and a reason of at least 10 characters. It clears the triggers and the failure count, and
  records the actor in the audit log. Nothing resumes automatically: daily resets do not clear a pause.

CLI (exit 0 ok, 2 invalid input, 3 refused or paused)
  --status                                  read-only
  --evaluate [--ai-halt]                    apply triggers and report; exit 3 when paused
  --acknowledge --actor-id ID               record a digest acknowledgement
  --resume --actor-id ID --reason TEXT      the only way to lift a pause
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import ApprovalError, append_audit, locked_update_json  # noqa: E402
from common import REPO_ROOT, now_ist  # noqa: E402

EXIT_INVALID, EXIT_REFUSED = 2, 3
STATE_PATH = REPO_ROOT / "data" / "safe_pause_state.json"
OWNER_DECISIONS_PATH = REPO_ROOT / "scripts" / "config" / "owner_decisions.json"
DIGEST_RULE = "D10_48h_digest_trigger"
TRIGGER_AI = "AI_SPEND_AT_85_PERCENT"
TRIGGER_API = "API_FAILURES_3_CONSECUTIVE"
TRIGGER_BREACH = "MARGIN_OR_D9_BREACH"
TRIGGER_UNACK = "DIGEST_UNACK_48H"
TRIGGERS = (TRIGGER_AI, TRIGGER_API, TRIGGER_BREACH, TRIGGER_UNACK)
API_FAILURE_LIMIT = 3
ACK_LIMIT = timedelta(hours=48)
MIN_REASON = 10
MAX_BREACHES = 20
DEFAULT_STATE = {"paused": False, "triggers": [], "consecutive_api_failures": 0, "last_ack_at": None,
                 "pending_breaches": [], "resumed": None, "updated_at": None}


class SafePauseError(ApprovalError):
    """Refused: bad input for a state change."""


class SafePauseActive(SafePauseError):
    """Raised by enforce() while a D10 trigger is active."""

    def __init__(self, reasons: list[str]):
        self.reasons = list(reasons)
        super().__init__("safe pause is active (" + ", ".join(self.reasons) + "); a promoter resume is required (D10)")


def _state_path(path: Path | None) -> Path:
    return path or STATE_PATH


def digest_trigger_enabled(owner_path: Path | None = None) -> bool:
    """The D10 48-hour digest trigger (CLAUDE.md §2C). It stays on unless the owner's confirmations explicitly set its
    value to false. A missing or unreadable owner file leaves the rule on: the safe default for a bus-factor rule."""
    try:
        cfg = json.loads((owner_path or OWNER_DECISIONS_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    entry = (cfg.get("confirmations") or {}).get(DIGEST_RULE) or {}
    return entry.get("value", True) is not False


def _fresh() -> dict:
    return copy.deepcopy(DEFAULT_STATE)


def status(path: Path | None = None) -> dict:
    """Read-only view of the current state."""
    path = _state_path(path)
    if not path.exists():
        return _fresh()
    data = json.loads(path.read_text(encoding="utf-8"))
    return {**_fresh(), **data}


def evaluate(signals: dict | None = None, path: Path | None = None, now: datetime | None = None,
             audit_path: Path | None = None, owner_path: Path | None = None) -> dict:
    """Apply every active trigger. Returns {'paused', 'fired', 'reasons'}. Idempotent: a trigger fires once per pause.
    The 48-hour digest trigger is checked against the owner's confirmation (D10) and the stored last_ack_at."""
    signals = signals or {}
    path = _state_path(path)
    now = now or now_ist()
    digest_rule_on = digest_trigger_enabled(owner_path)
    outcome: dict = {}

    def mutate(s: dict) -> dict:
        for key, value in DEFAULT_STATE.items():
            s.setdefault(key, copy.deepcopy(value))
        fired: list[str] = []
        active = {t["trigger"] for t in s["triggers"]}

        def fire(name: str, detail: str) -> None:
            if name not in active:
                s["triggers"].append({"trigger": name, "at": now.isoformat(), "detail": detail})
                active.add(name)
                fired.append(name)

        if signals.get("ai_spend_halt"):
            fire(TRIGGER_AI, "daily AI spend reached the halt level (85% of cap)")
        if int(s["consecutive_api_failures"]) >= API_FAILURE_LIMIT:
            fire(TRIGGER_API, f"{s['consecutive_api_failures']} consecutive API or network failures")
        breaches, s["pending_breaches"] = s["pending_breaches"], []
        if breaches:
            fire(TRIGGER_BREACH, "; ".join(str(b)[:120] for b in breaches[:5]))
        if digest_rule_on and s["last_ack_at"] and now - datetime.fromisoformat(s["last_ack_at"]) >= ACK_LIMIT:
            fire(TRIGGER_UNACK, "no digest acknowledgement for 48 hours (CLAUDE.md 2C)")
        if s["triggers"]:
            s["paused"] = True
        s["updated_at"] = now.isoformat()
        outcome.update({"paused": bool(s["paused"]), "fired": fired, "reasons": [t["trigger"] for t in s["triggers"]]})
        return s

    locked_update_json(path, _fresh(), mutate)
    result = dict(outcome)
    if result["fired"]:
        append_audit({"event": "safe_pause_triggered", "triggers": result["fired"]}, audit_path)
    return result


def check(path: Path | None = None) -> dict:
    """Read-only: raise SafePauseActive if a pause is already stored. Records nothing. Dry-runs use this."""
    state = status(path)
    if state.get("paused"):
        raise SafePauseActive([t["trigger"] for t in state.get("triggers", [])])
    return {"paused": False}


def enforce(path: Path | None = None, *, ai_halt: bool = False, now: datetime | None = None,
            audit_path: Path | None = None) -> dict:
    """Evaluate, then raise SafePauseActive if any trigger is active. Callers use this before proposals or live execution."""
    result = evaluate({"ai_spend_halt": ai_halt}, path, now, audit_path)
    if result["paused"]:
        raise SafePauseActive(result["reasons"])
    return result


def record_api_outcome(ok: bool, path: Path | None = None) -> dict:
    """One call per cycle. A failure adds one to the consecutive count; a success resets it."""
    path = _state_path(path)

    def mutate(s: dict) -> dict:
        for key, value in DEFAULT_STATE.items():
            s.setdefault(key, copy.deepcopy(value))
        s["consecutive_api_failures"] = 0 if ok else int(s["consecutive_api_failures"]) + 1
        s["updated_at"] = now_ist().isoformat()
        return {"consecutive_api_failures": s["consecutive_api_failures"]}

    return locked_update_json(path, _fresh(), mutate)


def record_breach(kind: str, detail: str, path: Path | None = None) -> None:
    """Queue a critical margin-floor or D9 breach. The next evaluate() turns it into a pause."""
    path = _state_path(path)
    entry = f"{kind}: {detail}"[:200]

    def mutate(s: dict) -> None:
        for key, value in DEFAULT_STATE.items():
            s.setdefault(key, copy.deepcopy(value))
        s["pending_breaches"] = (s["pending_breaches"] + [entry])[-MAX_BREACHES:]
        s["updated_at"] = now_ist().isoformat()

    locked_update_json(path, _fresh(), mutate)


def acknowledge(actor_id: str, path: Path | None = None, now: datetime | None = None,
                audit_path: Path | None = None) -> dict:
    if not str(actor_id or "").strip():
        raise SafePauseError("an actor ID is required to acknowledge the digest")
    path = _state_path(path)
    now = now or now_ist()

    def mutate(s: dict) -> None:
        for key, value in DEFAULT_STATE.items():
            s.setdefault(key, copy.deepcopy(value))
        s["last_ack_at"] = now.isoformat()
        s["updated_at"] = now.isoformat()

    locked_update_json(path, _fresh(), mutate)
    append_audit({"event": "digest_acknowledged", "actor_id": str(actor_id)}, audit_path)
    return {"acknowledged_at": now.isoformat()}


def resume(actor_id: str, reason: str, path: Path | None = None, now: datetime | None = None,
           audit_path: Path | None = None) -> dict:
    """The only way to lift a pause. Needs an actor ID and a reason. Clears triggers and the failure count."""
    if not str(actor_id or "").strip():
        raise SafePauseError("resume needs --actor-id")
    if len(str(reason or "").strip()) < MIN_REASON:
        raise SafePauseError(f"resume needs a reason of at least {MIN_REASON} characters")
    path = _state_path(path)
    now = now or now_ist()
    cleared: dict = {}

    def mutate(s: dict) -> None:
        for key, value in DEFAULT_STATE.items():
            s.setdefault(key, copy.deepcopy(value))
        if not s["paused"]:
            cleared["changed"] = False
            return
        cleared.update({"changed": True, "reasons": [t["trigger"] for t in s["triggers"]]})
        s.update({"paused": False, "triggers": [], "consecutive_api_failures": 0, "last_ack_at": now.isoformat(),
                  "resumed": {"by": str(actor_id), "at": now.isoformat(), "reason": str(reason)[:200]},
                  "updated_at": now.isoformat()})

    locked_update_json(path, _fresh(), mutate)
    if cleared.get("changed"):
        append_audit({"event": "safe_pause_resumed", "actor_id": str(actor_id), "triggers": cleared["reasons"]}, audit_path)
        return {"changed": True, "paused": False, "cleared": cleared["reasons"]}
    return {"changed": False, "paused": False, "reason": "not paused"}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe Pause Mode (D10). Local state only.")
    parser.add_argument("--state-path", type=Path, default=None)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--evaluate", action="store_true")
    parser.add_argument("--ai-halt", action="store_true", help="With --evaluate: the AI spend halt signal is active.")
    parser.add_argument("--acknowledge", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--actor-id", default=None)
    parser.add_argument("--reason", default=None)
    parser.add_argument("--audit-path", type=Path, default=None, help="Audit log to write to (default: data/approval_audit.jsonl).")
    args = parser.parse_args(argv)
    audit = args.audit_path
    try:
        if args.resume:
            result = resume(args.actor_id or "", args.reason or "", args.state_path, audit_path=audit)
        elif args.acknowledge:
            result = acknowledge(args.actor_id or "", args.state_path, audit_path=audit)
        elif args.evaluate:
            result = evaluate({"ai_spend_halt": args.ai_halt}, args.state_path, audit_path=audit)
        else:
            result = status(args.state_path)
    except SafePauseError as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "INVALID", "reason": str(exc)}, indent=2))
        return EXIT_INVALID
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    # --status and --evaluate exit 3 while paused, so a scheduler can detect the pause. Resume and acknowledge exit 0.
    reports_state = not (args.resume or args.acknowledge)
    return EXIT_REFUSED if (reports_state and result.get("paused")) else 0


if __name__ == "__main__":
    sys.exit(run())
