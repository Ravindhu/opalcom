"""Draft channel listing copy with claude-sonnet-5-5 and stage it for promoter approval (CLAUDE.md §2A, §2B).

Stage (default):
  python3 scripts/optimize_listing.py --specs data/imports/listing_specs.json [--dry-run]
  Writes data/staging_approvals/listings_<SKU>.json with "status": "PENDING". Nothing is published.
  --dry-run makes NO model call; it stages a deterministic draft built from the specs, marked "model_called": false.
  A live run (no --dry-run) calls the model only if ANTHROPIC_API_KEY is real, the governor is not halted,
  and scripts/config/ai_pricing.json has all prices filled in. Otherwise it refuses.

Export approved records (never a live push):
  python3 scripts/optimize_listing.py --publish-approved --dry-run
  Reads only records with "status": "APPROVED", a non-empty approved_by and an unchanged content_hash.
  Writes provisional Flipkart and Meesho bulk XLSX files to data/staging_approvals/exports/.
  Amazon SP-API and Webshop pushes are NOT implemented: without --dry-run this command exits 3.

Price changes are never proposed by this script. validate_price_change() enforces the deal lock and the
margin floor for any future price proposal.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ai_cost_governor import DEFAULT_CONFIG as GOV_CONFIG, DEFAULT_USAGE_LOG, status as governor_status
from common import DEFAULT_STAGING_DIR, REPO_ROOT, TWO_PLACES, load_env, now_ist, payload_hash
from log_ai_usage import record_call
from send_digest import is_placeholder

MODEL = "claude-sonnet-5-5"
API_URL = "https://api.anthropic.com/v1/messages"
PRICING_PATH = REPO_ROOT / "scripts" / "config" / "ai_pricing.json"
BULK_COLUMNS = ["SKU", "Title", "Bullet 1", "Bullet 2", "Bullet 3", "Bullet 4", "Bullet 5", "Description", "Backend Keywords"]
BANNED_PHRASES = ["#1 best", "100% guaranteed", "miracle"]
AMAZON_BULLET_MAX = 200
TITLE_MAX = 150
BACKEND_MAX_BYTES = 249
DESCRIPTION_MAX = 1500
EXIT_REFUSED = 3
TEMPLATE_SAMPLES_DIR = REPO_ROOT / "data" / "imports" / "samples"
EXPORT_WARNING = (
    "Flipkart and Meesho bulk XLSX layouts are UNVERIFIED (verified: false). Do not upload them until the real "
    "portal bulk-upload templates are placed in data/imports/samples/ and inspected."
)

ALLOWED_OUTPUT_KEYS = {"title", "bullets", "backend_keywords", "description"}


class ListingError(RuntimeError):
    pass


# ---------- validation ----------

def validate_copy(copy: dict) -> list[str]:
    issues: list[str] = []
    if set(copy) != ALLOWED_OUTPUT_KEYS:
        issues.append(f"keys must be exactly {sorted(ALLOWED_OUTPUT_KEYS)}")
        return issues
    title = str(copy["title"])
    if not title or len(title) > TITLE_MAX:
        issues.append(f"title must be 1-{TITLE_MAX} characters")
    bullets = copy["bullets"]
    if not isinstance(bullets, list) or len(bullets) != 5:
        issues.append("bullets must be a list of exactly 5 items")
    else:
        for i, b in enumerate(bullets, 1):
            if len(str(b)) > AMAZON_BULLET_MAX:
                issues.append(f"bullet {i} is over {AMAZON_BULLET_MAX} characters")
    backend = str(copy["backend_keywords"])
    if "," in backend:
        issues.append("backend keywords must not contain commas")
    if len(backend.encode("utf-8")) > BACKEND_MAX_BYTES:
        issues.append(f"backend keywords are over {BACKEND_MAX_BYTES} bytes")
    if len(str(copy["description"])) > DESCRIPTION_MAX:
        issues.append(f"description is over {DESCRIPTION_MAX} characters")
    blob = " ".join([title, *map(str, bullets if isinstance(bullets, list) else []), backend, str(copy["description"])]).lower()
    for phrase in BANNED_PHRASES:
        if phrase in blob:
            issues.append(f"banned phrase present: {phrase!r}")
    return issues


def validate_price_change(
    *, current_price: Decimal, proposed_price: Decimal | None, unit_cost: Decimal, min_margin_pct: Decimal, deal_lock: int
) -> list[str]:
    """Return reasons to reject a price change. None means no change is proposed."""
    if proposed_price is None:
        return []
    issues: list[str] = []
    if deal_lock == 1:
        issues.append("deal lock is set (custom_campaign_deal_lock == 1): price change blocked")
    if proposed_price <= 0:
        issues.append("proposed price must be positive")
    else:
        margin = (proposed_price - unit_cost) / proposed_price * 100
        if margin < min_margin_pct:
            issues.append(f"net margin {margin.quantize(TWO_PLACES)}% is below the floor {min_margin_pct}%")
    return issues


# ---------- drafting ----------

def draft_offline(spec: dict) -> dict:
    """Deterministic draft from the spec facts. Used for dry runs; no model call. Reviewed by the promoter."""
    name = str(spec["product_name"])[:TITLE_MAX]
    facts = [str(f) for f in spec.get("facts", [])][:5]
    while len(facts) < 5:
        facts.append(f"{name}: see product details")
    keywords = [k for k in spec.get("keywords", []) if "," not in k]
    backend = " ".join(keywords)
    backend = backend.encode("utf-8")[:BACKEND_MAX_BYTES].decode("utf-8", errors="ignore").strip()
    return {
        "title": name,
        "bullets": [f[:AMAZON_BULLET_MAX] for f in facts],
        "backend_keywords": backend,
        "description": " ".join(str(f) for f in spec.get("facts", []))[:DESCRIPTION_MAX],
    }


def build_prompt(spec: dict) -> str:
    return (
        "You write marketplace listing copy for an Indian e-commerce brand. Use only the facts given. "
        "Do not invent certifications, claims, prices or stock. Do not use the phrases '#1 Best', '100% Guaranteed' or 'Miracle'. "
        "Return ONLY a JSON object with keys: title (max 150 chars), bullets (exactly 5 strings, each max 200 chars), "
        "backend_keywords (space-separated, no commas, max 249 bytes), description (max 1500 chars).\n\n"
        f"Facts and keywords:\n{json.dumps(spec, ensure_ascii=False, indent=2)}"
    )


def call_model(prompt: str, api_key: str) -> tuple[dict, int, int]:
    body = json.dumps({
        "model": MODEL, "max_tokens": 1200,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    request = urllib.request.Request(API_URL, data=body, method="POST", headers={
        "x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ListingError(f"model call failed: {type(exc).__name__}") from None
    text = payload["content"][0]["text"]
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ListingError("model reply contained no JSON object")
    try:
        copy = json.loads(match.group(0))
    except json.JSONDecodeError:
        raise ListingError("model reply JSON could not be parsed") from None
    usage = payload.get("usage", {})
    return copy, int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))


def cost_inr(input_tokens: int, output_tokens: int, pricing: dict) -> Decimal:
    model_price = pricing["models"][MODEL]
    usd = (Decimal(input_tokens) * Decimal(model_price["input_usd_per_mtok"]) +
           Decimal(output_tokens) * Decimal(model_price["output_usd_per_mtok"])) / Decimal(1_000_000)
    return (usd * Decimal(pricing["usd_inr"])).quantize(TWO_PLACES)


def pricing_is_complete(pricing: dict) -> bool:
    if pricing.get("usd_inr") in (None, ""):
        return False
    model_price = pricing.get("models", {}).get(MODEL, {})
    return all(model_price.get(k) not in (None, "") for k in ("input_usd_per_mtok", "output_usd_per_mtok"))


def load_pricing(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


# ---------- staging ----------

def stage_listing(sku: str, content: dict, issues: list[str], *, staging_dir: Path, dry_run: bool, model_called: bool) -> Path:
    staging_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "sku": sku,
        "status": "PENDING",
        "approved_by": None,
        "generated_at": now_ist().isoformat(),
        "generated_by": "optimize_listing.py",
        "model": MODEL if model_called else None,
        "dry_run": dry_run,
        "model_called": model_called,
        "validation": {"passed": not issues, "issues": issues},
        "content": content,
        "content_hash": payload_hash(content),
        "price_change": None,
    }
    path = staging_dir / f"listings_{sku}.json"
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def specs_from_erp(skus: list[str], client) -> list[dict]:
    """Read SKU specs from ERPNext (read-only). Keyword Bank and its field names are UNVERIFIED against the live ERP."""
    specs = []
    for sku in skus:
        item = client.get_doc("Item", sku)
        if item is None:
            raise ListingError(f"Item {sku} not found in ERPNext")
        keywords = client.get_list("Keyword Bank", filters=[["item_code", "=", sku]], fields=["keyword"], limit=50)
        specs.append({
            "sku": sku,
            "product_name": item.get("item_name") or sku,
            "facts": [s for s in [item.get("description") or ""] if s],
            "keywords": [k["keyword"] for k in keywords if k.get("keyword")],
            "deal_lock": int(item.get("custom_campaign_deal_lock") or 0),
            "min_margin_pct": str(item.get("custom_min_margin_pct") or 0),
            "current_price": str(item.get("standard_rate") or 0),
            "unit_cost": str(item.get("valuation_rate") or 0),
        })
    return specs


def load_specs(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ListingError("specs file must be a JSON list of SKU records")
    for spec in data:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", str(spec.get("sku", ""))):
            raise ListingError(f"invalid SKU in specs: {spec.get('sku')!r}")
        if spec.get("deal_lock", 0) not in (0, 1):
            raise ListingError(f"deal_lock must be 0 or 1 for SKU {spec['sku']}")
    return data


def draft_all(specs: list[dict], *, dry_run: bool, staging_dir: Path, usage_path: Path, pricing_path: Path,
              gov_config: Path, api_key: str, today: datetime | None = None) -> dict:
    results = []
    if not dry_run:
        if is_placeholder(api_key):
            raise ListingError("ANTHROPIC_API_KEY is blank or a placeholder; live model calls refused")
        pricing = load_pricing(pricing_path)
        if not pricing_is_complete(pricing):
            raise ListingError("ai_pricing.json has unfilled prices; live model calls refused (fail closed)")
        gov = governor_status((today or now_ist()).date(), usage_path, gov_config)
        if gov["state"] != "OK":
            raise ListingError(f"AI cost governor state is {gov['state']}; non-critical live drafting halted")
    for spec in specs:
        sku = spec["sku"]
        if dry_run:
            copy, model_called = draft_offline(spec), False
        else:
            copy, in_tok, out_tok = call_model(build_prompt(spec), api_key)
            model_called = True
            pricing = load_pricing(pricing_path)
            cost = cost_inr(in_tok, out_tok, pricing)
            record_call(model=MODEL, input_tokens=in_tok, output_tokens=out_tok, cost_inr=cost,
                        usage_path=usage_path, config_path=gov_config)
        issues = validate_copy(copy)
        price_issues = validate_price_change(
            current_price=Decimal(str(spec.get("current_price", 0))), proposed_price=None,
            unit_cost=Decimal(str(spec.get("unit_cost", 0))),
            min_margin_pct=Decimal(str(spec.get("min_margin_pct", 0))), deal_lock=int(spec.get("deal_lock", 0)),
        )
        issues += price_issues
        path = stage_listing(sku, copy, issues, staging_dir=staging_dir, dry_run=dry_run, model_called=model_called)
        results.append({"sku": sku, "status": "PENDING", "validation_passed": not issues, "issues": issues, "staged_to": str(path)})
    return {"mode": "dry-run" if dry_run else "live", "model": MODEL if not dry_run else None, "skus": results}


# ---------- publish (approved only) ----------

def load_approved(staging_dir: Path) -> tuple[list[dict], list[dict]]:
    approved, rejected = [], []
    for path in sorted(staging_dir.glob("listings_*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        sku = record.get("sku", path.name)
        if record.get("status") != "APPROVED":
            continue
        if not record.get("approved_by"):
            rejected.append({"sku": sku, "reason": "APPROVED without approved_by"})
        elif record.get("content_hash") != payload_hash(record.get("content")):
            rejected.append({"sku": sku, "reason": "content changed after approval; re-approve"})
        elif not record.get("validation", {}).get("passed"):
            rejected.append({"sku": sku, "reason": "failed validation"})
        else:
            approved.append(record)
    return approved, rejected


def write_exports(approved: list[dict], export_dir: Path) -> list[str]:
    from openpyxl import Workbook  # noqa: PLC0415

    export_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for channel in ("flipkart", "meesho"):
        wb = Workbook()
        ws = wb.active
        ws.title = "Listings"
        ws.append(BULK_COLUMNS)
        for rec in approved:
            c = rec["content"]
            bullets = (c["bullets"] + [""] * 5)[:5]
            ws.append([rec["sku"], c["title"], *bullets, c["description"], c["backend_keywords"]])
        path = export_dir / f"{channel}_bulk_PROVISIONAL.xlsx"
        wb.save(path)
        written.append(str(path))
    return written


def publish_approved(staging_dir: Path, dry_run: bool) -> tuple[int, dict]:
    if not dry_run:
        return EXIT_REFUSED, {
            "status": "REFUSED",
            "reason": "live publish needs Amazon SP-API and Webshop clients, which are not built, and owner sign-off (AGENTS.md §12)",
        }
    approved, rejected = load_approved(staging_dir)
    exports = write_exports(approved, staging_dir / "exports") if approved else []
    samples = sorted(p.name for p in TEMPLATE_SAMPLES_DIR.glob("*")) if TEMPLATE_SAMPLES_DIR.is_dir() else []
    print(f"WARNING: {EXPORT_WARNING}", file=sys.stderr)
    return 0, {
        "mode": "dry-run",
        "verified": False,
        "warning": EXPORT_WARNING,
        "template_samples_found": samples,
        "template_samples_inspected": False,
        "approved_count": len(approved),
        "approved_skus": [r["sku"] for r in approved],
        "rejected": rejected,
        "exports": exports,
        "exports_note": "Flipkart and Meesho XLSX layouts are PROVISIONAL until checked against the live bulk templates.",
        "amazon_sp_api_push": "NOT_IMPLEMENTED",
        "webshop_push": "NOT_IMPLEMENTED",
    }


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Draft listing copy (PENDING) and export approved listings.")
    parser.add_argument("--specs", type=Path, help="JSON list of SKU records (facts, keywords, deal_lock, price, margin).")
    parser.add_argument("--from-erp", action="store_true", help="Read specs from ERPNext for the SKUs in --skus (read-only).")
    parser.add_argument("--skus", help="Comma-separated SKUs for --from-erp.")
    parser.add_argument("--publish-approved", action="store_true", help="Export APPROVED records only. Never a live push.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--usage-path", type=Path, default=DEFAULT_USAGE_LOG)
    parser.add_argument("--pricing-path", type=Path, default=PRICING_PATH)
    parser.add_argument("--governor-config", type=Path, default=GOV_CONFIG)
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")

    if args.publish_approved:
        code, result = publish_approved(args.staging_dir, args.dry_run)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return code
    if not args.specs and not args.from_erp:
        parser.error("give --specs, or --from-erp with --skus, unless --publish-approved is given")
    try:
        if args.from_erp:
            from erpnext_client import ErpClient  # noqa: PLC0415

            if not args.skus:
                parser.error("--from-erp needs --skus")
            specs = specs_from_erp([s.strip() for s in args.skus.split(",") if s.strip()], ErpClient.from_env())
        else:
            specs = load_specs(args.specs)
        result = draft_all(
            specs, dry_run=args.dry_run, staging_dir=args.staging_dir, usage_path=args.usage_path,
            pricing_path=args.pricing_path, gov_config=args.governor_config,
            api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        )
    except (RuntimeError, ValueError, InvalidOperation, KeyError, OSError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
