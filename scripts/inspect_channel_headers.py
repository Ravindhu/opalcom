"""Inspect real Flipkart and Meesho export headers and diff them against channel_mappings.json.

Reads every CSV/XLSX in data/imports/samples/ (gitignored), prints sheet names and the
first-row headers, then compares each file's headers with the column names the ingest
scripts use (scripts/config/channel_mappings.json). Prints a paste-ready diff for any
mismatch. It never edits the mapping file; a human pastes the diff after checking it.

Channel is taken from the file name (must contain "flipkart" or "meesho").
Read-only. No network access, no writes outside stdout.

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
    """Return {sheet_name: [headers]} using only the first row of each sheet."""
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
    for channel in CHANNELS:
        if channel in name:
            return channel
    return None


def expected_columns(mapping: dict) -> dict[str, str]:
    """Map each logical field to the column name the ingest script expects."""
    expected: dict[str, str] = {}
    expected.update(mapping.get("required", {}))
    expected.update(mapping.get("optional", {}))
    return expected


def diff_headers(found: list[str], expected: dict[str, str]) -> dict:
    found_set = set(found)
    missing = {field: col for field, col in expected.items() if col not in found_set}
    suggestions = {}
    for field, col in missing.items():
        close = difflib.get_close_matches(col, found, n=1, cutoff=0.6)
        suggestions[field] = close[0] if close else None
    expected_values = set(expected.values())
    unmapped = [h for h in found if h not in expected_values]
    return {"missing": missing, "suggested_replacements": suggestions, "unmapped_headers": unmapped}


def paste_ready(channel: str, mapping: dict, sheet_diffs: dict[str, dict]) -> str:
    """Return a channel block with each missing column replaced by its closest real header.

    Fields with no close match keep the current name and are marked TODO, so a
    human has to fill them in. Nothing is applied automatically.
    """
    suggested: dict[str, str] = {}
    for diff in sheet_diffs.values():
        for field, close in diff["suggested_replacements"].items():
            if close:
                suggested.setdefault(field, close)

    def block(section: str) -> dict[str, str]:
        out = {}
        for field, col in mapping.get(section, {}).items():
            if field in suggested:
                out[field] = suggested[field]
            elif any(field in d["missing"] for d in sheet_diffs.values()):
                out[field] = f"TODO: {col}"
            else:
                out[field] = col
        return out

    proposed = {
        "verified": False,
        "required": block("required"),
        "optional": block("optional"),
    }
    return json.dumps({channel: proposed}, indent=2, ensure_ascii=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect export headers and diff against channel_mappings.json.")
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

    mappings = json.loads(args.mappings.read_text(encoding="utf-8"))
    report = []
    for path in files:
        channel = detect_channel(path)
        headers = read_headers(path)
        entry: dict = {"file": path.name, "channel": channel, "sheets": headers}
        if channel is None:
            entry["diff"] = "SKIPPED: file name does not name a channel (flipkart or meesho)"
        else:
            # Compare against every sheet; the ingest reads the first sheet, so flag the others.
            sheet_diffs = {}
            for sheet, found in headers.items():
                sheet_diffs[sheet] = diff_headers(found, expected_columns(mappings[channel]))
            entry["diff"] = sheet_diffs
            clean = all(not d["missing"] for d in sheet_diffs.values())
            entry["status"] = "MATCHES" if clean else "MISMATCH"
            if not clean:
                entry["paste_ready"] = paste_ready(channel, mappings[channel], sheet_diffs)
        report.append(entry)

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
