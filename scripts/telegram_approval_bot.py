"""Telegram inline approval packets with digest-bound buttons (roadmap §6.3). D8 gated, D9 aware.

What this adds over scripts/telegram_approver.py (which handles /approve, /reject and the replay state):
- Renders a staged PENDING packet as a short message with Approve / Reject / Hold buttons.
- Each button carries the packet's payload digest (first 16 hex of SHA-256). A button from an older version of a packet
  is refused as STALE. A payload changed after staging is refused as TAMPERED (its hash no longer matches).
- Refuses any packet that is CA-locked (D9): a payload or record with a ca_verified key that is not true. Such a packet
  cannot be approved or rejected from Telegram. Hold is allowed, because it changes nothing.
- Callback data is at most 64 bytes (Telegram limit). A packet name too long for that gets no buttons.

Modes
- default (dry-run): renders packets and replays --callbacks-file. It only reports the decisions it would make
  (WOULD_APPROVE, WOULD_REJECT, HELD, REFUSED_*). It writes nothing and makes no network call.
- --poll-once --live: reads callback updates from Telegram and applies decisions through approval_store.decide().
  Requires --live AND OPALCOM_LIVE_ENABLED=1 AND TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID / TELEGRAM_ALLOWED_USER_IDS.
- --send-pending --live: sends the rendered PENDING packets to the chat, with buttons. Same gates.

Security: fail closed. The sender must be in the allowlist and the chat must match TELEGRAM_CHAT_ID. Message text is
not logged. Secret-looking keys are masked in messages. Packet payloads are shown as short summaries only.
Exit codes: 0 ok, 3 refused by a gate.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import safe_pause  # noqa: E402
from approval_store import (APPROVED, PENDING, REJECTED, ApprovalError, append_audit, atomic_write_json, decide,  # noqa: E402
                            live_enabled, load_record, locked_update_json, require_live, safe_name)
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist, payload_hash  # noqa: E402
from send_digest import is_placeholder  # noqa: E402
from telegram_approver import allowed_users, telegram_call  # noqa: E402

EXIT_REFUSED = 3
DIGEST_CHARS = 16
CALLBACK_MAX_BYTES = 64
STATE_PATH = REPO_ROOT / "data" / "telegram_approval_state.json"
SECRETISH = re.compile(r"secret|token|key|password|pass|credential", re.IGNORECASE)
ACTIONS = {"approve": APPROVED, "reject": REJECTED}
CALLBACK_RE = re.compile(r"^(approve|reject|hold):([0-9a-f]{16}):([A-Za-z0-9][A-Za-z0-9._-]{0,119})$")
DIGEST_ID_RE = re.compile(r"^digest-\d{8}$")
DIGEST_CALLBACK_RE = re.compile(r"^ack:([0-9a-f]{16}):(digest-\d{8})$")
DIGESTS_SUBDIR = "digests"  # kept out of the approval queue, which reads only the top level of the staging folder
LIVE_REFUSAL = "Telegram live actions refused: pass --live and set OPALCOM_LIVE_ENABLED=1 with TELEGRAM credentials in .env (D8)."


class BotError(RuntimeError):
    pass


def is_ca_locked(record: dict) -> bool:
    """D9: a tax or CA-reviewed packet is locked when it carries a ca_verified key that is not true."""
    for scope in (record, record.get("payload") or {}):
        if isinstance(scope, dict) and "ca_verified" in scope and scope["ca_verified"] is not True:
            return True
    return False


def digest_of(record: dict) -> str:
    return str(record["payload_hash"])[:DIGEST_CHARS]


def _summary_lines(payload: object, limit: int = 8) -> list[str]:
    if not isinstance(payload, dict):
        return ["(see file)"]
    lines = []
    for key, value in payload.items():
        if key.startswith("_") or SECRETISH.search(key):
            continue
        if isinstance(value, (dict, list)):
            lines.append(f"{key}: (detail in file)")
        else:
            lines.append(f"{key}: {str(value)[:80]}")
        if len(lines) == limit:
            break
    return lines


def render_packet(packet_id: str, record: dict) -> dict:
    """Message text plus inline keyboard for one packet. Pure: no I/O."""
    safe_name(packet_id, "packet_id")
    status = record.get("status")
    text = [f"Approval packet: {packet_id}", f"Type: {record.get('action_type')}", f"Status: {status}",
            f"Created: {record.get('created_at', '')[:19]}", "Summary:"]
    text += [f"  {line}" for line in _summary_lines(record.get("payload"))]
    buttons: list[dict] = []
    if status != PENDING:
        text.append(f"No buttons: status is {status}.")
    elif is_ca_locked(record):
        text.append("D9: CA sign-off required. Cannot be approved or rejected from Telegram (see the packet file).")
    else:
        digest = digest_of(record)
        row = []
        for action, label in (("approve", "Approve"), ("reject", "Reject"), ("hold", "Hold")):
            data = f"{action}:{digest}:{packet_id}"
            if len(data.encode("utf-8")) > CALLBACK_MAX_BYTES:
                text.append("Buttons omitted: packet name too long for a Telegram button.")
                row = []
                break
            row.append({"text": label, "callback_data": data})
        if row:
            buttons = [row]
    return {"packet_id": packet_id, "text": "\n".join(text), "reply_markup": {"inline_keyboard": buttons}}


def parse_callback(data: str) -> tuple[str, str, str]:
    match = CALLBACK_RE.match(data or "")
    if not match:
        raise BotError("callback data is malformed")
    return match.group(1), match.group(2), match.group(3)


def digest_hash(digest_id: str, lines: list[str]) -> str:
    """SHA-256 over the digest id and its exact lines. The acknowledge button carries the first 16 hex characters."""
    body = json.dumps({"digest_id": digest_id, "lines": list(lines)}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def stage_digest(digest_id: str, lines: list[str], staging_dir: Path) -> Path:
    """Store the digest content so a later Acknowledge can be checked against it. Writes only the digests subfolder."""
    if not DIGEST_ID_RE.match(digest_id or ""):
        raise BotError("digest id must look like digest-YYYYMMDD")
    path = staging_dir / DIGESTS_SUBDIR / f"{digest_id}.json"
    atomic_write_json(path, {"digest_id": digest_id, "lines": list(lines), "digest_hash": digest_hash(digest_id, lines),
                             "staged_at": now_ist().isoformat(timespec="seconds")})
    return path


def render_digest(digest_id: str, lines: list[str]) -> dict:
    """The digest message with one Acknowledge button. Pure: no I/O."""
    digest = digest_hash(digest_id, lines)[:DIGEST_CHARS]
    data = f"ack:{digest}:{digest_id}"
    if len(data.encode("utf-8")) > CALLBACK_MAX_BYTES:
        raise BotError("digest id too long for a button")
    return {"digest_id": digest_id, "text": "\n".join([f"Daily digest {digest_id}", *lines]),
            "reply_markup": {"inline_keyboard": [[{"text": "Acknowledge", "callback_data": data}]]}}


def handle_digest_ack(update: dict, *, staging_dir: Path, chat_id: str, users: set[str], apply: bool,
                      safe_state_path: Path | None = None, audit_path: Path | None = None) -> dict:
    """Acknowledge a digest. Records the promoter's timestamped receipt and resets the 48-hour D10 clock.
    It does not lift a pause: only an explicit resume does that. Dry-run writes nothing."""
    uid = update.get("update_id")
    cb = update.get("callback_query") or {}
    sender = str((cb.get("from") or {}).get("id", ""))
    chat = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
    base = {"update_id": uid, "callback_id": cb.get("id")}
    if not chat_id or chat != str(chat_id) or sender not in users:
        return {**base, "action": "REFUSED_UNAUTHORISED", "reply": "Not authorised."}
    match = DIGEST_CALLBACK_RE.match(cb.get("data", "") or "")
    if not match:
        return {**base, "action": "REFUSED_BAD_DATA", "reply": "Not done: acknowledge data is malformed."}
    digest_prefix, digest_id = match.group(1), match.group(2)
    path = staging_dir / DIGESTS_SUBDIR / f"{digest_id}.json"
    if not path.exists():
        return {**base, "action": "REFUSED_BAD_DATA", "reply": "Not done: unknown digest.", "digest_id": digest_id}
    record = json.loads(path.read_text(encoding="utf-8"))
    if digest_hash(digest_id, record.get("lines", [])) != record.get("digest_hash") or \
            not record.get("digest_hash", "").startswith(digest_prefix):
        return {**base, "action": "REFUSED_TAMPERED", "reply": "Not done: digest content changed.", "digest_id": digest_id}
    if not apply:
        return {**base, "action": "WOULD_ACKNOWLEDGE", "reply": f"Would acknowledge {digest_id}", "digest_id": digest_id}
    result = safe_pause.acknowledge(sender, safe_state_path, audit_path=audit_path)
    return {**base, "action": "ACKNOWLEDGED", "reply": f"Acknowledged {digest_id}", "digest_id": digest_id,
            "acknowledged_at": result["acknowledged_at"]}


def handle_callback(update: dict, *, staging_dir: Path, chat_id: str, users: set[str], apply: bool,
                    audit_path: Path | None = None, safe_state_path: Path | None = None) -> dict:
    """Decide one callback update. apply=False is a dry run: nothing is written.

    Order of checks: sender and chat, callback format, file name, payload hash (TAMPERED), digest on the button
    (STALE), CA lock (D9), status (NO_CHANGE). Only then is a decision made.
    """
    if str((update.get("callback_query") or {}).get("data", "")).startswith("ack:"):
        return handle_digest_ack(update, staging_dir=staging_dir, chat_id=chat_id, users=users, apply=apply,
                                 safe_state_path=safe_state_path, audit_path=audit_path)
    uid = update.get("update_id")
    cb = update.get("callback_query") or {}
    sender = str((cb.get("from") or {}).get("id", ""))
    chat = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
    base = {"update_id": uid, "callback_id": cb.get("id")}
    if not chat_id or chat != str(chat_id) or sender not in users:
        return {**base, "action": "REFUSED_UNAUTHORISED", "reply": "Not authorised."}
    try:
        verb, digest, packet_id = parse_callback(cb.get("data", ""))
    except BotError:
        return {**base, "action": "REFUSED_BAD_DATA", "reply": "Not done: button data is malformed."}
    path = staging_dir / packet_id
    try:
        record = load_record(path)
    except (OSError, ApprovalError, ValueError):
        return {**base, "action": "REFUSED_BAD_DATA", "reply": "Not done: packet not found.", "file": packet_id}
    if payload_hash(record.get("payload")) != record.get("payload_hash"):
        return {**base, "action": "REFUSED_TAMPERED", "reply": "Not done: packet changed after it was staged.", "file": packet_id}
    if digest != digest_of(record):
        return {**base, "action": "REFUSED_STALE", "reply": "Not done: this button is from an older version. Ask for a fresh packet.", "file": packet_id}
    if verb == "hold":
        if apply:
            append_audit({"event": "telegram_hold", "file": packet_id, "actor_id": sender}, audit_path)
        return {**base, "action": "HELD", "reply": f"Held: {packet_id}", "file": packet_id}
    if is_ca_locked(record):
        return {**base, "action": "REFUSED_CA_LOCKED", "reply": "Not done: CA sign-off required (D9).", "file": packet_id}
    if record.get("status") != PENDING:
        return {**base, "action": "NO_CHANGE", "reply": f"No change: status is {record.get('status')}.", "file": packet_id}
    new_status = ACTIONS[verb]
    if not apply:
        return {**base, "action": f"WOULD_{new_status}", "reply": f"Would set {new_status}: {packet_id}", "file": packet_id}
    result = decide(path, new_status, actor_id=sender, actor_name="telegram", audit_path=audit_path)
    action = new_status if result["changed"] else "NO_CHANGE"
    return {**base, "action": action, "reply": f"{new_status}: {packet_id}" if result["changed"] else f"No change: {result['reason']}",
            "file": packet_id}


def load_packets(staging_dir: Path) -> list[tuple[str, dict]]:
    out = []
    for path in sorted(staging_dir.glob("*.json")):
        try:
            record = load_record(path)
        except (OSError, ApprovalError, ValueError):
            continue
        out.append((path.name, record))
    return out


def replay_fixture(callbacks: list[dict], *, staging_dir: Path, chat_id: str, users: set[str]) -> list[dict]:
    return [handle_callback(u, staging_dir=staging_dir, chat_id=chat_id, users=users, apply=False) for u in callbacks]


def poll_once(env: dict, staging_dir: Path, state_path: Path, audit_path: Path | None = None) -> dict:
    require_live(True)
    token, chat_id = env.get("TELEGRAM_BOT_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", "")
    if is_placeholder(token) or is_placeholder(chat_id):
        raise BotError("Telegram credentials are blank or placeholders; set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
    users = allowed_users(env)
    if not users:
        raise BotError("TELEGRAM_ALLOWED_USER_IDS is empty; no one is authorised (fail closed)")
    state = locked_update_json(state_path, {"last_update_id": 0}, lambda s: dict(s))
    offset = int(state.get("last_update_id", 0)) + 1
    body = telegram_call(token, "getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["callback_query"]})
    decisions, last = [], int(state.get("last_update_id", 0))
    for update in body.get("result", []):
        result = handle_callback(update, staging_dir=staging_dir, chat_id=chat_id, users=users, apply=True,
                                 audit_path=audit_path)
        decisions.append(result)
        if result.get("callback_id"):
            telegram_call(token, "answerCallbackQuery", {"callback_query_id": result["callback_id"],
                                                          "text": result["reply"][:180]})
        last = max(last, int(update.get("update_id", last)))

    def bump(s: dict) -> None:
        s["last_update_id"] = last
        s["updated_at"] = now_ist().isoformat(timespec="seconds")
    locked_update_json(state_path, {"last_update_id": 0}, lambda s: bump(s))
    return {"mode": "poll-once", "decisions": decisions}


def send_pending(env: dict, staging_dir: Path) -> dict:
    require_live(True)
    token, chat_id = env.get("TELEGRAM_BOT_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", "")
    if is_placeholder(token) or is_placeholder(chat_id):
        raise BotError("Telegram credentials are blank or placeholders; set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
    sent = 0
    for name, record in load_packets(staging_dir):
        if record.get("status") != PENDING:
            continue
        msg = render_packet(name, record)
        telegram_call(token, "sendMessage", {"chat_id": chat_id, "text": msg["text"], "reply_markup": msg["reply_markup"]})
        sent += 1
    return {"mode": "send-pending", "sent": sent}


def send_digest_live(env: dict, digest_id: str, lines: list[str], staging_dir: Path) -> dict:
    require_live(True)
    token, chat_id = env.get("TELEGRAM_BOT_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", "")
    if is_placeholder(token) or is_placeholder(chat_id):
        raise BotError("Telegram credentials are blank or placeholders; set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
    msg = render_digest(digest_id, lines)
    stage_digest(digest_id, lines, staging_dir)
    telegram_call(token, "sendMessage", {"chat_id": chat_id, "text": msg["text"], "reply_markup": msg["reply_markup"]})
    return {"mode": "send-digest", "digest_id": digest_id, "sent": True}


def run(argv: list[str] | None = None, *, env: dict | None = None, audit_path: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="Telegram approval packets with digest-bound buttons (dry-run default).")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--callbacks-file", type=Path, help="Dry-run: replay these callback updates (JSON list).")
    parser.add_argument("--chat-id", default=None, help="Dry-run chat id (default: TELEGRAM_CHAT_ID).")
    parser.add_argument("--allowed-user", action="append", default=None, help="Dry-run allowed user id (repeatable).")
    parser.add_argument("--poll-once", action="store_true", help="Live: apply pending button presses once.")
    parser.add_argument("--send-pending", action="store_true", help="Live: send PENDING packets with buttons.")
    parser.add_argument("--digest-file", type=Path, help="JSON {digest_id, lines} for --stage-digest or --send-digest.")
    parser.add_argument("--stage-digest", action="store_true", help="Dry-run: store the digest and print its message.")
    parser.add_argument("--send-digest", action="store_true", help="Live: send the digest with an Acknowledge button.")
    parser.add_argument("--live", action="store_true", help="Required with --poll-once or --send-pending.")
    parser.add_argument("--state-path", type=Path, default=STATE_PATH)
    args = parser.parse_args(argv)
    if env is None:
        load_env(REPO_ROOT / ".env")
        env = dict(os.environ)
    try:
        if args.stage_digest or args.send_digest:
            if not args.digest_file:
                parser.error("--stage-digest and --send-digest need --digest-file")
            spec = json.loads(args.digest_file.read_text(encoding="utf-8"))
            if args.send_digest:
                if not (args.live and live_enabled(True)):
                    print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
                    return EXIT_REFUSED
                result = send_digest_live(env, spec["digest_id"], spec["lines"], args.staging_dir)
            else:
                stored = stage_digest(spec["digest_id"], spec["lines"], args.staging_dir)
                result = {"mode": "dry-run", "staged": str(stored), "rendered": render_digest(spec["digest_id"], spec["lines"])}
        elif args.poll_once or args.send_pending:
            if not (args.live and live_enabled(True)):
                print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
                return EXIT_REFUSED
            result = poll_once(env, args.staging_dir, args.state_path, audit_path) if args.poll_once \
                else send_pending(env, args.staging_dir)
        else:
            chat_id = args.chat_id or env.get("TELEGRAM_CHAT_ID", "")
            users = set(args.allowed_user) if args.allowed_user is not None else allowed_users(env)
            packets = load_packets(args.staging_dir)
            rendered = [render_packet(name, rec) for name, rec in packets]
            decisions = []
            if args.callbacks_file:
                callbacks = json.loads(args.callbacks_file.read_text(encoding="utf-8"))
                decisions = replay_fixture(callbacks, staging_dir=args.staging_dir, chat_id=chat_id, users=users)
            result = {"mode": "dry-run", "rendered": rendered, "decisions": decisions}
    except (BotError, ApprovalError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run())
