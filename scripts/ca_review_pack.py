"""Monthly consolidated CA review pack (roadmap §6.4). Local bundling only: no network, no ERP, no filing.

Bundles one period's outputs from the existing packet builders into a single handover folder:
  data/staging_approvals/ca_review_pack_<YYYYMM>/
    gst/              outputs of gst_filing_prep (GSTR-1, GSTR-1A, GSTR-2B ITC, GSTR-3B draft, filing figures)
    tds_194o/         outputs of tds_compliance_packet (194C/194J, challans, 194-O recon, summary)
    msme/             outputs of msme_aging_tracker (43B(h) aging schedule and digest)
    reconciliation/   settlement and Razorpay bank reconciliation outputs
    manifest.json     file list with SHA-256, status PENDING_CA_REVIEW, ca_verified false
    SHA256SUMS.txt    the same hashes in standard sha256sum format
    CA_SIGN_OFF_CHECKLIST.md

D9: every packet stays ca_verified false. A source file that claims ca_verified true is refused (exit 3) and nothing is
written. The pack records no CA sign-off; the checklist has blank sign-off lines for the CA.
Each source folder must hold one period's outputs. Exit codes: 0 built, 2 invalid input, 3 refused (D9).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, now_ist  # noqa: E402

EXIT_INVALID, EXIT_REFUSED = 2, 3
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
EXTS = (".json", ".csv", ".md")
SECTIONS = (
    ("gst", "GST packet"),
    ("tds_194o", "TDS and 194-O packet"),
    ("msme", "MSME 43B(h) aging"),
    ("reconciliation", "Settlement and bank reconciliation"),
)
CA_WARNING = ("Structural operational outputs, not formal tax determinations (D9). Every figure needs CA review and "
              "sign-off. This pack records no sign-off.")
CHECKLIST = [
    "GST: GSTR-1 totals, B2B and B2CL splits, and credit notes agree with the sales register",
    "GST: GSTR-1A amendments checked, and no filed period was changed (post-filing lock)",
    "GST: GSTR-2B ITC reconciliation reviewed; the offset-order CA-review note stays in place",
    "GST: TCS under §52 (0.5%) and §194-O (0.1%) ledgers agree with the marketplace statements",
    "TDS: 194C and 194J deductions and the challan due by the 7th are verified",
    "MSME: 43B(h) items past 40 days reviewed; Medium suppliers reviewed for CA judgement only",
    "Reconciliation: every REVIEW row has an explanation (settlement variance, UTR not matched, duplicate UTR)",
    "Identifiers: LUT ARN and AD code are entered from the profile, not from this pack (D7)",
]


class CaPackError(ValueError):
    """Invalid input: bad period or no source files."""


class CaRefused(RuntimeError):
    """Refused under D9: a source claims ca_verified true."""


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _claims_ca_verified(data) -> bool:
    if isinstance(data, dict):
        if data.get("ca_verified") is True:
            return True
        return any(_claims_ca_verified(v) for v in data.values())
    if isinstance(data, list):
        return any(_claims_ca_verified(v) for v in data)
    return False


def collect(sources: dict[str, Path | None]) -> tuple[list[tuple[str, Path]], list[str]]:
    files, missing = [], []
    for key, _label in SECTIONS:
        src = sources.get(key)
        if src is None or not Path(src).is_dir():
            missing.append(key)
            continue
        for f in sorted(Path(src).iterdir()):
            if not f.is_file() or f.suffix not in EXTS:
                continue
            if f.suffix == ".json":
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                except ValueError:
                    data = None
                if data is not None and _claims_ca_verified(data):
                    raise CaRefused(f"{f.name} claims ca_verified true; refused (D9). Nothing was written.")
            files.append((key, f))
    return files, missing


def checklist_text(period: str, missing: list[str], counts: dict[str, int]) -> str:
    lines = [f"# CA sign-off checklist: {period}", "", CA_WARNING, "", "## Files per section"]
    for key, label in SECTIONS:
        state = "MISSING: no source folder given" if key in missing else f"{counts.get(key, 0)} file(s)"
        lines.append(f"- {label}: {state}")
    lines += ["", "## Review items"] + [f"- [ ] {item}" for item in CHECKLIST]
    lines += ["", "## Sign-off (completed by the CA, not by this tool)",
              "- CA name: ______________________",
              "- Date: ______________________",
              "- Signature: ______________________", "",
              "Status of this pack: PENDING_CA_REVIEW. ca_verified: false (D9)."]
    return "\n".join(lines) + "\n"


def build(period: str, sources: dict[str, Path | None], out_root: Path = DEFAULT_STAGING_DIR) -> dict:
    if not PERIOD_RE.match(period or ""):
        raise CaPackError("period must be YYYY-MM")
    yyyymm = period.replace("-", "")
    files, missing = collect(sources)
    if not files:
        raise CaPackError("no source files found for this period")
    out = out_root / f"ca_review_pack_{yyyymm}"
    tmp = out_root / f".building_ca_review_pack_{yyyymm}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    entries, counts = [], {}
    for key, f in files:
        dest_dir = tmp / key
        dest_dir.mkdir(exist_ok=True)
        shutil.copy2(f, dest_dir / f.name)
        counts[key] = counts.get(key, 0) + 1
        entries.append({"section": key, "path": f"{key}/{f.name}", "sha256": sha256_of(dest_dir / f.name),
                        "bytes": (dest_dir / f.name).stat().st_size})
    manifest = {"period": period, "generated_at": now_ist().isoformat(timespec="seconds"),
                "status": "PENDING_CA_REVIEW", "ca_verified": False, "warning": CA_WARNING,
                "sections_missing": missing, "file_count": len(entries), "files": entries}
    (tmp / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (tmp / "SHA256SUMS.txt").write_text("".join(f"{e['sha256']}  {e['path']}\n" for e in entries), encoding="utf-8")
    (tmp / "CA_SIGN_OFF_CHECKLIST.md").write_text(checklist_text(period, missing, counts), encoding="utf-8")
    if out.exists():
        shutil.rmtree(out)
    tmp.rename(out)
    return {**manifest, "folder": str(out)}


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monthly CA review pack (local bundling; D9 ca_verified false).")
    parser.add_argument("--period", required=True, help="YYYY-MM")
    parser.add_argument("--gst-dir", type=Path)
    parser.add_argument("--tds-dir", type=Path)
    parser.add_argument("--msme-dir", type=Path)
    parser.add_argument("--recon-dir", type=Path)
    parser.add_argument("--out-root", type=Path, default=DEFAULT_STAGING_DIR)
    args = parser.parse_args(argv)
    sources = {"gst": args.gst_dir, "tds_194o": args.tds_dir, "msme": args.msme_dir, "reconciliation": args.recon_dir}
    try:
        result = build(args.period, sources, args.out_root)
    except CaRefused as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    except CaPackError as exc:
        print(json.dumps({"status": "INVALID", "reason": str(exc)}, indent=2))
        return EXIT_INVALID
    print(json.dumps({"status": "PENDING_CA_REVIEW", "ca_verified": False, "folder": result["folder"],
                      "file_count": result["file_count"], "sections_missing": result["sections_missing"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
