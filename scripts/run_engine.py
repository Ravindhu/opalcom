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

import re

import safe_pause
from ai_cost_governor import halt_signal, status as ai_status
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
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


API_ERROR = re.compile(r"ErpError|HTTPError|URLError|TimeoutError|ConnectionError")


def digest_lines(results: dict) -> list[str]:
    labels = {"flipkart-orders": "Flipkart orders", "meesho-orders": "Meesho orders", "tds-msme": "TDS / MSME"}
    lines = []
    pause = results.get("safe-pause", {})
    if pause.get("status") == "PAUSED":
        lines.append("SAFE PAUSE ACTIVE: " + ", ".join(pause.get("reasons", [])) +
                     ". Proposals and live execution are halted until the promoter resumes (D10).")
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



# ---- Autonomous suite steps (build spec §1, §3, §6-§8). All local; PENDING outputs only. ----
# Each step runs only when its input file is present in the input folder (fixtures in the verifier run).
AUTOMATION_GLOBS = {
    "wave-picker": "*open_sales_orders*",
    "cod-firewall": "*cod_orders*",
    "shiprocket-stage": "*shiprocket_orders*",
    "ad-margin": "*ad_sku_metrics*",
    "bank-od": "*bank_statement*",
    "dead-stock": "*inventory_aging*",
}
PACKAGING_BOM = REPO_ROOT / "data" / "packaging_bom.json"
LEDGER_EMAILS = REPO_ROOT / "data" / "processed_emails.json"
SKIP = "SKIPPED"


def _first(input_dir: Path, pattern: str) -> Path | None:
    matches = sorted(input_dir.glob(pattern)) if input_dir.exists() else []
    return matches[0] if matches else None


def email_step(dry_run: bool, staging_dir: Path | None) -> Step:
    """Dry-run only inside the full cycle. Live IMAP runs on its own timer (fetch_email_reports.py --live)."""

    def step(_results: dict) -> dict:
        if not dry_run:
            return {"status": SKIP, "reason": "live email fetch runs on its own timer", "files": [], "proposals": []}
        import fetch_email_reports as fer  # noqa: PLC0415
        report = fer.process_messages(fer.fixture_messages(), load_bytes=fer.fixture_loader, config=fer.load_routes(),
                                      ledger_path=LEDGER_EMAILS, staging_dir=staging_dir or DEFAULT_STAGING_DIR,
                                      repo_root=REPO_ROOT, dry_run=True, runner=None)
        return {"status": "OK", "saved": len(report["saved"]), "skipped": len(report["skipped"]),
                "errors": len(report["errors"]), "proposals": []}

    return step


def wave_step(input_dir: Path, staging_dir: Path | None) -> Step:
    def step(_results: dict) -> dict:
        src = _first(input_dir, AUTOMATION_GLOBS["wave-picker"])
        if src is None:
            return {"status": SKIP, "reason": f"no file matching {AUTOMATION_GLOBS['wave-picker']}", "files": [], "proposals": []}
        if not PACKAGING_BOM.exists():
            return {"status": SKIP, "reason": "data/packaging_bom.json not configured; no material issues staged", "files": [], "proposals": []}
        import wave_picker as wp  # noqa: PLC0415
        bom, stock = wp.load_bom(PACKAGING_BOM)
        plan = wp.plan_wave(wp.read_orders_csv(src), bom, stock)
        out = wp.write_outputs(plan, staging_dir or DEFAULT_STAGING_DIR, now_ist().strftime("%Y%m%d"), dry_run=True)
        return {"status": "OK", "file": src.name, "picks": sum(1 for r in plan["picklist"] if r["decision"] == "PICK"),
                "blocked": len(plan["blocked"]), "files_written": len(out["picklist_files"]) + len(out["material_issue_files"]),
                "proposals": out["material_issue_files"]}

    return step


def cod_step(input_dir: Path, staging_dir: Path | None) -> Step:
    def step(_results: dict) -> dict:
        src = _first(input_dir, AUTOMATION_GLOBS["cod-firewall"])
        if src is None:
            return {"status": SKIP, "reason": f"no file matching {AUTOMATION_GLOBS['cod-firewall']}", "files": [], "proposals": []}
        import cod_firewall as cf  # noqa: PLC0415
        from courier_rate_analyzer import load_card, RATE_CARD  # noqa: PLC0415
        from config_util import load_automation_rules  # noqa: PLC0415
        card, _ = load_card(RATE_CARD)
        decisions = [cf.decide(o, card, load_automation_rules()) for o in cf.load_orders(src)]
        files = cf.stage_decisions(decisions, staging_dir or DEFAULT_STAGING_DIR, now_ist().strftime("%Y%m%d"))
        return {"status": "OK", "file": src.name, "counts": {k: sum(1 for d in decisions if d["decision"] == k) for k in cf.DECISIONS},
                "proposals": files}

    return step


def shiprocket_step(input_dir: Path, staging_dir: Path | None) -> Step:
    """Stages AWB proposals only. The firewall runs inside stage_booking, so no order can skip it."""

    def step(_results: dict) -> dict:
        src = _first(input_dir, AUTOMATION_GLOBS["shiprocket-stage"])
        if src is None:
            return {"status": SKIP, "reason": f"no file matching {AUTOMATION_GLOBS['shiprocket-stage']}", "files": [], "proposals": []}
        import sync_shiprocket as sr  # noqa: PLC0415
        from courier_rate_analyzer import load_card, RATE_CARD  # noqa: PLC0415
        from config_util import load_automation_rules  # noqa: PLC0415
        card, _ = load_card(RATE_CARD)
        results = [sr.stage_booking(o, card, load_automation_rules(), {}, dry_run=True, stamp=now_ist().strftime("%Y%m%d"),
                                    staging_dir=staging_dir or DEFAULT_STAGING_DIR) for o in sr.read_orders(src)]
        outcomes: dict[str, int] = {}
        for r in results:
            outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
        staged = [r["file"] for r in results if r["outcome"] == "STAGED"]
        return {"status": "OK", "file": src.name, "outcomes": outcomes, "proposals": staged}

    return step


def ad_step(input_dir: Path, staging_dir: Path | None) -> Step:
    def step(_results: dict) -> dict:
        src = _first(input_dir, AUTOMATION_GLOBS["ad-margin"])
        if src is None:
            return {"status": SKIP, "reason": f"no file matching {AUTOMATION_GLOBS['ad-margin']}", "files": [], "proposals": []}
        import ad_margin_controller as amc  # noqa: PLC0415
        from config_util import load_automation_rules  # noqa: PLC0415
        out = amc.run_controller(amc.read_metrics(src), load_automation_rules(), staging_dir or DEFAULT_STAGING_DIR,
                                 now_ist().strftime("%Y%m%d"), dry_run=True)
        return {"status": "OK", "file": src.name, "skus": out["skus"], "proposal_count": out["proposal_count"],
                "proposals": out["files"]}

    return step


def bank_step(input_dir: Path, staging_dir: Path | None) -> Step:
    def step(_results: dict) -> dict:
        bank = _first(input_dir, AUTOMATION_GLOBS["bank-od"])
        settle = _first(input_dir, "*settlements*")
        dp = _first(input_dir, "*dp_inputs*")
        if not (bank and settle and dp):
            return {"status": SKIP, "reason": "needs bank statement, settlements and dp_inputs files", "files": [], "proposals": []}
        import bank_od_and_liquidation as bol  # noqa: PLC0415
        from config_util import load_automation_rules  # noqa: PLC0415
        from approval_store import stage_pending  # noqa: PLC0415
        rules = load_automation_rules()
        recon = bol.reconcile(bol.read_csv(bank, ["txn_date", "description", "debit_inr", "credit_inr", "utr"]),
                              bol.read_csv(settle, ["channel", "settlement_id", "settlement_date", "amount_inr", "utr"]),
                              int(rules["bank"]["neft_match_window_days"]))
        dpr = bol.drawing_power(json.loads(dp.read_text(encoding="utf-8")), rules)
        path = stage_pending(staging_dir or DEFAULT_STAGING_DIR, f"bank_od_{now_ist():%Y%m%d}.json", "bank_od_report",
                             {"reconciliation": recon, "drawing_power": dpr, "ca_verified": False})
        return {"status": "OK", "reconciliation_summary": recon["summary"], "drawing_power_inr": dpr["breakdown"]["drawing_power_inr"],
                "proposals": [str(path)]}

    return step


def proposals_staged(proposals: list[dict]) -> list[dict]:
    return [p for p in proposals if p["status"] == "PROPOSED"]


def dead_stock_step(input_dir: Path, staging_dir: Path | None) -> Step:
    def step(_results: dict) -> dict:
        src = _first(input_dir, AUTOMATION_GLOBS["dead-stock"])
        if src is None:
            return {"status": SKIP, "reason": f"no file matching {AUTOMATION_GLOBS['dead-stock']}", "files": [], "proposals": []}
        import bank_od_and_liquidation as bol  # noqa: PLC0415
        from config_util import load_automation_rules  # noqa: PLC0415
        from approval_store import stage_pending  # noqa: PLC0415
        rows = bol.read_csv(src, ["sku_code", "qty_on_hand", "unit_cost_inr", "price_inc_gst", "gst_pct", "fee_pct", "days_since_last_sale"])
        today = now_ist().date()
        files = []
        proposals = bol.dead_stock_bundles(rows, load_automation_rules(), today)
        for p in proposals:
            if p["status"] == "PROPOSED":
                files.append(str(stage_pending(staging_dir or DEFAULT_STAGING_DIR,
                                               f"dead_stock_bundle_{p['slow_sku']}_{p['bestseller_sku']}_{today:%Y%m%d}.json",
                                               "dead_stock_bundle_proposal", p)))
        alerts = bol.aging_alerts(rows, load_automation_rules(), today)
        aging_path = None
        if alerts:
            aging_path = str(stage_pending(staging_dir or DEFAULT_STAGING_DIR,
                                           f"dead_stock_aging_{today:%Y%m%d}.json", "dead_stock_aging_report",
                                           {"alerts": alerts, "ca_verified": False, "live_effect": "none"}))
            files.append(aging_path)
        return {"status": "OK", "file": src.name, "bundles_proposed": len(proposals_staged(proposals)), "aging_alerts": len(alerts),
                "proposals": files}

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


def brand_registry_step(staging_dir: Path | None) -> Step:
    """Brand Registry checklist. Dry-run only; stages one PENDING summary, never submits."""
    def step(_results: dict) -> dict:
        import brand_registry_filing as brf  # noqa: PLC0415
        today = now_ist().date()
        filing = brf.build_filing(brf.load_profile(brf.PROFILE_PATH), brf.VAULT_DIR, today)
        path = brf.stage(filing, staging_dir or DEFAULT_STAGING_DIR, f"{today:%Y%m%d}")
        return {"status": "OK", "ready_for_submission": filing["ready_for_submission"], "blockers": len(filing["blockers"]),
                "files": [str(path)], "proposals": []}
    return step


def execute_step(staging_dir: Path | None) -> Step:
    """Final step. Plans APPROVED records only; live execution is run separately with --live and OPALCOM_LIVE_ENABLED=1."""
    def step(_results: dict) -> dict:
        import execute_approved as ea  # noqa: PLC0415
        out = ea.execute_dry_run(staging_dir or DEFAULT_STAGING_DIR)
        return {"status": "OK", "mode": out["mode"], "scanned": out["scanned"], "counts": out["counts"],
                "files": [], "proposals": []}
    return step


def build_full_cycle_steps(input_dir: Path, as_of: str | None, staging_dir: Path | None, notify: bool,
                           dry_run: bool = False) -> list[tuple[str, Step]]:
    """Dependency order: email intake, then supply (wave, COD firewall), then the AWB stage that uses the
    firewall, then margin and cash controllers, then the existing ledgers, then the digest."""
    return [
        ("email-fetch", email_step(dry_run, staging_dir)),
        ("wave-picker", wave_step(input_dir, staging_dir)),
        ("cod-firewall", cod_step(input_dir, staging_dir)),
        ("shiprocket-stage", shiprocket_step(input_dir, staging_dir)),
        ("ad-margin", ad_step(input_dir, staging_dir)),
        ("bank-od", bank_step(input_dir, staging_dir)),
        ("dead-stock", dead_stock_step(input_dir, staging_dir)),
        ("flipkart-orders", job_step("flipkart-orders", input_dir, as_of, staging_dir)),
        ("meesho-orders", job_step("meesho-orders", input_dir, as_of, staging_dir)),
        ("tds-msme", job_step("tds-msme", input_dir, as_of, staging_dir)),
        ("ai-cost-governor", ai_step),
        ("brand-registry", brand_registry_step(staging_dir)),
        ("ceo-digest", digest_step(notify)),
        ("execute-approved", execute_step(staging_dir)),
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
        ai_halt = halt_signal(ai_status(now_ist().date()))
        # Only the operational run (--notify) may record triggers. A dry-run reads the stored pause and honours it.
        operational = bool(args.notify) and not args.dry_run
        try:
            if operational:
                safe_pause.enforce(ai_halt=ai_halt)
            else:
                safe_pause.check()
        except safe_pause.SafePauseActive as exc:
            # Paused: no proposal step runs. The digest still goes out so the promoter sees why.
            results = {"safe-pause": {"status": "PAUSED", "reasons": exc.reasons}}
            import marketplace_holiday_mode  # local import: keeps run_engine's import graph unchanged
            holiday = marketplace_holiday_mode.stage_for_pause(safe_pause.status(), args.staging_dir or DEFAULT_STAGING_DIR)
            results["holiday-mode"] = {"status": "OK", "staged": [str(h) for h in holiday]}
            digest = digest_step(args.notify)(results)
            report = {"mode": "full-cycle", "as_of": as_of, "status": "PAUSED", "reasons": exc.reasons,
                      "digest": digest.get("lines", []), "delivery": digest.get("delivery", {})}
            print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
            return REFUSED
        results = run_full_cycle(build_full_cycle_steps(args.input_dir, args.as_of, args.staging_dir, args.notify, dry_run=args.dry_run))
        for name, module in results.items():
            for breach in module.get("compliance_breach", []) or []:
                if operational:
                    safe_pause.record_breach(name, str(breach))
        api_failed = any(m.get("status") == "ERROR" and API_ERROR.search(str(m.get("error", "")))
                         for m in results.values())
        if operational:
            safe_pause.record_api_outcome(ok=not api_failed)
            safe_pause.evaluate({"ai_spend_halt": ai_halt})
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
