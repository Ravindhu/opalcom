"""Locked owner decisions (D2, D3, D5, D7, D10) and the D7 identity gate. Read-only. No network.

Config: scripts/config/owner_decisions.json (policy values only, never company identifiers).

- --validate: checks that every locked decision has status LOCKED and the expected value, and that the D10 trigger
  names match scripts/safe_pause.py. Exit 0 valid, 2 invalid.
- --d7-check: reports which D7 identity variables are missing or still placeholders. It prints variable NAMES only,
  never values. Exit 0 READY, 3 REFUSED.
- require_d7_ready(env): used by live execution. Raises ApprovalError (refused) while a placeholder remains.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import ApprovalError  # noqa: E402
from common import REPO_ROOT, load_env  # noqa: E402
from safe_pause import TRIGGERS  # noqa: E402
from send_digest import is_placeholder  # noqa: E402

EXIT_INVALID, EXIT_REFUSED = 2, 3
CONFIG = REPO_ROOT / "scripts" / "config" / "owner_decisions.json"
EXPECTED = {
    "D2": "ERPNEXT_NATIVE_WEBSHOP",
    "D3": "SUPPLIER_CSV_UPLOAD",
    "D5": "SINGLE_UBUNTU_2404_VPS",
    "D7": "ENV_AND_PROFILE_ONLY",
    "D10": "SAFE_PAUSE_POLICY_V1",
}
DEFAULT_PLACEHOLDER_PREFIXES = ("[REPLACE_", "TODO_")


def load(path: Path = CONFIG) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def validate(config: dict) -> list[str]:
    problems: list[str] = []
    decisions = config.get("decisions", {})
    for code, value in EXPECTED.items():
        entry = decisions.get(code)
        if not isinstance(entry, dict):
            problems.append(f"{code}: missing")
            continue
        if entry.get("status") != "LOCKED":
            problems.append(f"{code}: status is {entry.get('status')!r}, expected LOCKED")
        if entry.get("value") != value:
            problems.append(f"{code}: value is {entry.get('value')!r}, expected {value!r}")
    d7 = decisions.get("D7", {})
    if not d7.get("required_env"):
        problems.append("D7: required_env is empty")
    d10 = decisions.get("D10", {})
    if sorted(d10.get("trigger_names", [])) != sorted(TRIGGERS):
        problems.append("D10: trigger_names do not match scripts/safe_pause.py")
    return problems


def d7_missing(env: dict, config: dict | None = None) -> list[str]:
    """Names of D7 identity variables that are blank, or still a placeholder. Never returns values."""
    config = config or load()
    d7 = config["decisions"]["D7"]
    prefixes = tuple(d7.get("placeholder_prefixes", DEFAULT_PLACEHOLDER_PREFIXES)) + DEFAULT_PLACEHOLDER_PREFIXES
    missing = []
    for name in d7["required_env"]:
        value = str(env.get(name, "") or "").strip()
        if not value or is_placeholder(value) or value.upper().startswith(tuple(p.upper() for p in prefixes)):
            missing.append(name)
    return missing


def require_d7_ready(env: dict | None = None, config: dict | None = None) -> None:
    env = dict(os.environ) if env is None else env
    missing = d7_missing(env, config)
    if missing:
        raise ApprovalError("live execution refused: D7 identity values are incomplete or still placeholders: "
                            + ", ".join(missing) + " (set them in .env; D7)")


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Owner decisions D2/D3/D5/D7/D10 and the D7 identity gate (read-only).")
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--d7-check", action="store_true")
    args = parser.parse_args(argv)
    if args.validate:
        problems = validate(load())
        print(json.dumps({"status": "OK" if not problems else "INVALID", "problems": problems}, indent=2))
        return 0 if not problems else EXIT_INVALID
    if args.d7_check:
        load_env(REPO_ROOT / ".env")
        missing = d7_missing(dict(os.environ))
        status = "READY" if not missing else "REFUSED"
        print(json.dumps({"status": status, "missing_or_placeholder": missing}, indent=2))
        return 0 if not missing else EXIT_REFUSED
    parser.error("pass --validate or --d7-check")
    return EXIT_INVALID


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
