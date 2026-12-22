"""Auto-fetch marketplace reports, CHA / bank export documents and Chinese proforma invoices from email.

Dry run (default): reads the committed fake mailbox in scripts/tests/fixtures/email_attachments/.
It does not connect to IMAP, saves no attachment and does not touch the ledger. It reports what would be
routed, and runs the export-document parser in dry-run mode.

Live (--live with OPALCOM_LIVE_ENABLED=1): connects to IMAP with IMAP_HOST, IMAP_USER and IMAP_APP_PASSWORD.
It uses BODY.PEEK and read-only SELECT, so no message is marked as read or changed on the server. It saves
routed attachments and updates data/processed_emails.json.

Idempotency: a message ID already in the ledger is skipped, and so is an attachment whose SHA-256 is already
in the ledger. The ledger is guarded by an fcntl lock and written atomically. An interrupted run can be
rerun: the attachment is rewritten with the same content, and the parser output is keyed by stable doc IDs.

Safety: file names are reduced to a safe basename. Only the extensions in the route config are saved.
Nothing is sent back to the mail server. Credentials are never logged. Errors record the exception class only.
"""
from __future__ import annotations

import argparse
import email
import hashlib
import imaplib
import json
import os
import re
import subprocess
import sys
from email.header import decode_header, make_header
from email.utils import parseaddr
from pathlib import Path
from typing import Callable

from approval_store import ApprovalError, atomic_write_bytes, atomic_write_json, file_lock, read_json, require_live
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from send_digest import is_placeholder

HERE = Path(__file__).resolve().parent
ROUTES_PATH = HERE / "config" / "email_routes.json"
LEDGER_PATH = REPO_ROOT / "data" / "processed_emails.json"
FIXTURE_DIR = HERE / "tests" / "fixtures" / "email_attachments"
ALLOWED_EXTENSIONS = ("csv", "xlsx", "pdf", "txt")
EXIT_REFUSED = 3
SAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")

Loader = Callable[[dict, dict], bytes]
Runner = Callable[[Path, Path], dict]


class FetchError(RuntimeError):
    pass


def load_routes(path: Path = ROUTES_PATH) -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not config.get("routes"):
        raise FetchError("email route config has no routes")
    return config


def safe_basename(name: object) -> str:
    text = name if isinstance(name, str) else ""
    base = os.path.basename(text.replace("\\", "/")).strip()
    cleaned = SAFE_CHARS.sub("_", base).strip("._")
    if not cleaned:
        raise FetchError("attachment has no usable file name")
    return cleaned[:120]


def extension_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def route_attachment(sender: str, subject: str, filename: str, config: dict) -> dict | None:
    """First route whose conditions all hold, or None. Extension, sender and keyword must all match."""
    sender_l = (sender or "").lower()
    haystack = f"{subject or ''} {filename}".lower()
    ext = extension_of(filename)
    for rule in config["routes"]:
        if ext not in rule["extensions"]:
            continue
        if rule.get("sender_contains") and not any(s in sender_l for s in rule["sender_contains"]):
            continue
        if not any(k in haystack for k in rule["keywords"]):
            continue
        return rule
    return None


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def empty_ledger() -> dict:
    return {"messages": {}, "attachments": {}}


def read_ledger(path: Path) -> dict:
    with file_lock(path):
        ledger = read_json(path, empty_ledger())
    return ledger


def record_attachment(path: Path, message_id: str, digest: str, saved_to: str, category: str) -> None:
    """Persist one processed attachment under the lock. Safe to call again for the same attachment."""
    with file_lock(path):
        ledger = read_json(path, empty_ledger())
        ledger["attachments"][digest] = {"file": saved_to, "category": category, "message_id": message_id}
        msg = ledger["messages"].setdefault(message_id, {"processed_at": now_ist().isoformat(), "attachments": []})
        if digest not in msg["attachments"]:
            msg["attachments"].append(digest)
        atomic_write_json(path, ledger)


def process_messages(messages: list[dict], *, load_bytes: Loader, config: dict, ledger_path: Path, staging_dir: Path,
                     repo_root: Path, dry_run: bool, runner: Runner | None) -> dict:
    report: dict = {"messages": len(messages), "saved": [], "skipped": [], "errors": []}
    max_bytes = int(config.get("max_attachment_bytes", 25_000_000))
    ledger = read_ledger(ledger_path) if not dry_run else empty_ledger()
    seen_messages = set(ledger["messages"])
    seen_hashes = set(ledger["attachments"])

    for index, message in enumerate(messages):
        mid = message.get("message_id") if isinstance(message, dict) else None
        attachments = message.get("attachments") if isinstance(message, dict) else None
        if not isinstance(mid, str) or not mid.strip() or not isinstance(attachments, list):
            report["skipped"].append({"index": index, "status": "MALFORMED"})
            continue
        if mid in seen_messages:
            report["skipped"].append({"message_id": mid, "status": "DUPLICATE_MESSAGE"})
            continue
        seen_messages.add(mid)
        sender, subject = message.get("sender", ""), message.get("subject", "")
        for att in attachments:
            try:
                filename = safe_basename(att.get("filename") if isinstance(att, dict) else None)
            except FetchError as exc:
                report["errors"].append({"message_id": mid, "status": "BAD_FILENAME", "error": str(exc)})
                continue
            rule = route_attachment(sender, subject, filename, config)
            if rule is None:
                status = "UNROUTED" if extension_of(filename) in ALLOWED_EXTENSIONS else "UNSUPPORTED"
                report["skipped"].append({"message_id": mid, "file": filename, "status": status})
                continue
            try:
                data = load_bytes(message, att)
            except Exception as exc:  # partial failure: record, continue with the next attachment
                report["errors"].append({"message_id": mid, "file": filename, "status": "FETCH_FAILED", "error": type(exc).__name__})
                continue
            if len(data) > max_bytes:
                report["skipped"].append({"message_id": mid, "file": filename, "status": "TOO_LARGE"})
                continue
            digest = sha256(data)
            if digest in seen_hashes:
                report["skipped"].append({"message_id": mid, "file": filename, "status": "DUPLICATE_ATTACHMENT"})
                continue
            target = repo_root / rule["dest"] / f"{digest[:12]}_{filename}"
            saved_to = str(target.relative_to(repo_root))
            entry = {"message_id": mid, "file": filename, "category": rule["category"], "sha256": digest, "saved_to": saved_to}
            if dry_run:
                report["saved"].append({**entry, "dry_run": True, "would_run": rule.get("post")})
                continue
            try:
                atomic_write_bytes(target, data)
            except OSError as exc:
                report["errors"].append({"message_id": mid, "file": filename, "status": "WRITE_FAILED", "error": type(exc).__name__})
                continue
            entry["post"] = runner(target, staging_dir) if (rule.get("post") and runner) else None
            record_attachment(ledger_path, mid, digest, saved_to, rule["category"])
            seen_hashes.add(digest)
            report["saved"].append(entry)
    return report


def fixture_messages() -> list[dict]:
    return json.loads((FIXTURE_DIR / "messages.json").read_text(encoding="utf-8"))["messages"]


def fixture_loader(_message: dict, attachment: dict) -> bytes:
    path = FIXTURE_DIR / safe_basename(attachment.get("filename"))
    if not path.is_file():
        raise FetchError(f"fixture missing: {path.name}")
    return path.read_bytes()


def parse_doc_runner(dry_run: bool) -> Runner:
    def run(path: Path, staging_dir: Path) -> dict:
        cmd = [sys.executable, str(HERE / "export_doc_automation.py"), "--mode", "parse-doc",
               "--file", str(path), "--staging-dir", str(staging_dir)]
        if dry_run:
            cmd.append("--dry-run")
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        return {"exit": proc.returncode, "status": "OK" if proc.returncode == 0 else "PARSE_FAILED"}
    return run


def decode_text(value: object) -> str:
    try:
        return str(make_header(decode_header(str(value or ""))))
    except Exception:  # noqa: BLE001 - header decoding is best effort; never fail the run on it
        return str(value or "")


def fetch_imap(env: dict) -> list[dict]:
    host, user, password = env.get("IMAP_HOST", ""), env.get("IMAP_USER", ""), env.get("IMAP_APP_PASSWORD", "")
    if any(is_placeholder(v) for v in (host, user, password)):
        raise FetchError("IMAP settings are blank or placeholders; set IMAP_HOST, IMAP_USER, IMAP_APP_PASSWORD in .env")
    try:
        conn = imaplib.IMAP4_SSL(host, timeout=30)
        conn.login(user, password)
    except (imaplib.IMAP4.error, OSError) as exc:
        raise FetchError(f"IMAP connection failed: {type(exc).__name__}") from None
    messages: list[dict] = []
    try:
        conn.select("INBOX", readonly=True)
        _, data = conn.search(None, "UNSEEN")
        for num in (data[0].split() if data and data[0] else []):
            _, raw = conn.fetch(num, "(BODY.PEEK[])")
            msg = email.message_from_bytes(raw[0][1])
            attachments, parts = [], {}
            for part in msg.walk():
                filename = part.get_filename()
                payload = part.get_payload(decode=True)
                if filename and payload is not None:
                    key = f"att{len(attachments)}"
                    attachments.append({"filename": decode_text(filename), "_key": key})
                    parts[key] = payload
            messages.append({"message_id": (msg.get("Message-ID") or "").strip(),
                             "sender": parseaddr(msg.get("From", ""))[1],
                             "subject": decode_text(msg.get("Subject")),
                             "attachments": attachments, "_parts": parts})
    except (imaplib.IMAP4.error, OSError) as exc:
        raise FetchError(f"IMAP fetch failed: {type(exc).__name__}") from None
    finally:
        try:
            conn.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    return messages


def imap_loader(message: dict, attachment: dict) -> bytes:
    return message["_parts"][attachment["_key"]]


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Fetch and route email reports and export/China documents (dry-run by default).")
    parser.add_argument("--dry-run", action="store_true", help="Use committed fixtures. No IMAP, no writes.")
    parser.add_argument("--live", action="store_true", help="Connect to IMAP. Needs OPALCOM_LIVE_ENABLED=1.")
    parser.add_argument("--ledger", type=Path, default=LEDGER_PATH)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--routes", type=Path, default=ROUTES_PATH)
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        if args.live and args.dry_run:
            raise FetchError("choose one: --dry-run or --live")
        config = load_routes(args.routes)
        if args.live:
            require_live(True)
            messages, loader, dry = fetch_imap(dict(os.environ)), imap_loader, False
        else:
            messages, loader, dry = fixture_messages(), fixture_loader, True
        report = process_messages(messages, load_bytes=loader, config=config, ledger_path=args.ledger,
                                  staging_dir=args.staging_dir, repo_root=REPO_ROOT, dry_run=dry,
                                  runner=parse_doc_runner(dry))
    except (FetchError, ApprovalError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    report.update({
        "mode": "dry-run" if dry else "live", "dry_run": dry, "generated_at": now_ist().isoformat(),
        "status": "PARTIAL" if report["errors"] else "OK",
        "ledger": None if dry else str(args.ledger),
    })
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
