"""Deliver the 08:00 IST CEO Digest to Telegram (CLAUDE.md §2C; DESIGN digest rules).

Rules
- Sends only when the run is live (not --dry-run) AND TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID
  are real values (not blank, not CHANGE_ME / your_ placeholders).
- Otherwise the formatted Telegram payload is written to data/staging_approvals/last_digest.txt
  and the run does not fail.
- Errors record only the exception class. The bot token is part of the request URL, so it
  must never reach a log or an error message (AGENTS.md §4).
- A digest is a notification. It moves no money and changes no price, stock, listing or PO.
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable

from common import DEFAULT_STAGING_DIR, now_ist

DEFAULT_DIGEST_FILE = DEFAULT_STAGING_DIR / "last_digest.txt"
PLACEHOLDER_PREFIXES = ("change_me", "your_")
TELEGRAM_MAX_CHARS = 4096

Sender = Callable[[str, dict], None]


def is_placeholder(value: str | None) -> bool:
    text = (value or "").strip()
    return not text or text.lower().startswith(PLACEHOLDER_PREFIXES)


def format_payload(chat_id: str, lines: list[str], when: datetime) -> dict:
    header = f"CEO Digest {when:%d %b %Y, %H:%M} IST"
    text = "\n".join([header, *lines])[:TELEGRAM_MAX_CHARS]
    return {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}


def telegram_post(token: str, payload: dict) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        body = json.loads(response.read().decode("utf-8"))
    if not body.get("ok"):
        raise RuntimeError("Telegram answered ok=false")


def deliver(
    lines: list[str],
    *,
    dry_run: bool,
    token: str | None = None,
    chat_id: str | None = None,
    sender: Sender = telegram_post,
    digest_file: Path = DEFAULT_DIGEST_FILE,
    when: datetime | None = None,
) -> dict:
    when = when or now_ist()
    token = token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")
    payload = format_payload(chat_id or "<unset>", lines, when)

    digest_file.parent.mkdir(parents=True, exist_ok=True)
    digest_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    logged = str(digest_file)

    if dry_run:
        return {"status": "LOGGED", "reason": "dry-run", "file": logged}
    if is_placeholder(token) or is_placeholder(chat_id):
        return {"status": "LOGGED", "reason": "Telegram credentials are blank or placeholders", "file": logged}
    try:
        sender(token, payload)
    except Exception as exc:  # record the class only: the URL contains the bot token
        return {"status": "SEND_FAILED", "error": type(exc).__name__, "file": logged}
    return {"status": "SENT", "file": logged}
