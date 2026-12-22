"""Load the automation thresholds (scripts/config/automation_rules.json) in one place."""
from __future__ import annotations

import json
from pathlib import Path

from common import REPO_ROOT

RULES_PATH = REPO_ROOT / "scripts" / "config" / "automation_rules.json"


def load_automation_rules(path: Path | None = None) -> dict:
    return json.loads((path or RULES_PATH).read_text(encoding="utf-8"))
