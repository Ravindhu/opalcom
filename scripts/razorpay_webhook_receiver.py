"""Razorpay webhook receiver and settlement intake (roadmap O8). Dry-run by default.

Verifies X-Razorpay-Signature as HMAC-SHA256 (hex) of the raw request body with the webhook secret. Normalises
payment.captured and settlement.processed events into the same CSV shape that razorpay_bank_recon.py reads, then stages
one PENDING RAZORPAY_EVENT_IMPORT proposal per delivery (D8). order.paid and other events are acknowledged and ignored.
Nothing is posted to ERPNext, the bank or Razorpay. Payments and settlements already staged are skipped.

Modes:
- Default (dry-run): verifies the fixture deliveries in scripts/tests/fixtures/recon/razorpay_webhooks_sample.json with a
  FIXTURE secret that is never the real one, and stages PENDING proposals into --staging-dir.
- --serve-live: binds a local HTTP listener (default 127.0.0.1). It runs only when OPALCOM_LIVE_ENABLED=1 and
  RAZORPAY_WEBHOOK_SECRET is set and not a placeholder. Otherwise it exits 3 before binding. TLS is terminated by the
  reverse proxy on the VPS (O8), not here.
- --live without --serve-live is refused with exit 3.
- --export-approved [--period YYYY-MM]: writes razorpay_payments_<period>.csv and razorpay_settlements_<period>.csv into
  data/razorpay_recon_input/ from APPROVED proposals only. Each id is exported once (receipts in
  data/razorpay_export_receipts.json). PENDING and REJECTED records are never exported. Local files only.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import io
import json
import os
import re
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import (PENDING, ApprovalError, append_audit, atomic_write_text, live_enabled,  # noqa: E402
                            locked_update_json, stage_pending)
from common import DEFAULT_STAGING_DIR, IST, REPO_ROOT, load_env  # noqa: E402
from send_digest import is_placeholder  # noqa: E402

EXIT_INVALID, EXIT_REFUSED = 2, 3
ACTION_TYPE = "RAZORPAY_EVENT_IMPORT"
SIGNATURE_HEADER = "X-Razorpay-Signature"
FIXTURE = REPO_ROOT / "scripts" / "tests" / "fixtures" / "recon" / "razorpay_webhooks_sample.json"
# Fixture-only secret. The fixture file is signed with it. The real RAZORPAY_WEBHOOK_SECRET is never used in dry-run.
FIXTURE_SECRET = "FAKE_RAZORPAY_WEBHOOK_SECRET_FOR_TESTS"
MAX_BODY_BYTES = 1_000_000
PATH = "/razorpay/webhook"
DEFAULT_PERIOD = "2026-12"

# Column order matches the reconciler inputs (scripts/tests/fixtures/recon/*.csv). Verified by a unit test.
PAYMENT_COLUMNS = ["payment_id", "settlement_id", "channel", "invoice_ref", "customer_code", "captured_at", "method",
                   "amount_paise", "fee_paise", "tax_paise", "refund_paise", "dispute_status", "dispute_amount_paise"]
SETTLEMENT_COLUMNS = ["settlement_id", "settled_on", "utr", "amount_paise"]


def signature_for(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_signature(body: bytes, signature: str | None, secret: str) -> bool:
    if not signature or not secret:
        return False
    return hmac.compare_digest(signature_for(body, secret), signature.strip().lower())


def _ist_from_epoch(value) -> str:
    return datetime.fromtimestamp(int(value), IST).strftime("%Y-%m-%d %H:%M:%S")


def _paise(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer number of paise")
    return value


def normalise_event(event: dict) -> dict | None:
    """Return {'payment': row} or {'settlement': row} for the events we use, otherwise None."""
    name = event.get("event")
    entity = ((event.get("payload") or {}).get(name.split(".")[0], {}) or {}).get("entity", {}) if name else {}
    if name == "payment.captured":
        return {"payment": {
            "payment_id": str(entity["id"]),
            "settlement_id": str(entity.get("settlement_id") or ""),
            "channel": "B2C_WEBSHOP",
            "invoice_ref": "", "customer_code": "",
            "captured_at": _ist_from_epoch(entity["created_at"]),
            "method": str(entity.get("method", "")),
            "amount_paise": str(_paise(entity["amount"], "amount")),
            "fee_paise": str(_paise(entity.get("fee", 0), "fee")),
            "tax_paise": str(_paise(entity.get("tax", 0), "tax")),
            "refund_paise": str(_paise(entity.get("amount_refunded", 0), "amount_refunded")),
            "dispute_status": "NONE", "dispute_amount_paise": "0",
        }}
    if name == "settlement.processed":
        return {"settlement": {
            "settlement_id": str(entity["id"]),
            "settled_on": _ist_from_epoch(entity["created_at"])[:10],
            "utr": str(entity.get("utr", "")),
            "amount_paise": str(_paise(entity["amount"], "amount")),
        }}
    return None


def recon_rows(events: list[dict]) -> tuple[list[dict], list[dict]]:
    payments, settlements = [], []
    for event in events:
        row = normalise_event(event)
        if row and "payment" in row:
            payments.append(row["payment"])
        elif row:
            settlements.append(row["settlement"])
    return payments, settlements


def _already_staged(staging_dir: Path) -> set[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    if not staging_dir.exists():
        return seen
    for path in staging_dir.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("action_type") != ACTION_TYPE or record.get("status") == "REJECTED":
            continue
        payload = record.get("payload") or {}
        seen.update(("payment", p["payment_id"]) for p in payload.get("payments", []))
        seen.update(("settlement", s["settlement_id"]) for s in payload.get("settlements", []))
    return seen


def handle_delivery(body: bytes, signature: str | None, secret: str, staging_dir: Path) -> tuple[int, dict]:
    """Verify, normalise, de-duplicate and stage one delivery. Returns (http_status, result). Never echoes the signature."""
    if not verify_signature(body, signature, secret):
        return 401, {"status": "REJECTED", "reason": "signature mismatch"}
    try:
        event_doc = json.loads(body.decode("utf-8"))
        events = event_doc if isinstance(event_doc, list) else [event_doc]
        payments, settlements = recon_rows(events)
    except (ValueError, KeyError, TypeError) as exc:
        return 400, {"status": "REJECTED", "reason": f"bad payload: {type(exc).__name__}"}
    if not payments and not settlements:
        return 200, {"status": "IGNORED", "payments": 0, "settlements": 0}
    seen = _already_staged(staging_dir)
    payments = [p for p in payments if ("payment", p["payment_id"]) not in seen]
    settlements = [s for s in settlements if ("settlement", s["settlement_id"]) not in seen]
    if not payments and not settlements:
        return 200, {"status": "NOTHING_NEW", "payments": 0, "settlements": 0}
    digest = hashlib.sha256(body).hexdigest()[:16]
    stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
    path = stage_pending(staging_dir, f"razorpay_event_{stamp}_{digest}.json", ACTION_TYPE,
                         {"payments": payments, "settlements": settlements, "columns": {
                             "payments": PAYMENT_COLUMNS, "settlements": SETTLEMENT_COLUMNS}})
    return 200, {"status": PENDING, "payments": len(payments), "settlements": len(settlements), "proposal": path.name}


EXPORT_DIR = REPO_ROOT / "data" / "razorpay_recon_input"
RECEIPTS_PATH = REPO_ROOT / "data" / "razorpay_export_receipts.json"
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
EXPORT_STATUS = "APPROVED"


def _approved_payloads(staging_dir: Path) -> tuple[list[tuple[str, str, dict]], int]:
    """(file name, payload hash, payload) for APPROVED RAZORPAY_EVENT_IMPORT records, plus a count of the records skipped
    for any other status. PENDING and REJECTED records are never read into an export."""
    approved: list[tuple[str, str, dict]] = []
    skipped = 0
    if not staging_dir.exists():
        return approved, skipped
    for path in sorted(staging_dir.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("action_type") != ACTION_TYPE:
            continue
        if record.get("status") != EXPORT_STATUS:
            skipped += 1
            continue
        approved.append((path.name, str(record.get("payload_hash", "")), record.get("payload") or {}))
    return approved, skipped


def _csv_text(columns: list[str], rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def export_approved(staging_dir: Path, export_dir: Path, period: str, receipts_path: Path,
                    audit_path: Path | None = None) -> dict:
    """Write the reconciler's input CSVs from APPROVED proposals only (D8). Each payment_id and settlement_id is exported
    once: the receipts file keeps the exported rows and the source proposals, so a repeat run adds nothing. Local files
    only: nothing is posted to ERPNext, the bank or Razorpay."""
    if not PERIOD_RE.match(period):
        raise ValueError(f"period must be YYYY-MM, got {period!r}")
    approved, skipped_status = _approved_payloads(staging_dir)
    counts = {"added_payments": 0, "added_settlements": 0, "skipped_duplicate": 0, "skipped_out_of_period": 0}

    def mutate(state: dict) -> dict:
        periods = state.setdefault("periods", {})
        book = periods.setdefault(period, {"payments": {}, "settlements": {}, "source_files": {}})
        for name, digest, payload in approved:
            key = f"{name}:{digest}"
            if key in book["source_files"]:
                continue
            for row in payload.get("payments", []):
                pid = str(row.get("payment_id", "")).strip()
                if not pid:
                    continue
                if pid in book["payments"]:
                    counts["skipped_duplicate"] += 1
                elif not str(row.get("captured_at", "")).startswith(period):
                    counts["skipped_out_of_period"] += 1
                else:
                    book["payments"][pid] = {c: str(row.get(c, "")) for c in PAYMENT_COLUMNS}
                    counts["added_payments"] += 1
            for row in payload.get("settlements", []):
                sid = str(row.get("settlement_id", "")).strip()
                if not sid:
                    continue
                if sid in book["settlements"]:
                    counts["skipped_duplicate"] += 1
                elif not str(row.get("settled_on", "")).startswith(period):
                    counts["skipped_out_of_period"] += 1
                else:
                    book["settlements"][sid] = {c: str(row.get(c, "")) for c in SETTLEMENT_COLUMNS}
                    counts["added_settlements"] += 1
            book["source_files"][key] = {"exported_at": datetime.now(IST).isoformat()}
        return {"payments": sorted(book["payments"].values(), key=lambda r: (r["captured_at"], r["payment_id"])),
                "settlements": sorted(book["settlements"].values(), key=lambda r: (r["settled_on"], r["settlement_id"]))}

    rows = locked_update_json(receipts_path, {}, mutate)
    export_dir.mkdir(parents=True, exist_ok=True)
    pay_path = export_dir / f"razorpay_payments_{period}.csv"
    set_path = export_dir / f"razorpay_settlements_{period}.csv"
    atomic_write_text(pay_path, _csv_text(PAYMENT_COLUMNS, rows["payments"]))
    atomic_write_text(set_path, _csv_text(SETTLEMENT_COLUMNS, rows["settlements"]))
    added = counts["added_payments"] + counts["added_settlements"]
    result = {"status": "EXPORTED" if added else "NOTHING_NEW", "period": period, "approved_files": len(approved),
              "skipped_not_approved": skipped_status, **counts,
              "payments_in_file": len(rows["payments"]), "settlements_in_file": len(rows["settlements"]),
              "files": [pay_path.name, set_path.name], "output_dir": str(export_dir), "live_effect": "none"}
    if added:
        append_audit({"event": "razorpay_export_approved", "period": period,
                      "added_payments": counts["added_payments"], "added_settlements": counts["added_settlements"]},
                     audit_path)
    return result


def serve_live(secret: str, staging_dir: Path, host: str, port: int) -> None:  # pragma: no cover - needs a socket
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep request lines out of stdout
            return

        def do_GET(self):
            code = 200 if self.path == "/healthz" else 404
            self.send_response(code)
            self.end_headers()

        def do_POST(self):
            if self.path != PATH:
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > MAX_BODY_BYTES:
                self.send_response(413 if length > MAX_BODY_BYTES else 400)
                self.end_headers()
                return
            body = self.rfile.read(length)
            with lock:
                code, result = handle_delivery(body, self.headers.get(SIGNATURE_HEADER), secret, staging_dir)
            payload = json.dumps(result).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    ThreadingHTTPServer((host, port), Handler).serve_forever()


def run(argv: list[str] | None = None, *, env: dict | None = None) -> int:
    parser = argparse.ArgumentParser(description="Razorpay webhook receiver (dry-run default; --serve-live is gated).")
    parser.add_argument("--dry-run", action="store_true", help="Verify fixture deliveries and stage PENDING proposals (default).")
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--serve-live", action="store_true", help="Bind the local listener (needs OPALCOM_LIVE_ENABLED=1 and the secret).")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--live", action="store_true", help="Refused. Use --serve-live.")
    parser.add_argument("--export-approved", action="store_true",
                        help="Write the reconciler CSVs from APPROVED RAZORPAY_EVENT_IMPORT proposals only (local files).")
    parser.add_argument("--period", default=DEFAULT_PERIOD, help="With --export-approved: settlement period YYYY-MM.")
    parser.add_argument("--export-dir", type=Path, default=EXPORT_DIR)
    parser.add_argument("--receipts-path", type=Path, default=RECEIPTS_PATH)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": "use --serve-live with OPALCOM_LIVE_ENABLED=1 (CLAUDE.md §2A)"}, indent=2))
        return EXIT_REFUSED
    if args.export_approved:
        try:
            result = export_approved(args.staging_dir, args.export_dir, args.period, args.receipts_path)
        except ValueError as exc:
            print(json.dumps({"status": "INVALID", "reason": str(exc)}, indent=2))
            return EXIT_INVALID
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    if env is None:
        load_env(REPO_ROOT / ".env")
        env = dict(os.environ)

    if args.serve_live:
        secret = str(env.get("RAZORPAY_WEBHOOK_SECRET", "")).strip()
        if not live_enabled(True):
            print(json.dumps({"status": "REFUSED", "reason": "serve-live refused: OPALCOM_LIVE_ENABLED=1 is required"}, indent=2))
            return EXIT_REFUSED
        if not secret or is_placeholder(secret):
            print(json.dumps({"status": "REFUSED", "reason": "serve-live refused: RAZORPAY_WEBHOOK_SECRET is missing or a placeholder"}, indent=2))
            return EXIT_REFUSED
        print(json.dumps({"status": "LISTENING", "host": args.host, "port": args.port, "path": PATH}, indent=2))
        serve_live(secret, args.staging_dir, args.host, args.port)
        return 0

    fixture = json.loads(args.fixture.read_text(encoding="utf-8"))
    results = []
    for index, delivery in enumerate(fixture.get("deliveries", []), start=1):
        body = str(delivery["body"]).encode("utf-8")
        code, result = handle_delivery(body, delivery.get("signature"), FIXTURE_SECRET, args.staging_dir)
        results.append({"delivery": index, "http_status": code, **result})
    summary = {"mode": "dry-run", "secret_source": "fixture", "deliveries": len(results), "results": results,
               "rejected": sum(1 for r in results if r["http_status"] == 401)}
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
