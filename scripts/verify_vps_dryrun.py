"""Pre-run check for a fresh clone or the VPS. Runs dry-run self-tests only.

Checks, in order:
  1. Python 3.11+ and every pin in requirements.txt installed at the pinned version.
  2. .env present on the VPS; locally falls back to .env.example (WARN, FAIL with --require-env).
     .env.example must hold no secret values; .env must be listed in .gitignore.
  2b. No hardcoded VPS path in scripts/, scripts/config/, skills/, CLAUDE.md, context.md (D5);
      tds_msme_rules.json has the reference-date and agreement keys and ca_verified false.
  3. Dry-run self-tests on the fixtures in scripts/tests/fixtures/:
       sync_flipkart_csv.py, sync_meesho_csv.py, tds_msme_guard.py, run_engine.py
  4. Each script refuses --live with exit code 3.
  5. Warnings print: provisional channel mapping and CA-unverified TDS rules.
  6. Every PENDING proposal written by the runs sits in data/staging_approvals/ and reads status PENDING.

Exit code 0 if no FAIL, 1 otherwise. Writes only PENDING files to data/staging_approvals/
(gitignored). Makes no network calls.

Usage:
  python3 scripts/verify_vps_dryrun.py [--require-env]
"""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
FIXTURES = SCRIPTS / "tests" / "fixtures"
STAGING = REPO_ROOT / "data" / "staging_approvals"
AS_OF = "2026-12-18"

RESULTS: list[tuple[str, str, str]] = []  # (status, check, detail)


def record(status: str, check: str, detail: str = "") -> None:
    RESULTS.append((status, check, detail))


def run_cmd(args: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, encoding="utf-8", cwd=REPO_ROOT
    )
    return proc.returncode, proc.stdout, proc.stderr


def parse_json(text: str) -> dict | None:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def check_python_and_deps() -> None:
    if sys.version_info >= (3, 11):
        record("PASS", "python >= 3.11", sys.version.split()[0])
    else:
        record("FAIL", "python >= 3.11", f"found {sys.version.split()[0]}")

    req_file = REPO_ROOT / "requirements.txt"
    if not req_file.exists():
        record("FAIL", "requirements.txt present")
        return
    for raw in req_file.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name, _, pinned = line.partition("==")
        try:
            installed = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            record("FAIL", f"dependency {name}", f"not installed; pip install -r requirements.txt")
            continue
        if pinned and installed != pinned:
            record("FAIL", f"dependency {name}", f"installed {installed}, pinned {pinned}")
        else:
            record("PASS", f"dependency {name}", installed)


def check_env(require_env: bool) -> None:
    """Use .env on the VPS. Locally, fall back to .env.example (WARN) unless --require-env."""
    if (REPO_ROOT / ".env").exists():
        record("PASS", ".env present")
    else:
        example = REPO_ROOT / ".env.example"
        if example.exists():
            record(
                "FAIL" if require_env else "WARN",
                ".env present",
                "not found; falling back to .env.example (local test mode)" if not require_env else "not found",
            )
            secret_lines = [
                line for line in example.read_text(encoding="utf-8").splitlines()
                if line.split("=", 1)[0].strip().endswith(("_KEY", "_SECRET", "_TOKEN", "_PASSWORD"))
                and "=" in line and line.split("=", 1)[1].strip()
            ]
            record("FAIL" if secret_lines else "PASS", ".env.example holds no secret values",
                   f"{len(secret_lines)} secret line(s) with values" if secret_lines else "")
        else:
            record("FAIL", ".env present", "neither .env nor .env.example found")
    gitignore = REPO_ROOT / ".gitignore"
    ignored = gitignore.exists() and any(
        line.strip() in (".env", "/.env") for line in gitignore.read_text(encoding="utf-8").splitlines()
    )
    record("PASS" if ignored else "FAIL", ".env listed in .gitignore")


def check_repo_paths() -> None:
    """Runtime code, configs, skills and the rule files must not hardcode the VPS path (D5)."""
    needle = "/opt/" + "ecommerce-brain"  # split so this file does not match itself
    targets = list((SCRIPTS).rglob("*.py")) + list((SCRIPTS / "config").rglob("*.json"))
    targets += list((REPO_ROOT / "skills").rglob("SKILL.md"))
    targets += [REPO_ROOT / "CLAUDE.md", REPO_ROOT / "context.md"]
    hits = []
    for path in targets:
        if path.name == "verify_vps_dryrun.py" or not path.exists():
            continue
        if needle in path.read_text(encoding="utf-8"):
            hits.append(str(path.relative_to(REPO_ROOT)))
    if hits:
        record("FAIL", "no hardcoded VPS path in runtime code, configs, skills, rule files", ", ".join(hits))
    else:
        record("PASS", "no hardcoded VPS path in runtime code, configs, skills, rule files")


def check_rules_file() -> None:
    rules = json.loads((SCRIPTS / "config" / "tds_msme_rules.json").read_text(encoding="utf-8"))
    required = ("reference_date_field", "agreement_days_limit", "no_agreement_days_limit")
    missing = [k for k in required if k not in rules]
    if missing:
        record("FAIL", "tds_msme_rules.json keys", f"missing {missing}")
    else:
        record("PASS", "tds_msme_rules.json keys", f"{rules['agreement_days_limit']}/{rules['no_agreement_days_limit']} days")
    if rules.get("ca_verified") is False:
        record("PASS", "ca_verified is false (CA sign-off pending)")
    else:
        record("FAIL", "ca_verified is false (CA sign-off pending)", f"found {rules.get('ca_verified')!r}")


def check_dry_runs() -> list[Path]:
    """Run each script and run_engine on fixtures. Return the PENDING files they wrote."""
    jobs = [
        ("sync_flipkart_csv.py", [str(SCRIPTS / "sync_flipkart_csv.py"), "--input", str(FIXTURES / "flipkart_sample.csv")], "proposal_file"),
        ("sync_meesho_csv.py", [str(SCRIPTS / "sync_meesho_csv.py"), "--input", str(FIXTURES / "meesho_sample.csv")], "proposal_file"),
        ("tds_msme_guard.py", [str(SCRIPTS / "tds_msme_guard.py"), "--input", str(FIXTURES / "payables_sample.csv"), "--as-of", AS_OF], "proposal_files"),
        ("run_engine.py", [str(SCRIPTS / "run_engine.py"), "--dry-run", "--job", "tds-msme", "--input", str(FIXTURES / "payables_sample.csv"), "--as-of", AS_OF], "proposal_files"),
    ]
    pending: list[Path] = []
    for name, args, key in jobs:
        code, out, err = run_cmd(args)
        data = parse_json(out)
        if code != 0 or data is None:
            record("FAIL", f"dry-run self-test: {name}", f"exit {code}; {err.strip()[:200]}")
            continue
        record("PASS", f"dry-run self-test: {name}", f"run_id {data.get('run_id', '?')}")

        # Warnings must print.
        if name.startswith("tds") or name == "run_engine.py":
            if "CA sign-off" in str(data.get("warning", "")):
                record("PASS", f"CA-unverified warning: {name}")
            else:
                record("FAIL", f"CA-unverified warning: {name}", "warning missing from output")
        else:
            if "provisional" in str(data.get("warning", "")):
                record("PASS", f"provisional mapping warning: {name}")
            else:
                record("FAIL", f"provisional mapping warning: {name}", "warning missing from output")

        files = data.get(key) if isinstance(data.get(key), list) else [data.get(key)]
        for f in files:
            if f:
                pending.append(Path(f))
    return pending


def check_live_refused() -> None:
    cases = [
        ("sync_flipkart_csv.py", [str(SCRIPTS / "sync_flipkart_csv.py"), "--input", str(FIXTURES / "flipkart_sample.csv"), "--live"]),
        ("sync_meesho_csv.py", [str(SCRIPTS / "sync_meesho_csv.py"), "--input", str(FIXTURES / "meesho_sample.csv"), "--live"]),
        ("tds_msme_guard.py", [str(SCRIPTS / "tds_msme_guard.py"), "--input", str(FIXTURES / "payables_sample.csv"), "--live"]),
        ("run_engine.py", [str(SCRIPTS / "run_engine.py"), "--dry-run", "--live", "--job", "tds-msme", "--input", str(FIXTURES / "payables_sample.csv")]),
    ]
    for name, args in cases:
        code, _, _ = run_cmd(args)
        if code == 3:
            record("PASS", f"--live refused: {name}")
        else:
            record("FAIL", f"--live refused: {name}", f"exit {code}, expected 3")


def check_pending_files(paths: list[Path]) -> None:
    if os.environ.get("STAGING_DIR"):
        record("WARN", "staging dir override", f"STAGING_DIR={os.environ['STAGING_DIR']} is set; default is data/staging_approvals/")
    if not paths:
        record("FAIL", "PENDING proposals written", "no proposal files reported by the runs")
        return
    for path in paths:
        try:
            inside = path.resolve().is_relative_to(STAGING.resolve())
        except OSError:
            inside = False
        if not path.exists():
            record("FAIL", f"PENDING file exists: {path.name}", "file not found")
            continue
        if not inside:
            record("FAIL", f"PENDING file in staging: {path.name}", f"outside {STAGING}")
            continue
        status = (parse_json(path.read_text(encoding="utf-8")) or {}).get("status")
        if status == "PENDING":
            record("PASS", f"PENDING in data/staging_approvals: {path.name}")
        else:
            record("FAIL", f"PENDING in data/staging_approvals: {path.name}", f"status={status!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dry-run self-test for a fresh clone or the VPS.")
    parser.add_argument("--require-env", action="store_true", help="Fail (not warn) when .env is missing.")
    args = parser.parse_args(argv)

    check_python_and_deps()
    check_env(args.require_env)
    check_repo_paths()
    check_rules_file()
    pending = check_dry_runs()
    check_live_refused()
    check_pending_files(pending)

    width = max(len(c) for _, c, _ in RESULTS)
    for status, check, detail in RESULTS:
        line = f"[{status:4}] {check.ljust(width)}"
        print(f"{line}  {detail}".rstrip())
    fails = sum(1 for s, _, _ in RESULTS if s == "FAIL")
    warns = sum(1 for s, _, _ in RESULTS if s == "WARN")
    print(f"\n{len(RESULTS)} checks: {len(RESULTS) - fails - warns} passed, {warns} warning(s), {fails} failed.")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
