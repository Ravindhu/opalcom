"""Gated Claude Haiku fallback for structured extraction (CLAUDE.md §2B; cost governor).

Used only when deterministic parsing cannot fill required fields. The gate refuses unless all of these hold:
- ANTHROPIC_API_KEY is real (blank or CHANGE_ME / placeholder values refuse);
- scripts/config/ai_pricing.json has complete claude-haiku-5-5 prices and usd_inr (null means refuse);
- the cost governor state is OK (not HALT_NON_CRITICAL).
Each successful call is recorded with log_ai_usage.record_call. The owner must confirm prices first.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import date
from decimal import Decimal
from pathlib import Path

from ai_cost_governor import DEFAULT_CONFIG as GOV_CONFIG
from ai_cost_governor import DEFAULT_USAGE_LOG
from ai_cost_governor import status as governor_status
from common import REPO_ROOT, TWO_PLACES
from log_ai_usage import record_call
from send_digest import is_placeholder

HAIKU = "claude-haiku-5-5"
API_URL = "https://api.anthropic.com/v1/messages"
PRICING_PATH = REPO_ROOT / "scripts" / "config" / "ai_pricing.json"


class AiFallbackError(RuntimeError):
    pass


def gate(today: date, *, usage_path: Path = DEFAULT_USAGE_LOG, config_path: Path = GOV_CONFIG,
         pricing_path: Path = PRICING_PATH, env: dict | None = None) -> tuple[str, dict]:
    env = os.environ if env is None else env
    key = env.get("ANTHROPIC_API_KEY", "")
    if is_placeholder(key):
        raise AiFallbackError("ANTHROPIC_API_KEY is blank or a placeholder; live AI fallback refused")
    pricing = json.loads(pricing_path.read_text(encoding="utf-8")) if pricing_path.exists() else {}
    price = pricing.get("models", {}).get(HAIKU, {})
    if pricing.get("verified") is not True or pricing.get("usd_inr") in (None, "") or any(price.get(k) in (None, "") for k in ("input_usd_per_mtok", "output_usd_per_mtok")):
        raise AiFallbackError(f"AI prices for {HAIKU} are not owner-verified in ai_pricing.json; live AI fallback refused")
    state = governor_status(today, usage_path, config_path)
    if state["state"] != "OK":
        raise AiFallbackError(f"AI cost governor state is {state['state']}; non-critical live parsing halted")
    return key, pricing


# Haiku 5.5 prompts above 100K tokens are billed at a higher tier; the flat rate here covers the
# standard tier only. Chars/3 over-estimates tokens for typical text, so this check fails safe.
MAX_PROMPT_CHARS = 270_000


def call_json(prompt: str, api_key: str) -> tuple[dict, int, int]:
    if len(prompt) > MAX_PROMPT_CHARS:
        raise AiFallbackError("prompt too large for the standard-price tier; live AI call refused")
    body = json.dumps({"model": HAIKU, "max_tokens": 600, "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
    request = urllib.request.Request(API_URL, data=body, method="POST", headers={
        "x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AiFallbackError(f"model call failed: {type(exc).__name__}") from None
    match = re.search(r"\{.*\}", payload["content"][0]["text"], re.DOTALL)
    if not match:
        raise AiFallbackError("model reply contained no JSON object")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        raise AiFallbackError("model reply JSON could not be parsed") from None
    usage = payload.get("usage", {})
    return data, int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))


def cost_inr(input_tokens: int, output_tokens: int, pricing: dict) -> Decimal:
    price = pricing["models"][HAIKU]
    usd = (Decimal(input_tokens) * Decimal(str(price["input_usd_per_mtok"]))
           + Decimal(output_tokens) * Decimal(str(price["output_usd_per_mtok"]))) / Decimal(1_000_000)
    return (usd * Decimal(str(pricing["usd_inr"]))).quantize(TWO_PLACES)


def logged_call(prompt: str, api_key: str, pricing: dict, *, usage_path: Path = DEFAULT_USAGE_LOG,
                config_path: Path = GOV_CONFIG) -> dict:
    data, in_tok, out_tok = call_json(prompt, api_key)
    record_call(model=HAIKU, input_tokens=in_tok, output_tokens=out_tok, cost_inr=cost_inr(in_tok, out_tok, pricing),
                usage_path=usage_path, config_path=config_path)
    return data
