"""Shared staging, approval and audit utilities for the automation suite (CLAUDE.md §2A, D8).

Rules
- Generating a proposal never executes it. Proposals are written as PENDING records.
- Only PENDING can move to APPROVED or REJECTED (decide()). Execution is a separate step, and it
  requires the explicit live opt-in (require_live): the --live flag AND OPALCOM_LIVE_ENABLED=1.
- Writes are atomic (temp file, fsync, os.replace). Shared files are guarded by an fcntl lock.
- Filenames are validated, so no path traversal is possible.
- The audit log records timestamp, actor and transition. It never records secrets.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Callable

from common import REPO_ROOT, now_ist, payload_hash

AUDIT_PATH = REPO_ROOT / "data" / "approval_audit.jsonl"
LIVE_ENV = "OPALCOM_LIVE_ENABLED"
PENDING, APPROVED, REJECTED = "PENDING", "APPROVED", "REJECTED"
DECISIONS = (APPROVED, REJECTED)
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")


class ApprovalError(RuntimeError):
    pass


def safe_name(value: object, field: str = "name") -> str:
    if not isinstance(value, str) or not SAFE_NAME.match(value) or ".." in value:
        raise ApprovalError(f"{field} is not a safe file name: {value!r}")
    return value


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def atomic_write_json(path: Path, data: object) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n")


@contextlib.contextmanager
def file_lock(path: Path):
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def read_json(path: Path, default: object) -> object:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def locked_update_json(path: Path, default: object, mutate: Callable[[object], object]) -> object:
    """Read, mutate and atomically write a shared JSON file under an exclusive lock."""
    with file_lock(path):
        data = read_json(path, default)
        result = mutate(data)
        atomic_write_json(path, data)
        return result


def append_audit(entry: dict, audit_path: Path | None = None) -> None:
    audit_path = audit_path or AUDIT_PATH  # resolved at call time, so tests can redirect it
    line = json.dumps({"at": now_ist().isoformat(), **entry}, ensure_ascii=False, default=str)
    with file_lock(audit_path):
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())


def live_enabled(flag: bool) -> bool:
    return bool(flag) and os.environ.get(LIVE_ENV, "") == "1"


def require_live(flag: bool) -> None:
    """Live writes need BOTH the --live flag and OPALCOM_LIVE_ENABLED=1. Otherwise refuse."""
    if not live_enabled(flag):
        raise ApprovalError("live write refused: pass --live and set OPALCOM_LIVE_ENABLED=1 (CLAUDE.md §2A)")


def stage_pending(staging_dir: Path, filename: str, action_type: str, payload: object) -> Path:
    """Write a PENDING proposal. Never applies anything."""
    record = {
        "action_type": action_type,
        "status": PENDING,
        "approved_by": None,
        "decided_at": None,
        "created_at": now_ist().isoformat(),
        "payload_hash": payload_hash(payload),
        "payload": payload,
    }
    path = staging_dir / safe_name(filename, "filename")
    atomic_write_json(path, record)
    return path


def load_record(path: Path) -> dict:
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or "status" not in record:
        raise ApprovalError(f"{path.name} is not an approval record")
    return record


def decide(path: Path, new_status: str, *, actor_id: str, actor_name: str = "", audit_path: Path | None = None) -> dict:
    """Move a PENDING record to APPROVED or REJECTED. Any other state is left unchanged (idempotent)."""
    if new_status not in DECISIONS:
        raise ApprovalError(f"decision must be APPROVED or REJECTED, not {new_status!r}")
    with file_lock(path):
        record = load_record(path)
        current = record["status"]
        if current == new_status:
            return {"changed": False, "status": current, "reason": "already set"}
        if current != PENDING:
            return {"changed": False, "status": current, "reason": f"status is {current}; only PENDING can change"}
        record["status"] = new_status
        record["decided_at"] = now_ist().isoformat()
        record["decided_by"] = str(actor_id)
        if new_status == APPROVED:
            record["approved_by"] = str(actor_id)
        atomic_write_json(path, record)
    append_audit({
        "event": "approval_decision", "file": path.name, "from": PENDING, "to": new_status,
        "actor_id": str(actor_id), "actor_name": actor_name[:64],
    }, audit_path)
    return {"changed": True, "status": new_status, "reason": "decided"}
