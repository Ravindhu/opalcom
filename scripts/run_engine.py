"""Dry-run dispatcher and unified daily cycle for the MVP scripts.

Modes
  --mode job (default)   run one job: --job NAME --input FILE
  --mode full-cycle      run every active MVP check in sequence:
                           flipkart-orders, meesho-orders, tds-msme (over --input-dir),
                           ai-cost-governor status, ceo-digest.
                         Each module runs in its own try/except. One module's error is
                         recorded as ERROR and never blocks the others.

Business modules always run as dry runs and write PENDING proposals only (CLAUDE.md §2A,
AGENTS.md §3). Live mode is not implemented and is refused (exit 3).

The one non-dry-run path is --mode full-cycle --notify. It sends the CEO Digest to Telegram,
and only when TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are real values. Otherwise the digest is
written to data/staging_approvals/last_digest.txt. The systemd timer uses this path.

Usage:
  python3 scripts/run_engine.py --dry-run --job meesho-orders --input scripts/tests/fixtures/meesho_sample.csv
  python3 scripts/run_engine.py --dry-run --mode full-cycle [--input-dir data/imports]
  python3 scripts/run_engine.py --mode full-cycle --notify          (systemd timer)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Callable

from ai_cost_governor import status as ai_status
from common import REPO_ROOT, load_env, now_ist
from send_digest import deliver

HERE = Path(__file__).resolve().parent
DEFAULT_INPUT_DIR = REPO_ROOT / "data" / "imports"
REFUSED = 3

JOBS = {
    "flipkart-orders": "sync_flipkart_csv.py",
    "meesho-orders": "sync_meesho_csv.py",
    "tds-msme": "tds_msme_guard.py",
}
# Which files in the input folder feed each job (matched by name).
FILE_GLOBS = {"flipkart-orders": "*flipkart*", "meesho-orders": "*meesho*", "tds-msme": "payables*"}
SUMMARY_KEYS = ("run_id", "status", "orders_valid", "unpaid_items", "accrued_tds_estimate", "total_payable_unpaid", "warning")

Step = Callable[[dict], dict]


def run_job(job: str, input_path: Path, as_of: str | None = None, staging_dir: Path | None = None) -> tuple[int, str, str]:
    cmd = [sys.executable, str(HERE / JOBS[job]), "--input", str(input_path)]
    if as_of and job == "tds-msme":
        cmd += ["--as-of", as_of]
    if staging_dir:
        cmd += ["--staging-dir", str(staging_dir)]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    return proc.returncode, proc.stdout, proc.stderr


def parse_json(text: str) -> dict | None:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def proposals_of(data: dict) -> list[str]:
    found = [data["proposal_file"]] if data.get("proposal_file") else []
    return found + list(data.get("proposal_files") or [])


def job_step(job: str, input_dir: Path, as_of: str | None, staging_dir: Path | None) -> Step:
    """Run a job on every matching file in input_dir. REJECTED files are reported, not raised."""

    def step(_results: dict) -> dict:
        files = sorted(input_dir.glob(FILE_GLOBS[job])) if input_dir.exists() else []
        if not files:
            return {"status": "SKIPPED", "reason": f"no files matching {FILE_GLOBS[job]} in {input_dir}", "files": [], "proposals": []}
        files_out, proposals = [], []
        for path in files:
            code, out, err = run_job(job, path, as_of, staging_dir)
            data = parse_json(out)
            if code == 0 and data is not None:
                entry = {"file": path.name, **{k: data[k] for k in SUMMARY_KEYS if k in data}}
                entry["exceptions"] = len(data.get("exceptions", []))
                files_out.append(entry)
                proposals += proposals_of(data)
            elif code == 2 and data is not None:
                files_out.append({"file": path.name, "status": "REJECTED", "missing_columns": data.get("missing_columns")})
            else:
                raise RuntimeError(f"{path.name}: exit {code}: {(err or out).strip()[:200]}")
        return {"status": "OK", "files": files_out, "proposals": proposals}

    return step


def ai_step(_results: dict) -> dict:
    state = ai_status(now_ist().date())
    return {"status": "OK" if state["state"] == "OK" else "ATTENTION", **state}


def digest_lines(results: dict) -> list[str]:
    labels = {"flipkart-orders": "Flipkart orders", "meesho-orders": "Meesho orders", "tds-msme": "TDS / MSME"}
    lines = []
    for name, label in labels.items():
        module = results.get(name, {})
        if module.get("status") == "ERROR":
            lines.append(f"{label}: ERROR {module['error']}")
        elif module.get("status") == "SKIPPED":
            lines.append(f"{label}: skipped ({module['reason']})")
        else:
            for f in module.get("files", []):
                if name == "tds-msme":
                    lines.append(
                        f"{label}: {f['file']} - {f.get('unpaid_items')} unpaid invoices, "
                        f"accrued TDS estimate {f.get('accrued_tds_estimate')}, "
                        f"payable after TDS {f.get('total_payable_unpaid')} (CA sign-off pending)"
                    )
                else:
                    lines.append(f"{label}: {f['file']} - {f.get('status')}, {f.get('orders_valid', 0)} valid, {f.get('exceptions', 0)} exceptions")
    ai = results.get("ai-cost-governor", {})
    if ai.get("status") == "ERROR":
        lines.append(f"AI spend: ERROR {ai['error']}")
    elif ai:
        lines.append(f"AI spend today: INR {ai['spend_today_inr']} of INR {ai['cap_inr']} cap ({ai['percent_of_cap']}%), state {ai['state']}")
    return lines


def digest_step(notify: bool) -> Step:
    """Compile the digest from earlier modules. Sends only when notify is set (never in --dry-run)."""

    def step(results: dict) -> dict:
        lines = digest_lines(results)
        delivery = deliver(lines, dry_run=not notify)
        return {
            "status": "ATTENTION" if delivery["status"] == "SEND_FAILED" else "OK",
            "lines": lines,
            "delivery": delivery,
        }

    return step


def run_full_cycle(steps: list[tuple[str, Step]]) -> dict:
    """Run each step in its own try/except so one module's failure never blocks the others."""
    results: dict[str, dict] = {}
    for name, step in steps:
        try:
            results[name] = step(results)
        except Exception as exc:  # isolation boundary: record and continue
            results[name] = {"status": "ERROR", "error": f"{type(exc).__name__}: {exc}"}
    return results


def build_full_cycle_steps(input_dir: Path, as_of: str | None, staging_dir: Path | None, notify: bool) -> list[tuple[str, Step]]:
    return [
        ("flipkart-orders", job_step("flipkart-orders", input_dir, as_of, staging_dir)),
        ("meesho-orders", job_step("meesho-orders", input_dir, as_of, staging_dir)),
        ("tds-msme", job_step("tds-msme", input_dir, as_of, staging_dir)),
        ("ai-cost-governor", ai_step),
        ("ceo-digest", digest_step(notify)),
    ]


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Dispatch dry-run jobs or the full daily cycle.")
    parser.add_argument("--mode", choices=("job", "full-cycle"), default="job")
    parser.add_argument("--job", choices=sorted(JOBS))
    parser.add_argument("--input", type=Path, help="Single file for --mode job")
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT_DIR, help="Folder for --mode full-cycle")
    parser.add_argument("--as-of", help="YYYY-MM-DD; used by tds-msme (default today IST)")
    parser.add_argument("--staging-dir", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="Every business module runs as a dry run.")
    parser.add_argument("--notify", action="store_true", help="full-cycle only: send the digest to Telegram if credentials are real.")
    parser.add_argument("--live", action="store_true", help="Not implemented; refuses to run.")
    args = parser.parse_args(argv)

    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": "live mode is not implemented in the MVP build (CLAUDE.md §2A)"}, indent=2))
        return REFUSED
    notify_run = args.mode == "full-cycle" and args.notify
    if not args.dry_run and not notify_run:
        print(json.dumps({"status": "REFUSED", "reason": "pass --dry-run, or use --mode full-cycle --notify for the digest"}, indent=2))
        return REFUSED
    if args.notify and args.mode != "full-cycle":
        print(json.dumps({"status": "REFUSED", "reason": "--notify applies only to --mode full-cycle"}, indent=2))
        return REFUSED

    load_env(REPO_ROOT / ".env")

    if args.mode == "full-cycle":
        as_of = args.as_of or now_ist().date().isoformat()
        results = run_full_cycle(build_full_cycle_steps(args.input_dir, args.as_of, args.staging_dir, args.notify))
        errors = [name for name, module in results.items() if module.get("status") == "ERROR"]
        digest = results.get("ceo-digest", {})
        report = {
            "mode": "full-cycle",
            "as_of": as_of,
            "status": "PARTIAL" if errors else "OK",
            "errors": errors,
            "modules": {k: v for k, v in results.items() if k != "ceo-digest"},
            "digest": digest.get("lines", []),
            "delivery": digest.get("delivery", {}),
        }
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        return 1 if errors else 0

    if not args.job or not args.input:
        parser.error("--job and --input are required in job mode")
    code, out, err = run_job(args.job, args.input, args.as_of, args.staging_dir)
    sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    return code


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
