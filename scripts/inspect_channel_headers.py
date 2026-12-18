"""Inspect real Flipkart and Meesho export headers against the repo's channel mapping schema.

Reads every CSV/XLSX in data/imports/samples/ (gitignored) by default. For each file it:
  - prints every sheet name and its first-row headers;
  - checks the FIRST sheet, because channel_ingest.py reads only that sheet;
  - prints a `resolved_mapping` block in the exact schema of scripts/config/channel_mappings.json
    (same channel key, same "required" and "optional" keys), with each value set to:
      * the header as it appears, if it matches exactly;
      * "TODO: <expected>" if no header matches (a human must fix it);
    plus a `needs_review` list where a close-but-not-exact header was found.

It never edits the mapping file and never sets "verified": true. A human pastes the block
after checking it against the export.

Channel is taken from the file name (must contain "flipkart" or "meesho").
Read-only. No network access, no writes outside stdout (except creating the samples folder).

Usage:
  python3 scripts/inspect_channel_headers.py [--samples-dir DIR] [--mappings FILE]
"""
from __future__ import annotations

import argparse
import csv
import difflib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLES_DIR = REPO_ROOT / "data" / "imports" / "samples"
MAPPINGS_PATH = REPO_ROOT / "scripts" / "config" / "channel_mappings.json"
TABLE_SUFFIXES = (".csv", ".xlsx", ".xlsm")
CHANNELS = ("flipkart", "meesho")


def read_headers(path: Path) -> dict[str, list[str]]:
    """Return {sheet_name: [headers]} in workbook order, using only each sheet's first row."""
    if path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as fh:
            header = next(csv.reader(fh), [])
        return {"default": [h.strip() for h in header if h.strip()]}

    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        report: dict[str, list[str]] = {}
        for sheet in wb.worksheets:
            first = next(sheet.iter_rows(max_row=1, values_only=True), ())
            report[sheet.title] = [str(h).strip() for h in first if h is not None and str(h).strip()]
        return report
    finally:
        wb.close()


def detect_channel(path: Path) -> str | None:
    name = path.name.lower()
    return next((c for c in CHANNELS if c in name), None)


def resolve_section(section: dict[str, str], found: list[str]) -> tuple[dict[str, str], list[str], list[str]]:
    """Resolve one schema section (required or optional) against the first sheet's headers.

    Returns (resolved values, missing field names, needs_review field names).
    """
    found_set = set(found)
    resolved: dict[str, str] = {}
    missing: list[str] = []
    needs_review: list[str] = []
    for field, expected in section.items():
        if expected in found_set:
            resolved[field] = expected
            continue
        missing.append(field)
        close = difflib.get_close_matches(expected, found, n=1, cutoff=0.6)
        if close:
            resolved[field] = f"TODO: {expected}"
            needs_review.append(f"{field}: expected {expected!r}, closest header {close[0]!r}")
        else:
            resolved[field] = f"TODO: {expected}"
    return resolved, missing, needs_review


def inspect_channel(channel: str, first_sheet_headers: list[str], schema: dict) -> dict:
    required, missing_req, review_req = resolve_section(schema.get("required", {}), first_sheet_headers)
    optional, missing_opt, review_opt = resolve_section(schema.get("optional", {}), first_sheet_headers)
    schema_cols = set(schema.get("required", {}).values()) | set(schema.get("optional", {}).values())
    return {
        "status": "MATCHES" if not missing_req else "MISMATCH",
        "missing_required": missing_req,
        "missing_optional": missing_opt,
        "unmapped_headers": [h for h in first_sheet_headers if h not in schema_cols],
        "needs_review": review_req + review_opt,
        "resolved_mapping": {channel: {"verified": False, "required": required, "optional": optional}},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect export headers against channel_mappings.json.")
    parser.add_argument("--samples-dir", type=Path, default=SAMPLES_DIR)
    parser.add_argument("--mappings", type=Path, default=MAPPINGS_PATH)
    args = parser.parse_args(argv)

    samples = args.samples_dir
    if not samples.exists():
        samples.mkdir(parents=True, exist_ok=True)
        print(f"Created {samples}. Drop real Flipkart and Meesho CSV/XLSX exports there and re-run.")
        return 0

    files = sorted(p for p in samples.iterdir() if p.suffix.lower() in TABLE_SUFFIXES)
    if not files:
        print(f"No CSV/XLSX files in {samples}. Add at least one real export and re-run.")
        return 0

    schemas = json.loads(args.mappings.read_text(encoding="utf-8"))
    report = []
    for path in files:
        channel = detect_channel(path)
        sheets = read_headers(path)
        entry: dict = {"file": path.name, "channel": channel, "sheets": sheets}
        if channel is None:
            entry["status"] = "SKIPPED"
            entry["reason"] = "file name does not name a channel (flipkart or meesho)"
        else:
            # channel_ingest.py reads worksheets[0] only, so that sheet decides the status.
            first_name, first_headers = next(iter(sheets.items()), ("", []))
            entry["checked_sheet"] = first_name
            entry.update(inspect_channel(channel, first_headers, schemas[channel]))
        report.append(entry)

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
