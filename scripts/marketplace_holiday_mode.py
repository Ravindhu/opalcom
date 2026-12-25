"""Marketplace holiday-mode payloads for Safe Pause (PRD FR-20, owner decision D10). Dry-run only in this build.

When Safe Pause is active, stage one holiday-mode payload per channel (amazon, flipkart, meesho, webshop) as a PENDING
proposal (D8). Each payload says "api_status": "NOT_CALLED". Nothing is sent to a marketplace.

--apply-approved PATH and --live are always refused with exit 3. Live channel handling-time changes need verified
channel credentials and API schemas, which this build does not have (O3, O4). The live path is therefore not
implemented; the refusal is the enforcement.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import safe_pause  # noqa: E402
from approval_store import stage_pending  # noqa: E402
from common import DEFAULT_STAGING_DIR, now_ist  # noqa: E402

EXIT_REFUSED = 3
CHANNELS = ("amazon", "flipkart", "meesho", "webshop")
ACTION = "HOLIDAY_MODE_SET"
REFUSAL = ("live channel holiday-mode calls are refused in this build: channel credentials and API schemas are not "
           "verified (O3, O4). Nothing was sent.")


def stage_for_pause(state: dict, staging_dir: Path) -> list[Path]:
    """Stage holiday payloads only while a pause is stored. Returns the paths written (empty when not paused)."""
    if not state.get("paused"):
        return []
    reasons = [t["trigger"] for t in state.get("triggers", [])]
    day = now_ist().strftime("%Y%m%d")
    written = []
    for channel in CHANNELS:
        payload = {"channel": channel, "mode": "HOLIDAY", "reason": reasons, "api_status": "NOT_CALLED",
                   "live_effect": "none", "note": "Holiday or extended handling-time request for the promoter to review."}
        written.append(stage_pending(staging_dir, f"holiday_mode_{day}_{channel}.json", ACTION, payload))
    return written


def run(argv: list[str] | None = None, *, state_path: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="Marketplace holiday-mode payloads for Safe Pause (dry-run only).")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--state-path", type=Path, default=state_path)
    parser.add_argument("--apply-approved", type=Path, help="Refused in this build (exit 3).")
    parser.add_argument("--live", action="store_true", help="Refused in this build (exit 3).")
    args = parser.parse_args(argv)
    if args.live or args.apply_approved:
        print(json.dumps({"status": "REFUSED", "reason": REFUSAL}, indent=2))
        return EXIT_REFUSED
    state = safe_pause.status(args.state_path)
    written = stage_for_pause(state, args.staging_dir)
    result = {"paused": bool(state.get("paused")), "staged": [str(p) for p in written],
              "status": "PENDING" if written else "NOT_PAUSED", "live_effect": "none"}
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
