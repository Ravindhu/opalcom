"""1-tap Telegram approval bot for staged proposals (build spec §5).

Commands: /pending, /approve <ID>, /reject <ID>, plus inline buttons (callback data approve:<ID> or reject:<ID>).
Only PENDING records change, and only to APPROVED or REJECTED (approval_store.decide). Approval changes status
only. Execution is a separate, explicit, audited step (sync_shiprocket --mode book, and similar).

Security
- Fail closed. Commands are accepted only from TELEGRAM_CHAT_ID AND from a user listed in
  TELEGRAM_ALLOWED_USER_IDS (comma-separated). An empty allowlist refuses everyone. Other senders get a refusal
  and nothing changes.
- IDs are validated as safe file names, so no path traversal is possible.
- Each update_id is processed once. The state file records the last ID and recent IDs, so a replayed update
  does nothing.
- The audit log records timestamp, Telegram user ID, command, file and transition. Message text is not logged.

Modes
- dry-run (default): reads updates from --updates-file (committed fixture) and prints the replies. No network.
- live (--live, OPALCOM_LIVE_ENABLED=1): long-polls getUpdates and sends replies. Credentials are required.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from approval_store import PENDING, ApprovalError, decide, load_record, locked_update_json, require_live, safe_name
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from send_digest import is_placeholder

HERE = Path(__file__).resolve().parent
STATE_PATH = REPO_ROOT / "data" / "telegram_state.json"
FIXTURE = REPO_ROOT / "scripts" / "tests" / "fixtures" / "telegram_updates_sample.json"
API = "https://api.telegram.org/bot{token}/{method}"
RECENT_LIMIT = 500
EXIT_REFUSED = 3


class BotError(RuntimeError):
    pass


def allowed_users(env: dict) -> set[str]:
    raw = env.get("TELEGRAM_ALLOWED_USER_IDS", "")
    return {u.strip() for u in raw.split(",") if u.strip().isdigit()}


def parse_command(text: str) -> tuple[str, str]:
    parts = (text or "").strip().split(maxsplit=1)
    if not parts:
        return "", ""
    cmd = parts[0].split("@")[0].lower()
    return cmd, (parts[1].strip() if len(parts) > 1 else "")


def list_pending(staging_dir: Path) -> list[dict]:
    rows = []
    for path in sorted(staging_dir.glob("*.json")):
        try:
            record = load_record(path)
        except (ValueError, ApprovalError, OSError):
            continue
        if record.get("status") == PENDING:
            rows.append({"id": path.stem, "action_type": record.get("action_type", "")})
    return rows


def _target(staging_dir: Path, raw_id: str) -> Path:
    path = staging_dir / (safe_name(raw_id, "ID") + ".json")
    if not path.is_file():
        raise BotError("no staged proposal with that ID")
    return path


def handle_update(update: dict, *, staging_dir: Path, chat_id: str, users: set[str]) -> dict:
    """Process one update. Returns {'update_id', 'reply', 'action', 'chat_id', 'callback_id'}. No I/O."""
    uid = update.get("update_id")
    callback = update.get("callback_query")
    if callback:
        sender = str((callback.get("from") or {}).get("id", ""))
        chat = str(((callback.get("message") or {}).get("chat") or {}).get("id", ""))
        command, arg = (callback.get("data") or "").partition(":")[0], (callback.get("data") or "").partition(":")[2]
        command = {"approve": "/approve", "reject": "/reject"}.get(command, "")
        reply_chat, callback_id = chat, callback.get("id")
    else:
        message = update.get("message") or {}
        sender = str((message.get("from") or {}).get("id", ""))
        chat = str((message.get("chat") or {}).get("id", ""))
        command, arg = parse_command(message.get("text", ""))
        reply_chat, callback_id = chat, None
    base = {"update_id": uid, "chat_id": reply_chat, "callback_id": callback_id}
    if chat != chat_id or sender not in users:
        return {**base, "reply": "Not authorised.", "action": "REFUSED_UNAUTHORISED"}
    if command == "/pending":
        rows = list_pending(staging_dir)
        text = "No pending proposals." if not rows else "Pending:\n" + "\n".join(f"{r['id']} ({r['action_type']})" for r in rows)
        return {**base, "reply": text, "action": "LISTED"}
    if command in ("/approve", "/reject") and arg:
        new_status = "APPROVED" if command == "/approve" else "REJECTED"
        try:
            path = _target(staging_dir, arg)
            result = decide(path, new_status, actor_id=sender, actor_name="telegram")
        except (BotError, ApprovalError) as exc:
            return {**base, "reply": f"Not done: {exc}", "action": "REFUSED"}
        reply = f"{new_status}: {path.stem}" if result["changed"] else f"No change: {result['reason']}"
        return {**base, "reply": reply, "action": new_status if result["changed"] else "NO_CHANGE", "file": path.name}
    return {**base, "reply": "Commands: /pending, /approve <ID>, /reject <ID>", "action": "HELP"}


def process_updates(updates: list[dict], *, staging_dir: Path, chat_id: str, users: set[str], state_path: Path) -> dict:
    def seen_filter(state: dict) -> list[dict]:
        last = int(state.get("last_update_id", 0))
        recent = set(state.get("recent_update_ids", []))
        first_by_id: dict[int, dict] = {}
        for u in updates:
            uid = u.get("update_id")
            if isinstance(uid, int) and uid > last and uid not in recent and uid not in first_by_id:
                first_by_id[uid] = u  # one batch can repeat an update; only its first copy counts
        return list(first_by_id.values())

    fresh = locked_update_json(state_path, {"last_update_id": 0, "recent_update_ids": []}, seen_filter)
    replies, duplicates = [], len(updates) - len(fresh)
    for update in sorted(fresh, key=lambda u: u["update_id"]):
        result = handle_update(update, staging_dir=staging_dir, chat_id=chat_id, users=users)
        replies.append(result)
        _audit_update(update, result)

    def commit(state: dict):
        ids = [u["update_id"] for u in fresh]
        if ids:
            state["last_update_id"] = max(int(state.get("last_update_id", 0)), max(ids))
            state["recent_update_ids"] = (list(state.get("recent_update_ids", [])) + ids)[-RECENT_LIMIT:]
        return state

    locked_update_json(state_path, {"last_update_id": 0, "recent_update_ids": []}, commit)
    return {"processed": len(replies), "duplicates_skipped": duplicates, "replies": replies}


def _audit_update(update: dict, result: dict) -> None:
    from approval_store import append_audit  # noqa: PLC0415
    append_audit({"event": "telegram_command", "update_id": update.get("update_id"), "action": result["action"],
                  "file": result.get("file"), "actor_user_id": str((update.get("message") or update.get("callback_query") or {})
                                                                    .get("from", {}).get("id", ""))})


def telegram_call(token: str, method: str, payload: dict) -> dict:
    url = API.format(token=token, method=method)
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not body.get("ok"):
        raise BotError("Telegram answered ok=false")
    return body


def send_replies(replies: list[dict], token: str) -> int:
    sent = 0
    for r in replies:
        if r.get("callback_id"):
            telegram_call(token, "answerCallbackQuery", {"callback_query_id": r["callback_id"], "text": r["reply"][:180]})
        telegram_call(token, "sendMessage", {"chat_id": r["chat_id"], "text": r["reply"][:4000]})
        sent += 1
    return sent


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Telegram approve / reject bot for staged proposals (status change only).")
    parser.add_argument("--updates-file", type=Path, default=FIXTURE, help="dry-run: JSON list of Telegram updates")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--state", type=Path, default=STATE_PATH)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        env = dict(os.environ)
        users = allowed_users(env)
        chat_id = env.get("TELEGRAM_CHAT_ID", "")
        if args.live:
            if args.dry_run:
                raise BotError("choose one: --dry-run or --live")
            require_live(True)
            token = env.get("TELEGRAM_BOT_TOKEN", "")
            if is_placeholder(token) or is_placeholder(chat_id):
                raise BotError("Telegram credentials are blank or placeholders; set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
            body = telegram_call(token, "getUpdates", {"timeout": 0, "allowed_updates": ["message", "callback_query"]})
            updates = body.get("result", [])
        else:
            token = None
            updates = json.loads(args.updates_file.read_text(encoding="utf-8"))
        if not users:
            raise BotError("TELEGRAM_ALLOWED_USER_IDS is empty; no one is authorised (fail closed)")
        result = process_updates(updates, staging_dir=args.staging_dir, chat_id=chat_id, users=users, state_path=args.state)
        if args.live:
            result["sent"] = send_replies(result["replies"], token)
    except (BotError, ApprovalError, OSError, ValueError, KeyError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    result.update({"status": "OK", "dry_run": not args.live, "generated_at": now_ist().isoformat()})
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
