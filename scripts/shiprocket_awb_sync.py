"""Shiprocket AWB tracking, NDR and RTO detection (roadmap O6). Read-only. Dry-run by default.

For each active AWB it reads the tracking status and classifies it as NDR (non-delivery attempt), RTO (return to origin),
DELIVERED or IN_TRANSIT. It emits an event only on a transition into NDR or RTO, compared with the last stored state:
- NDR -> PENDING NDR_FOLLOWUP proposal, shaped like whatsapp_support_engine.py events (no phone numbers: the engine
  must resolve the customer number from ERP at approval time; it is never stored here).
- RTO -> PENDING RTO_TRACKING proposal that triggers rto_claims_prep.py. The warehouse scan log is still the input
  for grading, so the return station writes that row when the parcel is physically received.

Endpoints (read-only): POST /v1/external/auth/login, GET /v1/external/courier/track/awb/<awb>. No order, booking or
cancel endpoint is called. The status text mapping is UNVERIFIED against a live account: treat the first live run as a
supervised check (O6).

Dry-run (default): reads fixture tracking responses from the fixture file. It writes no state.
--live: needs OPALCOM_LIVE_ENABLED=1, SHIPROCKET_EMAIL and SHIPROCKET_PASSWORD, neither a placeholder. Otherwise exit 3
before any network call. Login failure stages nothing and leaves the state unchanged. A per-AWB error is counted by
class and does not stop the run. Tokens, passwords and response bodies are never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import locked_update_json, live_enabled, stage_pending  # noqa: E402
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist  # noqa: E402
from send_digest import is_placeholder  # noqa: E402

EXIT_INVALID, EXIT_REFUSED, EXIT_FAILED = 2, 3, 1
API_BASE = "https://apiv2.shiprocket.in/v1/external"
TIMEOUT_S = 25
AWB_RE = re.compile(r"^[A-Za-z0-9]{6,30}$")
FIXTURE = REPO_ROOT / "scripts" / "tests" / "fixtures" / "shiprocket_awb_sample.json"
STATE_PATH = REPO_ROOT / "data" / "shiprocket_awb_state.json"
CREDENTIALS = ("SHIPROCKET_EMAIL", "SHIPROCKET_PASSWORD")
EMITTED = {"NDR", "RTO"}

Transport = Callable[[str, str, dict, bytes | None], dict]


class TrackingError(RuntimeError):
    """Failed call. Carries no token, password or response body."""


def http_transport(method: str, url: str, headers: dict, body: bytes | None) -> dict:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise TrackingError(f"HTTP {exc.code}") from None
    except socket.timeout:
        raise TimeoutError from None


def classify(status_text: str) -> str:
    """Map a Shiprocket current_status string to a state. UNVERIFIED mapping (O6)."""
    text = (status_text or "").strip().lower()
    if re.search(r"\brto\b|return to origin", text):
        return "RTO"
    if re.search(r"\bundelivered\b|\bndr\b|non[- ]delivery", text):
        return "NDR"
    if re.search(r"\bdelivered\b", text):
        return "DELIVERED"
    return "IN_TRANSIT"


def current_status(response: dict) -> str:
    """Latest status text from a tracking response. Returns '' when absent."""
    data = (response or {}).get("tracking_data") or {}
    tracks = data.get("shipment_track") or []
    if tracks and isinstance(tracks[0], dict):
        return str(tracks[0].get("current_status", ""))
    return ""


def ndr_reason(response: dict) -> str:
    data = (response or {}).get("tracking_data") or {}
    activities = data.get("shipment_track_activities") or []
    if activities and isinstance(activities[0], dict):
        return str(activities[0].get("activity", ""))[:160]
    return ""


def credentials_missing(env: dict) -> list[str]:
    return [n for n in CREDENTIALS if not str(env.get(n, "")).strip() or is_placeholder(str(env.get(n, "")).strip())]


def fetch_live(env: dict, awbs: list[str], transport: Transport) -> tuple[dict[str, dict], dict[str, str]]:
    """Login, then track each AWB. Returns (responses by AWB, error class by AWB). Read-only calls only."""
    login = transport("POST", f"{API_BASE}/auth/login",
                      {"Content-Type": "application/json", "Accept": "application/json"},
                      json.dumps({"email": env["SHIPROCKET_EMAIL"], "password": env["SHIPROCKET_PASSWORD"]}).encode("utf-8"))
    token = login.get("token")
    if not token:
        raise TrackingError("no token in login response")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    responses, errors = {}, {}
    for awb in awbs:
        try:
            responses[awb] = transport("GET", f"{API_BASE}/courier/track/awb/{urllib.parse.quote(awb, safe='')}", headers, None)
        except (TrackingError, OSError, TimeoutError, ValueError) as exc:
            errors[awb] = type(exc).__name__
    return responses, errors


def load_awbs(path: Path) -> tuple[list[dict], list[str]]:
    """Active shipments from a JSON file: {"active": [{"awb","order_id","channel"}, ...]}. Returns (rows, rejected AWB text)."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    rows, rejected = [], []
    for item in doc.get("active", []):
        awb = str(item.get("awb", "")).strip()
        if not AWB_RE.match(awb):
            rejected.append(awb[:30])
            continue
        rows.append({"awb": awb, "order_id": str(item.get("order_id", "")).strip(), "channel": str(item.get("channel", "")).strip().upper()})
    return rows, rejected


def plan_events(rows: list[dict], responses: dict[str, dict], previous: dict) -> tuple[list[dict], list[dict], dict]:
    """Return (ndr_events, rto_rows, new_states) for AWBs whose state moved into NDR or RTO."""
    ndr_events, rto_rows, states = [], [], {}
    for row in rows:
        awb = row["awb"]
        if awb not in responses:
            continue
        state = classify(current_status(responses[awb]))
        states[awb] = {"state": state, "checked_at": now_ist().isoformat()}
        before = (previous.get(awb) or {}).get("state")
        if state not in EMITTED or state == before:
            continue
        if state == "NDR":
            ndr_events.append({"event": "NDR", "order_id": row["order_id"], "awb": awb, "ndr_reason": ndr_reason(responses[awb])})
        else:
            rto_rows.append({"awb": awb, "order_id": row["order_id"], "channel": row["channel"], "status": "RTO_TRACKED"})
    return ndr_events, rto_rows, states


def run(argv: list[str] | None = None, *, env: dict | None = None, transport: Transport | None = None) -> int:
    parser = argparse.ArgumentParser(description="Shiprocket AWB tracking (read-only; dry-run default; --live is gated).")
    parser.add_argument("--awbs", type=Path, default=FIXTURE, help="Active shipments JSON. Dry-run also reads responses from it.")
    parser.add_argument("--state", type=Path, default=STATE_PATH)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--live", action="store_true", help="Call Shiprocket read-only (needs OPALCOM_LIVE_ENABLED=1 and credentials).")
    args = parser.parse_args(argv)
    if env is None:
        load_env(REPO_ROOT / ".env")
        env = dict(os.environ)

    if args.live:
        if not live_enabled(True):
            print(json.dumps({"status": "REFUSED", "reason": "live refused: OPALCOM_LIVE_ENABLED=1 is required (CLAUDE.md §2A)"}, indent=2))
            return EXIT_REFUSED
        missing = credentials_missing(env)
        if missing:
            print(json.dumps({"status": "REFUSED", "reason": "live refused: Shiprocket settings missing or placeholders: " + ", ".join(missing)}, indent=2))
            return EXIT_REFUSED

    rows, rejected = load_awbs(args.awbs)
    previous = {}
    if args.state.exists():
        previous = json.loads(args.state.read_text(encoding="utf-8"))
    awbs = [r["awb"] for r in rows]
    if args.live:
        try:
            responses, errors = fetch_live(env, awbs, transport or http_transport)
        except (TrackingError, OSError, TimeoutError, ValueError, KeyError) as exc:
            print(json.dumps({"status": "FAILED", "reason": f"live tracking failed: {type(exc).__name__}"}, indent=2))
            return EXIT_FAILED
        source = "live"
    else:
        doc = json.loads(args.awbs.read_text(encoding="utf-8"))
        responses, errors, source = doc.get("responses", {}), {}, "fixture"

    ndr_events, rto_rows, states = plan_events(rows, responses, previous)
    counts: dict[str, int] = {}
    for info in states.values():
        counts[info["state"]] = counts.get(info["state"], 0) + 1
    staged = []
    stamp = now_ist().strftime("%Y%m%d-%H%M%S")
    if ndr_events:
        staged.append(str(stage_pending(args.staging_dir, f"shiprocket_ndr_{stamp}.json", "NDR_FOLLOWUP",
                                        {"downstream": "whatsapp_support_engine", "events": ndr_events})))
    if rto_rows:
        staged.append(str(stage_pending(args.staging_dir, f"shiprocket_rto_{stamp}.json", "RTO_TRACKING",
                                        {"downstream": "rto_claims_prep", "rows": rto_rows})))
    if args.live:
        # Record the checked states only after a successful live run, so a failed run is retried cleanly.
        def merge(data):
            data.update(states)
            return data
        locked_update_json(args.state, {}, merge)

    summary = {"source": source, "active_awbs": len(rows), "rejected_awbs": rejected, "checked": len(states),
               "states": counts, "ndr_events": len(ndr_events), "rto_events": len(rto_rows),
               "errors_by_class": {k: list(errors.values()).count(k) for k in set(errors.values())},
               "proposals": staged, "status": "PENDING" if staged else "NOTHING_NEW"}
    print(json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
