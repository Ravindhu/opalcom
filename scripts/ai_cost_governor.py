"""AI cost governor: today's spend against the daily cap (CLAUDE.md §2B, context.md §5). Read-only.

Reports spend and whether non-critical batch jobs should halt (at 85% of the cap).
It never blocks a call by itself; the caller decides.

Standard usage log (written by scripts/log_ai_usage.py):
  data/usage_log.json  ->  {"YYYY-MM-DD": {"spend_inr": 0.0,
                             "calls": [{"timestamp": "...", "model": "...", "input_tokens": 0,
                                        "output_tokens": 0, "cost_inr": 0.0}]}}
A legacy entry with only a string spend_inr is also read.

Caps come from scripts/config/ai_governor.json, which mirrors context.md §5.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from common import TWO_PLACES

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
DEFAULT_USAGE_LOG = REPO_ROOT / "data" / "usage_log.json"
DEFAULT_CONFIG = HERE / "config" / "ai_governor.json"


def load_config(config_path: Path) -> tuple[Decimal, Decimal]:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    cap = Decimal(str(config["daily_cap_inr"]))
    halt_at = (cap * Decimal(str(config["halt_fraction"]))).quantize(TWO_PLACES)
    return cap, halt_at


def summarise(today: date, entry: dict | None, config_path: Path = DEFAULT_CONFIG) -> dict:
    """Governor state for one day's entry (None means no calls recorded that day)."""
    cap, halt_at = load_config(config_path)
    entry = entry or {}
    if "spend_inr" in entry:
        spend = Decimal(str(entry["spend_inr"])).quantize(TWO_PLACES)
    else:
        spend = sum((Decimal(str(c.get("cost_inr", 0))) for c in entry.get("calls", [])), Decimal("0")).quantize(TWO_PLACES)
    percent = (spend / cap * 100).quantize(Decimal("0.1")) if cap else Decimal("0.0")
    return {
        "date": today.isoformat(),
        "calls_today": len(entry.get("calls", [])),
        "spend_today_inr": str(spend),
        "cap_inr": str(cap),
        "halt_at_inr": str(halt_at),
        "percent_of_cap": str(percent),
        "state": "HALT_NON_CRITICAL" if spend >= halt_at else "OK",
    }


def halt_signal(state: dict) -> bool:
    """True when today's spend has reached the halt level. This is the D10 trigger AI_SPEND_AT_85_PERCENT.
    run_engine and execute_approved pass it to safe_pause, which does the pausing."""
    return state.get("state") == "HALT_NON_CRITICAL"


def status(
    today: date,
    usage_path: Path = DEFAULT_USAGE_LOG,
    config_path: Path = DEFAULT_CONFIG,
) -> dict:
    if not usage_path.exists():
        return {**summarise(today, None, config_path), "log": "NO_LOG"}
    log = json.loads(usage_path.read_text(encoding="utf-8"))
    return {**summarise(today, log.get(today.isoformat()), config_path), "log": "OK"}
