"""WhatsApp Business Cloud API template payloads and inbound intent drafts (dry-run). Builds template payloads from
ERPNext order and Shiprocket tracking events, parses inbound webhook messages into intents, and stages drafted replies
and support tickets under D8.

Dry-run only. Nothing is sent to WhatsApp, Chatwoot or ERPNext. Every template and draft waits for promoter approval
(status PENDING). --live exits 3 (CLAUDE.md §2A, D8).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import stage_pending  # noqa: E402
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from gst_filing_prep import write_json  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live send is not built: WhatsApp messages, Chatwoot and ERPNext tickets stay refused (CLAUDE.md §2A, D8)."
RULES_PATH = REPO_ROOT / "scripts" / "config" / "whatsapp_templates.json"
FIXTURE_DIR = REPO_ROOT / "scripts" / "tests" / "fixtures" / "growth_ops" / "whatsapp"
STAGING_ROOT = DEFAULT_STAGING_DIR
REPLY_DRAFTS = {
    "REATTEMPT_DELIVERY": "Hi {name}, thank you for letting us know. We have noted your request to reattempt delivery. "
                          "Our team will confirm the next delivery slot with you shortly.",
    "ADDRESS_UPDATE": "Hi {name}, thank you for the update. We have passed your new address details to our team for "
                      "verification before the next delivery attempt.",
    "RETURN_REQUEST": "Hi {name}, we are sorry to hear about the issue. Our support team will review your request and "
                      "reply with the next steps.",
    "B2B_BULK_QUOTE": "Hi {name}, thank you for your enquiry about bulk orders. Our sales team will share a quote with you.",
    "UNCLASSIFIED": "Hi {name}, thank you for your message. Our team will reply shortly.",
}


class WhatsAppError(RuntimeError):
    pass


def load_rules(path: Path = RULES_PATH) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8"))
    if rules.get("status") != STATUS:
        raise WhatsAppError("template rules status must be PENDING")
    return rules


def normalise_phone(raw: str) -> tuple[str, bool]:
    digits = re.sub(r"\D", "", raw or "")
    return digits, bool(re.fullmatch(r"91\d{10}", digits))


def template_payload(event: dict, rules: dict) -> dict:
    spec = rules["event_templates"].get(event["event"])
    if spec is None:
        raise WhatsAppError(f"no template for event {event['event']!r}")
    digits, valid = normalise_phone(event.get("customer_phone", ""))
    values = {"first_name": event.get("customer_first_name", "Customer"), "order_id": event.get("order_id", ""),
              "amount_inr": event.get("amount_inr", ""), "courier": event.get("courier", ""),
              "awb": event.get("awb", ""), "eta": event.get("eta", "")}
    body = [{"type": "text", "text": str(values[p])} for p in spec["params"]]
    payload = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": digits, "type": "template",
               "template": {"name": spec["template"], "language": {"code": "en"},
                            "components": [{"type": "body", "parameters": body}]}}
    return {"event": event["event"], "order_id": event.get("order_id", ""), "template": spec["template"],
            "phone_valid": valid, "status": STATUS, "payload": payload,
            "review_flags": [] if valid else ["PHONE_NOT_INDIA_12_DIGIT"]}


def classify_text(text: str, rules: dict) -> tuple[str, str]:
    lowered = text.lower()
    for rule in rules["intent_rules"]:  # ordered: first match wins
        if re.search(rule["pattern"], lowered):
            return rule["intent"], rule["priority"]
    return "UNCLASSIFIED", "LOW"


def parse_inbound(webhook: dict, rules: dict) -> list[dict]:
    drafts = []
    for entry in webhook.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c.get("wa_id"): c.get("profile", {}).get("name", "") for c in value.get("contacts", [])}
            for msg in value.get("messages", []):
                if msg.get("type") != "text":
                    continue
                text = msg.get("text", {}).get("body", "")
                intent, priority = classify_text(text, rules)
                name = names.get(msg.get("from"), "") or "there"
                drafts.append({
                    "message_id": msg.get("id", ""), "from_phone": msg.get("from", ""), "customer_name": name,
                    "intent": intent, "priority": priority, "status": STATUS,
                    "reply_draft": REPLY_DRAFTS[intent].format(name=name),
                    "ticket": {"doctype": "Issue", "subject": f"WhatsApp {intent}", "priority": priority,
                               "status": "Open", "description": text, "custom_intent": intent, "_status": STATUS,
                               "_schema": "UNVERIFIED: ERPNext Issue field names not checked against a staging site"},
                })
    return drafts


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WhatsApp template payloads and inbound intent drafts (dry-run).")
    parser.add_argument("--dry-run", action="store_true", help="Build and stage PENDING drafts (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: no WhatsApp, Chatwoot or ERPNext sends.")
    parser.add_argument("--events", type=Path, default=FIXTURE_DIR / "events.json")
    parser.add_argument("--inbound", type=Path, default=FIXTURE_DIR / "inbound_webhook.json")
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    parser.add_argument("--staging-dir", type=Path, default=None,
                        help="Optional approval queue: also stage the drafts as one PENDING WHATSAPP_NDR_DRAFTS record (D8).")
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    rules = load_rules()
    templates = [template_payload(e, rules) for e in json.loads(args.events.read_text(encoding="utf-8"))]
    drafts = parse_inbound(json.loads(args.inbound.read_text(encoding="utf-8")), rules)
    packet = {"packet": "whatsapp_support", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run",
              "live_effect": "none",
              "warnings": ["Nothing is sent. Every template and reply draft needs promoter approval (D8).",
                           *rules["unverified_items"]],
              "outbound_templates": templates, "inbound_drafts": drafts,
              "intent_counts": {i: sum(1 for d in drafts if d["intent"] == i) for i in sorted({d["intent"] for d in drafts})}}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"whatsapp_support_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    staged = None
    if args.staging_dir is not None and (templates or drafts):
        body = json.dumps(packet, sort_keys=True, default=str).encode("utf-8")
        stamp = now_ist().strftime("%Y%m%d-%H%M%S-%f")
        staged = stage_pending(args.staging_dir, f"whatsapp_ndr_{stamp}_{hashlib.sha256(body).hexdigest()[:12]}.json",
                               "WHATSAPP_NDR_DRAFTS", packet).name
    print(json.dumps({"status": STATUS, "packet": str(path), "templates": len(templates), "drafts": len(drafts),
                      "intents": packet["intent_counts"], "staged": staged}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
