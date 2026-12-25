"""Read-only ERPNext schema probe (roadmap §6.1). Compares the DocTypes and fields opalcom relies on with the site.

Modes
- --dry-run (default): compares the manifest with the synthetic fixture scripts/tests/fixtures/erp_schema/doctypes.json.
  No network.
- --probe-live: reads each DocType definition with GET /api/resource/DocType/<name>. Requires the --probe-live flag AND
  OPALCOM_LIVE_ENABLED=1 AND ERP credentials in .env. Otherwise it refuses with exit 3. It never writes: the only
  call the client makes here is ErpClient.get_doctype_meta (GET).

Statuses per expected field
- MATCHED: the field exists and its fieldtype is one of the allowed types.
- MISSING_CUSTOM_FIELD: a custom_ field is absent from the DocType.
- MISSING_FIELD: a standard field is absent from the DocType.
- TYPE_MISMATCH: the field exists but its fieldtype is not allowed.
- MISSING_DOCTYPE: the DocType does not exist on the site.

The report is written to data/staging_approvals/schema_probe_report.json (gitignored). It holds field names and types
only, never credentials or record data. Its mode and write count are recorded in the report.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from approval_store import ApprovalError, atomic_write_json, live_enabled  # noqa: E402
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist  # noqa: E402
from erpnext_client import ErpClient, ErpError  # noqa: E402

EXIT_REFUSED = 3
MANIFEST = REPO_ROOT / "scripts" / "config" / "erp_schema_manifest.json"
FIXTURE = REPO_ROOT / "scripts" / "tests" / "fixtures" / "erp_schema" / "doctypes.json"
REPORT_NAME = "schema_probe_report.json"
MATCHED, MISSING_CUSTOM, MISSING_FIELD, TYPE_MISMATCH, MISSING_DOCTYPE = (
    "MATCHED", "MISSING_CUSTOM_FIELD", "MISSING_FIELD", "TYPE_MISMATCH", "MISSING_DOCTYPE")
LIVE_REFUSAL = "live probe refused: pass --probe-live and set OPALCOM_LIVE_ENABLED=1 with ERP credentials in .env (CLAUDE.md §2A)."


def load_manifest(path: Path = MANIFEST) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def compare(manifest: dict, live: dict[str, dict | None]) -> list[dict]:
    """live maps DocType name to its definition (with a 'fields' list), or None when the DocType is absent."""
    rows = []
    for dt in manifest["doctypes"]:
        name = dt["name"]
        meta = live.get(name)
        for spec in dt["fields"]:
            fieldname, allowed = spec["fieldname"], spec["fieldtype"]
            base = {"doctype": name, "fieldname": fieldname, "expected_types": allowed}
            if meta is None:
                rows.append({**base, "found_type": None, "status": MISSING_DOCTYPE})
                continue
            found = next((f for f in meta.get("fields", []) if f.get("fieldname") == fieldname), None)
            if found is None:
                status = MISSING_CUSTOM if fieldname.startswith("custom_") else MISSING_FIELD
                rows.append({**base, "found_type": None, "status": status})
            elif found.get("fieldtype") in allowed:
                rows.append({**base, "found_type": found.get("fieldtype"), "status": MATCHED})
            else:
                rows.append({**base, "found_type": found.get("fieldtype"), "status": TYPE_MISMATCH})
    return rows


def summarise(rows: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"checked": len(rows), **{k: counts.get(k, 0) for k in (MATCHED, MISSING_CUSTOM, MISSING_FIELD, TYPE_MISMATCH, MISSING_DOCTYPE)}}


def fixture_live(path: Path = FIXTURE) -> dict[str, dict | None]:
    return json.loads(path.read_text(encoding="utf-8"))["doctypes"]


def probe_live(manifest: dict, client: ErpClient) -> dict[str, dict | None]:
    """GET-only. One definition read per DocType in the manifest."""
    return {dt["name"]: client.get_doctype_meta(dt["name"]) for dt in manifest["doctypes"]}


def build_report(mode: str, rows: list[dict], manifest: dict, writes: int = 0) -> dict:
    return {
        "mode": mode,
        "generated_at": now_ist().isoformat(),
        "manifest_verified_against_live_site": bool(manifest.get("verified_against_live_site")),
        "writes_performed": writes,
        "summary": summarise(rows),
        "findings": [r for r in rows if r["status"] != MATCHED],
        "rows": rows,
    }


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only ERPNext schema probe (dry-run default).")
    parser.add_argument("--dry-run", action="store_true", help="Compare the manifest with the fixture (the default).")
    parser.add_argument("--probe-live", action="store_true", help="Read DocType definitions from the site (GET only).")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--strict", action="store_true", help="Exit 1 when any finding is present.")
    args = parser.parse_args(argv)
    manifest = load_manifest(args.manifest)

    if args.probe_live:
        if not live_enabled(True):
            print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
            return EXIT_REFUSED
        try:
            load_env(REPO_ROOT / ".env")  # fills only variables not already set
            client = ErpClient.from_env(os.environ)
            live = probe_live(manifest, client)
        except (ErpError, OSError) as exc:
            print(json.dumps({"status": "REFUSED", "reason": f"live probe could not run: {exc}"}, indent=2))
            return EXIT_REFUSED
        mode = "probe-live"
    else:
        live = fixture_live(args.fixture)
        mode = "dry-run"

    rows = compare(manifest, live)
    report = build_report(mode, rows, manifest)
    atomic_write_json(args.out_dir / REPORT_NAME, report)
    print(json.dumps({"status": "OK", "mode": mode, "summary": report["summary"],
                      "report": str(args.out_dir / REPORT_NAME)}, indent=2))
    return 1 if (args.strict and report["findings"]) else 0


if __name__ == "__main__":
    sys.exit(run())
