"""AI cost governor status (CLAUDE.md §2B, context.md §5). Read-only.

Reports today's API spend against the daily cap and whether non-critical batch jobs
should halt (at 85% of the cap). It never blocks a call by itself; the caller decides.

Assumed usage log format (CONFIRM before live use; not yet written by any script):
  data/usage_log.json  ->  {"2026-12-18": {"spend_inr": "12.50"}, ...}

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


def status(
    today: date,
    usage_path: Path = DEFAULT_USAGE_LOG,
    config_path: Path = DEFAULT_CONFIG,
) -> dict:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    cap = Decimal(config["daily_cap_inr"])
    halt_at = (cap * Decimal(config["halt_fraction"])).quantize(TWO_PLACES)

    if usage_path.exists():
        log = json.loads(usage_path.read_text(encoding="utf-8"))
        entry = log.get(today.isoformat(), {})
        spend = Decimal(str(entry.get("spend_inr", "0"))).quantize(TWO_PLACES)
        log_state = "OK"
    else:
        spend = Decimal("0.00")
        log_state = "NO_LOG"

    percent = (spend / cap * 100).quantize(Decimal("0.1")) if cap else Decimal("0.0")
    return {
        "date": today.isoformat(),
        "log": log_state,
        "spend_today_inr": str(spend),
        "cap_inr": str(cap),
        "halt_at_inr": str(halt_at),
        "percent_of_cap": str(percent),
        "state": "HALT_NON_CRITICAL" if spend >= halt_at else "OK",
    }
