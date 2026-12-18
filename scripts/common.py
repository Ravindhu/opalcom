"""Shared helpers for Opalcom MVP scripts.

Rules enforced here (CLAUDE.md §2A, doc/agent/AGENTS.md §3):
- Dry-run only. The live write path is not implemented in the MVP build and is refused.
- Every output is a PENDING proposal carrying a SHA-256 payload hash.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
# Repo-relative (D5): identical locally and on the VPS. STAGING_DIR overrides if set.
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STAGING_DIR = Path(
    os.environ.get("STAGING_DIR", REPO_ROOT / "data" / "staging_approvals")
)
TWO_PLACES = Decimal("0.01")


def now_ist() -> datetime:
    return datetime.now(IST)


def new_run_id(prefix: str) -> str:
    return f"{prefix}-{now_ist():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"


def parse_money(value: object, field: str) -> Decimal:
    """Parse an amount such as '1,299.00' or '₹250' into a two-place Decimal."""
    text = "" if value is None else str(value).replace(",", "").replace("₹", "").strip()
    if not text:
        raise ValueError(f"{field}: amount is empty")
    try:
        return Decimal(text).quantize(TWO_PLACES)
    except InvalidOperation as exc:
        raise ValueError(f"{field}: not a number: {value!r}") from exc


def payload_hash(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def write_pending_proposal(
    *,
    name: str,
    action_type: str,
    payload: object,
    run_id: str,
    staging_dir: Path,
    dry_run: bool,
) -> Path:
    """Write a PENDING proposal file to the staging folder. Never applies anything."""
    if not dry_run:
        raise RuntimeError(
            "Live mode is not implemented in the MVP build. Proposals are PENDING only "
            "(CLAUDE.md §2A)."
        )
    staging_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": run_id,
        "action_type": action_type,
        "status": "PENDING",
        "mode": "dry-run",
        "created_at": now_ist().isoformat(),
        "payload_hash": payload_hash(payload),
        "payload": payload,
    }
    path = staging_dir / f"{run_id}_{name}.json"
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return path


def load_env(path: Path) -> int:
    """Load KEY=VALUE lines into os.environ. Variables already set are never overridden."""
    if not path.exists():
        return 0
    loaded = 0
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = value.strip().strip("\"'")
            loaded += 1
    return loaded
