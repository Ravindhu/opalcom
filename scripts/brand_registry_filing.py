"""Brand Registry filing: checklist and dry-run staging only. Live submission is NOT built.

The marketplace endpoint is unverified and no credential is provisioned (AGENTS.md §12), so `--live`
is refused. The run checks the brand profile for placeholders, checks the compliance vault for each
required document, and stages one PENDING filing summary. Nothing is sent to any marketplace.

Live submission runs only through execute_approved.py --live (dual gate, APPROVED record, claim and receipt).
Until the endpoint is verified (scripts/config/brand_registry_endpoint.json) it refuses and the record stays APPROVED.

Usage:
  python3 scripts/brand_registry_filing.py                 # dry-run (default)
  python3 scripts/brand_registry_filing.py --live          # always refused, exit 3
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

from approval_store import stage_pending  # noqa: E402
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402

PROFILE_PATH = REPO_ROOT / "scripts" / "config" / "brand_profile.json"
VAULT_DIR = REPO_ROOT / "data" / "compliance_vault"
EXIT_REFUSED = 3
ENDPOINT_PATH = REPO_ROOT / "scripts" / "config" / "brand_registry_endpoint.json"
LIVE_REFUSAL = ("this command never submits. Live submission runs only through execute_approved.py --live after the "
                "owner approves the staged filing and the endpoint is verified.")
SKIP_KEYS = {"_note", "verified", "marketplaces", "required_documents"}


def is_placeholder(value: str) -> bool:
    text = value.strip()
    return not text or "[REPLACE" in text or "CHANGE_ME" in text or text.upper().startswith("TODO")


def placeholder_fields(profile: dict) -> list[str]:
    found = []
    for key, value in profile.items():
        if key in SKIP_KEYS:
            continue
        if isinstance(value, dict):
            for sub, text in value.items():
                if isinstance(text, str) and is_placeholder(text):
                    found.append(f"{key}.{sub}")
        elif isinstance(value, str) and is_placeholder(value):
            found.append(key)
    return found


def document_status(profile: dict, vault_dir: Path) -> list[dict]:
    rows = []
    for doc in profile.get("required_documents", []):
        key = doc["key"]
        present = sorted(p.name for p in vault_dir.glob(f"{key}.*")) if vault_dir.is_dir() else []
        rows.append({"key": key, "label": doc.get("label", key), "status": "PRESENT" if present else "MISSING",
                     "files": present})
    return rows


def build_filing(profile: dict, vault_dir: Path, as_of: date) -> dict:
    placeholders = placeholder_fields(profile)
    docs = document_status(profile, vault_dir)
    missing = [d["key"] for d in docs if d["status"] == "MISSING"]
    blockers = []
    if placeholders:
        blockers.append("placeholder brand fields: " + ", ".join(placeholders))
    if missing:
        blockers.append("missing vault documents: " + ", ".join(missing))
    if profile.get("verified") is not True:
        blockers.append("brand profile not yet verified by the owner (verified must be true)")
    return {
        "action": "brand_registry_filing",
        "as_of": as_of.isoformat(),
        "brand_name": profile.get("brand_name", ""),
        "marketplaces": profile.get("marketplaces", []),
        "ready_for_submission": not blockers,
        "blockers": blockers,
        "placeholder_fields": placeholders,
        "documents": docs,
        "live_effect": "none",
        "live_submission": "NOT_BUILT",
    }


def stage(filing: dict, staging_dir: Path, stamp: str) -> Path:
    return stage_pending(staging_dir, f"brand_registry_filing_{stamp}.json", "brand_registry_filing", filing)


def load_profile(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class BrandRegistryError(RuntimeError):
    pass


def load_endpoint(path: Path = ENDPOINT_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def submission_blocker(filing: dict, cfg: dict, env: dict) -> str | None:
    """Why a live submission must not run, or None when it may. Pure; never calls the network."""
    if not filing.get("ready_for_submission"):
        return "filing not ready: " + "; ".join(filing.get("blockers") or ["unknown"])
    if cfg.get("verified") is not True:
        return "brand registry endpoint not verified (scripts/config/brand_registry_endpoint.json)"
    for key in ("base_url", "submit_path"):
        if is_placeholder(str(cfg.get(key, ""))):
            return f"endpoint {key} is still a placeholder"
    if is_placeholder(str(env.get("BRAND_REGISTRY_TOKEN", ""))):
        return "BRAND_REGISTRY_TOKEN is missing or a placeholder"
    return None


def http_transport(method: str, url: str, body: dict, token: str | None) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - endpoint verified by the owner
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise BrandRegistryError(f"brand registry HTTP {exc.code}") from None


def submit_live(filing: dict, cfg: dict, env: dict, transport=None) -> dict:
    """Send the filing SUMMARY only (brand, marketplaces, document keys and file names), never document contents."""
    blocker = submission_blocker(filing, cfg, env)
    if blocker:
        raise BrandRegistryError(blocker)
    url = cfg["base_url"].rstrip("/") + cfg["submit_path"]
    body = {"brand_name": filing["brand_name"], "marketplaces": filing["marketplaces"], "as_of": filing["as_of"],
            "documents": [{"key": d["key"], "files": d["files"]} for d in filing["documents"]]}
    resp = (transport or http_transport)("POST", url, body, env["BRAND_REGISTRY_TOKEN"])
    return {"reference": str((resp or {}).get("reference") or (resp or {}).get("id") or "")}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Brand Registry filing checklist (dry-run only). Live is refused.")
    parser.add_argument("--live", action="store_true", help="Refused. Live submission is not built.")
    parser.add_argument("--dry-run", action="store_true", help="Checklist only (the default).")
    parser.add_argument("--profile", type=Path, default=PROFILE_PATH)
    parser.add_argument("--vault-dir", type=Path, default=VAULT_DIR)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--as-of", type=date.fromisoformat, default=None)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = args.as_of or now_ist().date()
    filing = build_filing(load_profile(args.profile), args.vault_dir, as_of)
    path = stage(filing, args.staging_dir, f"{as_of:%Y%m%d}")
    print(json.dumps({"status": "PENDING", "mode": "dry-run", "ready_for_submission": filing["ready_for_submission"],
                      "blockers": filing["blockers"], "staged": str(path)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
