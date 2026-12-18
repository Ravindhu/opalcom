"""Append one Claude model call to data/usage_log.json and update that day's spend (CLAUDE.md §2B).

Standard schema (matches ai_cost_governor.py):
  {"YYYY-MM-DD": {"spend_inr": 0.0,
                  "calls": [{"timestamp": "...", "model": "...", "input_tokens": 0,
                             "output_tokens": 0, "cost_inr": 0.0}]}}

Code that makes a model call imports record_call() and passes the cost it computed.
There is no price table in the repo yet, so the caller supplies cost_inr. Do not guess prices.

Writes are atomic (temp file, then os.replace). Each record_call() holds an exclusive
fcntl lock on data/usage_log.lock across the read, modify and write, so concurrent writers
(the daily cron and a manual run) never lose entries. The lock is advisory and POSIX only.

Usage:
  python3 scripts/log_ai_usage.py --model claude-haiku-5-5 --input-tokens 1200 --output-tokens 300 --cost-inr 0.42 [--dry-run]
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
import tempfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ai_cost_governor import DEFAULT_CONFIG, DEFAULT_USAGE_LOG, summarise
from common import TWO_PLACES, now_ist

ALLOWED_MODELS = {"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"}


def load_log(path: Path) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_log(path: Path, log: dict) -> None:
    """Write atomically: a crash mid-write must never leave a half-written usage log."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".usage_log.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(log, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def usage_lock(usage_path: Path):
    """Exclusive lock held for the whole read-modify-write of the usage log."""
    usage_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = usage_path.parent / "usage_log.lock"
    with open(lock_path, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def make_call(model: str, input_tokens: int, output_tokens: int, cost_inr: Decimal, when: datetime) -> dict:
    if model not in ALLOWED_MODELS:
        raise ValueError(f"model {model!r} is not in the current lineup {sorted(ALLOWED_MODELS)}")
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("token counts must not be negative")
    if cost_inr < 0:
        raise ValueError("cost_inr must not be negative")
    return {
        "timestamp": when.isoformat(),
        "model": model,
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "cost_inr": float(cost_inr.quantize(TWO_PLACES)),
    }


def add_call(day_entry: dict, call: dict) -> dict:
    """Return the day entry with the call appended and spend_inr increased by its cost."""
    spend = Decimal(str(day_entry.get("spend_inr", 0))) + Decimal(str(call["cost_inr"]))
    return {
        "spend_inr": float(spend.quantize(TWO_PLACES)),
        "calls": [*day_entry.get("calls", []), call],
    }


def record_call(
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cost_inr: str | Decimal | float,
    usage_path: Path = DEFAULT_USAGE_LOG,
    config_path: Path = DEFAULT_CONFIG,
    when: datetime | None = None,
    dry_run: bool = False,
) -> dict:
    """Record one call. With dry_run=True nothing is written; the result shows what would be stored."""
    try:
        cost = Decimal(str(cost_inr))
    except InvalidOperation as exc:
        raise ValueError(f"cost_inr is not a number: {cost_inr!r}") from exc
    when = when or now_ist()
    day = when.date().isoformat()
    call = make_call(model, input_tokens, output_tokens, cost, when)
    if dry_run:
        log = load_log(usage_path)
        entry = add_call(log.get(day, {}), call)
    else:
        with usage_lock(usage_path):
            log = load_log(usage_path)
            entry = add_call(log.get(day, {}), call)
            log[day] = entry
            save_log(usage_path, log)
    return {
        "dry_run": dry_run,
        "written_to": None if dry_run else str(usage_path),
        "day": day,
        "call": call,
        "day_entry_spend_inr": entry["spend_inr"],
        "governor": summarise(when.date(), entry, config_path),
    }


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Record one model call in data/usage_log.json.")
    parser.add_argument("--model", required=True, choices=sorted(ALLOWED_MODELS))
    parser.add_argument("--input-tokens", required=True, type=int)
    parser.add_argument("--output-tokens", required=True, type=int)
    parser.add_argument("--cost-inr", required=True)
    parser.add_argument("--usage-path", type=Path, default=DEFAULT_USAGE_LOG)
    parser.add_argument("--dry-run", action="store_true", help="Show what would be written; write nothing.")
    args = parser.parse_args(argv)
    try:
        result = record_call(
            model=args.model,
            input_tokens=args.input_tokens,
            output_tokens=args.output_tokens,
            cost_inr=args.cost_inr,
            usage_path=args.usage_path,
            dry_run=args.dry_run,
        )
    except (ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "REJECTED", "reason": str(exc)}, indent=2))
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
