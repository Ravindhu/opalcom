"""Shared config loaders.

load_automation_rules: scripts/config/automation_rules.json.
load_company_profile / overlay_*: company identifiers come from the git-ignored data/company_profile.json,
falling back to COMPANY_* environment keys. Placeholder or blank values never overwrite the tracked templates.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from common import REPO_ROOT

RULES_PATH = REPO_ROOT / "scripts" / "config" / "automation_rules.json"
COMPANY_PROFILE_PATH = REPO_ROOT / "data" / "company_profile.json"
COMPANY_FIELDS = ("importer_name", "address", "customer_care", "gstin", "iec", "lut_arn", "ad_code")
ENV_KEYS = {"importer_name": "COMPANY_IMPORTER_NAME", "address": "COMPANY_ADDRESS",
            "customer_care": "COMPANY_CUSTOMER_CARE", "gstin": "COMPANY_GSTIN", "iec": "COMPANY_IEC",
            "lut_arn": "COMPANY_LUT_ARN", "ad_code": "COMPANY_AD_CODE"}


def load_automation_rules(path: Path | None = None) -> dict:
    return json.loads((path or RULES_PATH).read_text(encoding="utf-8"))


def _usable(value: str | None) -> bool:
    text = (value or "").strip()
    return bool(text) and not text.upper().startswith(("[REPLACE", "TODO", "CHANGE_ME"))


def load_company_profile(path: Path | None = None, env: dict | None = None) -> dict:
    """File first; if the file is absent, COMPANY_* environment keys. Missing values come back as ''."""
    target = path or COMPANY_PROFILE_PATH
    if target.exists():
        data = json.loads(target.read_text(encoding="utf-8"))
        return {f: str(data.get(f) or "").strip() for f in COMPANY_FIELDS}
    source = os.environ if env is None else env
    return {f: str(source.get(ENV_KEYS[f]) or "").strip() for f in COMPANY_FIELDS}


def overlay_import_rules(rules: dict, profile: dict) -> dict:
    out = copy.deepcopy(rules)
    importer = out.setdefault("importer", {})
    for target, source in (("name", "importer_name"), ("address", "address"),
                           ("customer_care", "customer_care"), ("gstin", "gstin")):
        if _usable(profile.get(source)):
            importer[target] = profile[source]
    return out


def overlay_export_rules(rules: dict, profile: dict) -> dict:
    out = copy.deepcopy(rules)
    exporter = out.setdefault("exporter", {})
    lut = out.setdefault("lut", {})
    for target, source in (("legal_name", "importer_name"), ("address", "address"),
                           ("gstin", "gstin"), ("iec", "iec")):
        if _usable(profile.get(source)):
            exporter[target] = profile[source]
    for target in ("lut_arn", "ad_code"):
        if _usable(profile.get(target)):
            lut[target] = profile[target]
    return out
