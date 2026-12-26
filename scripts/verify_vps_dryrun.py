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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from send_digest import is_placeholder  # noqa: E402  (same rule the digest uses)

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


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("\"'")
    return values


def check_env(require_env: bool) -> None:
    """Check that .env exists and is filled in. Placeholders only WARN, so local runs never fail on them."""
    example_path = REPO_ROOT / ".env.example"
    example = read_env_file(example_path) if example_path.exists() else {}
    env_path = REPO_ROOT / ".env"
    if env_path.exists():
        record("PASS", ".env present")
        env = read_env_file(env_path)
        unfilled = sorted(k for k in example if is_placeholder(env.get(k)))
        if unfilled:
            record("WARN", ".env contains unfilled placeholders", ", ".join(unfilled))
        else:
            record("PASS", ".env values filled", f"{len(example)} key(s) checked")
    elif example_path.exists():
        record(
            "FAIL" if require_env else "WARN",
            ".env present",
            "not found" if require_env else "not found; falling back to .env.example (local test mode)",
        )
    else:
        record("FAIL", ".env present", "neither .env nor .env.example found")

    if example_path.exists():
        secret_keys = [
            k for k, v in example.items()
            if k.endswith(("_KEY", "_SECRET", "_TOKEN", "_PASSWORD")) and v and not is_placeholder(v)
        ]
        if secret_keys:
            record("FAIL", ".env.example holds no secret values", f"real-looking value in {', '.join(secret_keys)}")
        else:
            record("PASS", ".env.example holds no secret values")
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
    targets += [REPO_ROOT / "CLAUDE.md", REPO_ROOT / "context.md", REPO_ROOT / "install.sh"]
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


def check_install_script() -> None:
    path = REPO_ROOT / "install.sh"
    if not path.exists():
        record("FAIL", "install.sh present")
        return
    syntax = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    record("PASS" if syntax.returncode == 0 else "FAIL", "install.sh syntax (bash -n)", syntax.stderr.strip()[:200])
    preview = subprocess.run(["bash", str(path), "--dry-run"], capture_output=True, text=True, cwd=REPO_ROOT)
    record("PASS" if preview.returncode == 0 else "FAIL", "install.sh --dry-run preview", f"exit {preview.returncode}")
    if os.access(path, os.X_OK):
        record("PASS", "install.sh executable")
    else:
        record("WARN", "install.sh executable", "run: git update-index --chmod=+x install.sh")


def check_full_cycle() -> list[Path]:
    """Run the unified cycle on the fixtures. Each module must report OK; returns its PENDING files."""
    code, out, err = run_cmd([
        str(SCRIPTS / "run_engine.py"), "--dry-run", "--mode", "full-cycle", "--input-dir", str(FIXTURES),
    ])
    data = parse_json(out)
    if code != 0 or data is None:
        record("FAIL", "full-cycle run", f"exit {code}; {err.strip()[:200]}")
        return []
    record("PASS", "full-cycle run", f"status {data.get('status')}")
    modules = data.get("modules", {})
    proposals: list[Path] = []
    for name in ("flipkart-orders", "meesho-orders", "tds-msme"):
        module = modules.get(name, {})
        if module.get("status") == "OK":
            record("PASS", f"full-cycle module: {name}", f"{len(module.get('files', []))} file(s)")
        else:
            record("FAIL", f"full-cycle module: {name}", str(module)[:200])
        proposals += [Path(p) for p in module.get("proposals", [])]
    gov = modules.get("ai-cost-governor", {})
    if gov.get("status") in ("OK", "ATTENTION"):
        record("PASS", "full-cycle module: ai-cost-governor", f"spend INR {gov.get('spend_today_inr')} of {gov.get('cap_inr')} cap")
    else:
        record("FAIL", "full-cycle module: ai-cost-governor", str(gov)[:200])
    if data.get("digest"):
        record("PASS", "full-cycle module: ceo-digest", f"{len(data['digest'])} line(s)")
    else:
        record("FAIL", "full-cycle module: ceo-digest", "no digest lines")
    return proposals


def check_china_import() -> None:
    """china-import-manager: landed-cost dry run on the shipment fixture writes PENDING output to temp staging."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="opalcom-import-") as tmp:
        staging = Path(tmp) / "staging"
        code, out, err = run_cmd([
            str(SCRIPTS / "china_import_calculator.py"), "--input",
            str(FIXTURES / "china_shipment_sample.csv"), "--dry-run", "--staging-dir", str(staging),
        ])
        data = parse_json(out) or {}
        costing = staging / "import_costing_SHP-CN-0001.json"
        ok = code == 0 and data.get("status") == "PENDING" and costing.exists()
        record("PASS" if ok else "FAIL", "china_import_calculator --dry-run costs fixture shipment (PENDING)",
               "" if ok else f"exit {code}; {err.strip()[:200]}")
        if ok:
            c = json.loads(costing.read_text(encoding="utf-8"))
            recon_ok = bool(c.get("reconciliation", {}).get("ok")) and c.get("approved_by") is None
            record("PASS" if recon_ok else "FAIL", "china import costing reconciles to manifest and is unapproved")
            ca_ok = any("CA-UNVERIFIED" in w for w in data.get("warnings", []))
            record("PASS" if ca_ok else "WARN", "china import rules flagged ca_verified: false",
                   "" if ca_ok else "CA-unverified warning missing")


def check_export_calculator() -> None:
    """export-manager: quote and FEMA dry runs on fixtures write PENDING outputs to temp staging."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="opalcom-export-") as tmp:
        staging = Path(tmp) / "staging"
        code, out, err = run_cmd([
            str(SCRIPTS / "export_calculator.py"), "--mode", "quote", "--dry-run",
            "--input", str(FIXTURES / "export_manifest_sample.csv"), "--staging-dir", str(staging),
        ])
        data = parse_json(out) or {}
        costing = staging / "export_costing_EXP-B2B-01.json"
        ok = code == 0 and data.get("status") == "PENDING" and len(data.get("exports", [])) == 3 and costing.exists()
        record("PASS" if ok else "FAIL", "export_calculator --mode quote --dry-run costs all three export models (PENDING)",
               "" if ok else f"exit {code}; {err.strip()[:200]}")
        if ok:
            c = json.loads(costing.read_text(encoding="utf-8"))
            pending_ok = c.get("status") == "PENDING" and c.get("approved_by") is None and bool(c["reconciliation"].get("ok"))
            record("PASS" if pending_ok else "FAIL", "export costing reconciles and is unapproved")
            lut_ok = any(w.startswith("PROMINENT") for w in c.get("compliance_warnings", []))
            record("PASS" if lut_ok else "WARN", "export LUT placeholder warning present",
                   "" if lut_ok else "TODO_LUT_ARN warning missing")

        code, out, err = run_cmd([
            str(SCRIPTS / "export_calculator.py"), "--mode", "fema-audit", "--dry-run",
            "--input", str(FIXTURES / "export_receivables_sample.csv"), "--as-of", "2026-12-21",
            "--staging-dir", str(staging),
        ])
        data = parse_json(out) or {}
        audit = staging / "fema_audit_2026-12-21.json"
        ok = code == 0 and data.get("status") == "PENDING" and audit.exists() and data.get("summary", {}).get("breaches", 0) >= 1
        record("PASS" if ok else "FAIL", "export_calculator --mode fema-audit --dry-run flags realization breaches (PENDING)",
               "" if ok else f"exit {code}; {err.strip()[:200]}")


def check_export_documents() -> None:
    """export-manager docs: CHA packet, shipping bill / e-BRC parse and RFD-01 draft, dry runs into temp staging."""
    import tempfile

    script = str(SCRIPTS / "export_doc_automation.py")
    with tempfile.TemporaryDirectory(prefix="opalcom-expdoc-") as tmp:
        staging = Path(tmp) / "staging"
        code, out, err = run_cmd([script, "--mode", "cha-packet", "--dry-run", "--input",
                                  str(FIXTURES / "export_manifest_sample.csv"), "--export-id", "EXP-B2B-01",
                                  "--staging-dir", str(staging)])
        data = parse_json(out) or {}
        packet = staging / "cha_packet_EXP-B2B-01"
        files_ok = all((packet / n).exists() for n in (
            "commercial_invoice_EXP-B2B-01.json", "commercial_invoice_EXP-B2B-01.md",
            "packing_list_EXP-B2B-01.csv", "cha_checklist_EXP-B2B-01.csv"))
        ok = code == 0 and data.get("status") == "PENDING" and files_ok and data.get("ready_to_send") is False
        record("PASS" if ok else "FAIL", "export_doc_automation --mode cha-packet --dry-run builds a PENDING handover packet",
               "" if ok else f"exit {code}; {err.strip()[:200]}")

        for label, fixture, dtype, expect in (
            ("shipping bill", "shipping_bill_sample.txt", "shipping-bill", "4500123456"),
            ("e-BRC", "ebrc_sample.txt", "ebrc", "EBRC-FAKE-0001"),
        ):
            code, out, err = run_cmd([script, "--mode", "parse-doc", "--dry-run", "--file",
                                      str(FIXTURES / fixture), "--staging-dir", str(staging)])
            data = parse_json(out) or {}
            fields = data.get("fields", {})
            key = "shipping_bill_no" if dtype == "shipping-bill" else "ebrc_no"
            ok = code == 0 and data.get("doc_type") == dtype and data.get("status") == "PENDING" and fields.get(key) == expect
            record("PASS" if ok else "FAIL", f"export_doc_automation --mode parse-doc --dry-run extracts the {label} fixture (PENDING)",
                   "" if ok else f"exit {code}; {err.strip()[:200]}")

        code, out, err = run_cmd([script, "--mode", "rfd01-draft", "--dry-run", "--period", "202608",
                                  "--staging-dir", str(staging)])
        data = parse_json(out) or {}
        statement = staging / "rfd01_statement3_202608.csv"
        meta = staging / "rfd01_statement3_202608.meta.json"
        ok = (code == 0 and data.get("ca_verified") is False and statement.exists() and meta.exists()
              and data.get("row_count") == 3)
        record("PASS" if ok else "FAIL", "export_doc_automation --mode rfd01-draft --dry-run builds a CA-unverified Statement 3 draft",
               "" if ok else f"exit {code}; {err.strip()[:200]}")


def check_dead_stock_aging() -> None:
    """FR-21: aging bands 30/60/90 produce info/warning/danger, read-only, from the real rules file."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        import bank_od_and_liquidation as bol
        from config_util import load_automation_rules
        from datetime import date
        rows = [{"sku_code": f"S{d}", "qty_on_hand": "3", "unit_cost_inr": "10", "days_since_last_sale": str(d)}
                for d in (29, 30, 60, 90)]
        got = {a["sku_code"]: a["severity"] for a in bol.aging_alerts(rows, load_automation_rules(), date(2026, 12, 22))}
        ok = got == {"S30": "info", "S60": "warning", "S90": "danger"}
        record("PASS" if ok else "FAIL", "dead-stock aging alerts at 30/60/90 days map to info/warning/danger",
               "" if ok else f"got {got}")
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "dead-stock aging alerts at 30/60/90 days map to info/warning/danger", str(exc)[:200])


def check_brand_registry() -> None:
    """Brand Registry: template is blocked, dry-run stages PENDING with no live effect, --live is refused."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / "staging"
        code, out, err = run_cmd([str(SCRIPTS / "brand_registry_filing.py"), "--staging-dir", str(staging), "--as-of", "2026-12-23"])
        ok = code == 0 and '"ready_for_submission": false' in out and '"status": "PENDING"' in out
        record("PASS" if ok else "FAIL", "brand registry dry-run blocks the placeholder template and stages PENDING",
               "" if ok else f"exit {code}; {(err or out).strip()[:200]}")
        code, out, err = run_cmd([str(SCRIPTS / "brand_registry_filing.py"), "--live", "--staging-dir", str(staging)])
        record("PASS" if code == 3 and "REFUSED" in out else "FAIL", "brand registry --live is refused (exit 3)")
    import brand_registry_filing as brf_check
    endpoint_ok = brf_check.load_endpoint().get("verified") is False
    record("PASS" if endpoint_ok else "FAIL", "brand registry endpoint ships unverified (live submission refuses by default)")


def check_gst_filing_packet() -> None:
    """GST packet: the dry-run for 2026-12 writes the packet with ca_verified false; --live is refused (exit 3)."""
    code, out, err = run_cmd([str(SCRIPTS / "gst_filing_prep.py"), "--period", "2026-12", "--dry-run",
                              "--registration-source", "fixture"])
    manifest = REPO_ROOT / "data" / "staging_approvals" / "gst_packet_202612" / "packet_manifest.json"
    ok = code == 0 and manifest.exists()
    doc = json.loads(manifest.read_text(encoding="utf-8")) if ok else {}
    ok = ok and doc.get("ca_verified") is False and doc.get("status") == "PENDING_CA_REVIEW"
    record("PASS" if ok else "FAIL", "GST packet dry-run writes PENDING_CA_REVIEW with ca_verified false",
           "" if ok else f"exit {code}; {(err or out).strip()[:200]}")
    code, out, err = run_cmd([str(SCRIPTS / "gst_filing_prep.py"), "--period", "2026-12", "--live"])
    record("PASS" if code == 3 and "REFUSED" in out else "FAIL", "GST packet --live is refused (exit 3)")
    draft = REPO_ROOT / "data" / "staging_approvals" / "gst_packet_202612" / "gstr3b_draft_202612.json"
    payable = ""
    if draft.exists():
        payable = json.loads(draft.read_text(encoding="utf-8")).get("table_6_1", {}).get("total_pmt06_payable_inr", "")
    record("PASS" if payable == "82386.71" else "FAIL", "GST fixture PMT-06 payable is 82386.71 (hand calculation)",
           "" if payable == "82386.71" else f"got {payable!r}")
    figures = REPO_ROOT / "data" / "staging_approvals" / "gst_packet_202612" / "filing-figures.md"
    fig_text = figures.read_text(encoding="utf-8") if figures.exists() else ""
    record("PASS" if fig_text.startswith("# DRAFT — PENDING CA REVIEW") and "ca_verified:** `false`" in fig_text else "FAIL",
           "GST filing-figures.md carries the DRAFT header and ca_verified false")
    code, out, err = run_cmd([str(SCRIPTS / "reconcile_settlements.py"), "--period", "2026-12", "--dry-run"])
    record("PASS" if code == 0 else "FAIL", "gateway reconciler dry-run runs on fixtures",
           "" if code == 0 else (err or out).strip()[:200])
    code, out, err = run_cmd([str(SCRIPTS / "erp_gst_adapter.py"), "--dry-run"])
    record("PASS" if code == 0 else "FAIL", "ERP adapter dry-run maps fixture exports (schema unverified)",
           "" if code == 0 else (err or out).strip()[:200])
    code, out, err = run_cmd([str(SCRIPTS / "erp_gst_adapter.py"), "--live"])
    record("PASS" if code == 3 and "REFUSED" in out else "FAIL", "ERP adapter --live is refused (exit 3, schema unverified)")
    code, out, err = run_cmd([str(SCRIPTS / "reconcile_settlements.py"), "--period", "2026-12", "--live"])
    record("PASS" if code == 3 and "REFUSED" in out else "FAIL", "gateway reconciler --live is refused (exit 3)")


def check_tds_msme_packets() -> None:
    """TDS packet and MSME 43B(h) tracker: dry-runs write DRAFT/PENDING outputs; --live is refused (exit 3)."""
    code, out, err = run_cmd([str(SCRIPTS / "tds_compliance_packet.py"), "--period", "2026-12", "--dry-run"])
    tds_dir = REPO_ROOT / "data" / "staging_approvals" / "tds_packet_202612"
    manifest = tds_dir / "tds_packet_manifest.json"
    doc = json.loads(manifest.read_text(encoding="utf-8")) if code == 0 and manifest.exists() else {}
    ok = doc.get("ca_verified") is False and doc.get("status") == "PENDING_CA_REVIEW"
    record("PASS" if ok else "FAIL", "TDS packet dry-run writes PENDING_CA_REVIEW with ca_verified false",
           "" if ok else f"exit {code}; {(err or out).strip()[:200]}")
    summary = tds_dir / "tds-summary.md"
    head = summary.read_text(encoding="utf-8").splitlines()[0] if summary.exists() else ""
    record("PASS" if head == "# DRAFT — PENDING CA REVIEW" else "FAIL", "TDS summary carries the DRAFT header")
    total = ""
    challan = tds_dir / "challan_totals_202612.json"
    if challan.exists():
        total = json.loads(challan.read_text(encoding="utf-8")).get("total_tds_inr", "")
    record("PASS" if total == "18600.00" else "FAIL", "TDS fixture challan total is 18600.00 (hand calculation)",
           "" if total == "18600.00" else f"got {total!r}")
    code, out, err = run_cmd([str(SCRIPTS / "tds_compliance_packet.py"), "--period", "2026-12", "--live"])
    record("PASS" if code == 3 and "REFUSED" in out else "FAIL", "TDS packet --live is refused (exit 3)")
    code, out, err = run_cmd([str(SCRIPTS / "msme_aging_tracker.py"), "--as-of", "2026-12-24", "--dry-run"])
    msme_dir = REPO_ROOT / "data" / "staging_approvals" / "msme_aging"
    digest = msme_dir / "msme_digest_20261224.json"
    counts = {}
    if code == 0 and digest.exists():
        counts = json.loads(digest.read_text(encoding="utf-8")).get("counts", {})
    ok = counts.get("BREACHED") == 2 and counts.get("DUE_WITHIN_7") == 2 and counts.get("PAID_LATE_43BH_RISK") == 1
    record("PASS" if ok else "FAIL", "MSME aging dry-run alerts: 2 breached, 2 due in 7 days, 1 paid late (as-of 2026-12-24)",
           "" if ok else f"exit {code}; counts {counts}; {(err or out).strip()[:200]}")
    code, out, err = run_cmd([str(SCRIPTS / "msme_aging_tracker.py"), "--as-of", "2026-12-24", "--dry-run",
                              "--guard-proposal", str(REPO_ROOT / "scripts" / "tests" / "fixtures" / "msme" / "guard_ap_batch_sample.json")])
    xdigest = msme_dir / "msme_digest_20261224.json"
    disagreements = json.loads(xdigest.read_text(encoding="utf-8")).get("guard_disagreements") if code == 0 and xdigest.exists() else None
    record("PASS" if disagreements == 0 else "FAIL", "MSME tracker agrees with tds_msme_guard on every unpaid Micro/Small invoice (fixture)",
           "" if disagreements == 0 else f"exit {code}; disagreements {disagreements}")
    code, out, err = run_cmd([str(SCRIPTS / "msme_aging_tracker.py"), "--as-of", "2026-12-24", "--live"])
    record("PASS" if code == 3 and "REFUSED" in out else "FAIL", "MSME aging --live is refused (exit 3)")


def check_image_sync() -> None:
    """Image sync: dry-run renders PENDING packets; --live is refused (exit 3); only APPROVED items reach the payloads;
    placeholder base URLs are refused."""
    import tempfile

    fixture_raw = REPO_ROOT / "scripts" / "tests" / "fixtures" / "image_sync" / "raw"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        code, out_txt, err = run_cmd([str(SCRIPTS / "image_sync_pipeline.py"), "--dry-run", "--input-dir", str(fixture_raw),
                                      "--out-root", str(out), "--as-of", "2026-12-25"])
        packet_path = out / "image_sync_20261225.json"
        packet = json.loads(packet_path.read_text(encoding="utf-8")) if code == 0 and packet_path.exists() else {}
        counts = packet.get("counts", {})
        ok = counts == {"PENDING": 2, "REJECTED_MISSING_MAIN": 1, "REJECTED_QUALITY": 1} and packet.get("live_effect") == "none"
        record("PASS" if ok else "FAIL", "image sync dry-run: 2 PENDING, 1 under 1000 px rejected, 1 missing main rejected",
               "" if ok else f"exit {code}; counts {counts}; {(err or out_txt).strip()[:200]}")

        code, out_txt, err = run_cmd([str(SCRIPTS / "image_sync_pipeline.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "image sync --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "image_sync_pipeline.py"), "--apply-approved", "--packet",
                                      str(packet_path), "--base-url", "https://CHANGE_ME.cdn.example.com", "--out-root", str(out)])
        record("PASS" if code == 2 else "FAIL", "image sync refuses a placeholder base URL at apply (exit 2)")

        for item in packet.get("items", []):
            if item.get("sku") == "SKU-OK-01":
                item["status"] = "APPROVED"
        packet_path.write_text(json.dumps(packet), encoding="utf-8")
        code, out_txt, err = run_cmd([str(SCRIPTS / "image_sync_pipeline.py"), "--apply-approved", "--packet", str(packet_path),
                                      "--base-url", "https://cdn.fixture-only.test/opalcom-approved-media", "--out-root", str(out),
                                      "--as-of", "2026-12-25"])
        approved_ok = code == 0 and (out / "erp_website_items_20261225.json").exists() and \
            (out / "marketplace_feeds" / "amazon_images_20261225.csv").exists()
        record("PASS" if approved_ok else "FAIL", "image sync apply: only APPROVED SKU-OK-01 gets ERPNext and feed payloads (PENDING_EXECUTION)",
               "" if approved_ok else f"exit {code}; {(err or out_txt).strip()[:200]}")


def check_growth_ops() -> None:
    """Growth and ops dry-runs (inventory ROP, WhatsApp engine, B2B credit, studio prep): PENDING outputs, fixture counts,
    and --live refused with exit 3 for each script."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        code, out_txt, err = run_cmd([str(SCRIPTS / "inventory_forecast.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "po_reorder_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        ok = doc.get("status") == "PENDING" and doc.get("total_order_value_inr") == "4500.00" and len(doc.get("po_lines", [])) == 1
        record("PASS" if ok else "FAIL", "inventory ROP dry-run stages one PENDING PO line (SKU-C-03, INR 4500.00)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "inventory_forecast.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "inventory forecaster --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "whatsapp_support_engine.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "whatsapp_support_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        ok = doc.get("status") == "PENDING" and len(doc.get("outbound_templates", [])) == 4 and len(doc.get("inbound_drafts", [])) == 5
        record("PASS" if ok else "FAIL", "WhatsApp engine dry-run: 4 template payloads, 5 PENDING inbound drafts",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "whatsapp_support_engine.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "WhatsApp engine --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "b2b_credit_guard.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "b2b_credit_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        ok = doc.get("status") == "PENDING" and doc.get("hold_count") == 1 and doc.get("reminder_count") == 3
        record("PASS" if ok else "FAIL", "B2B credit guard dry-run: 1 dispatch hold (PENDING override), 3 reminder drafts",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "b2b_credit_guard.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "B2B credit guard --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "studio_photo_prep.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "studio_prep_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        counts = doc.get("counts", {})
        ok = counts == {"PENDING": 2, "REJECTED_NO_SUBJECT": 1, "REJECTED_QUALITY": 1}
        record("PASS" if ok else "FAIL", "studio prep dry-run: 2 PENDING mains, 1 no-subject and 1 size rejection",
               "" if ok else f"exit {code}; counts {counts}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "studio_photo_prep.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "studio prep --live is refused (exit 3)")


def check_advanced_scaling() -> None:
    """Advanced scaling dry-runs (Buy-Box intel, SKU contribution matrix, D2C retention, IST allocator, e-invoice and
    e-way bill bridge): PENDING outputs with fixture counts, the absent-profile GSTIN block, no fixture GSTIN in the
    output, and --live refused with exit 3 for each script."""
    import tempfile

    fixture_gstin = "33AAAAA0000A1Z5"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        code, out_txt, err = run_cmd([str(SCRIPTS / "competitor_buybox_intel.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "buybox_reprice_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        ok = doc.get("status") == "PENDING" and doc.get("counts") == {
            "BUYBOX_DEFENSE_DROP": 1, "LOCKED": 1, "MARGIN_CAPTURE_HIKE": 1, "NO_SIGNAL": 2}
        record("PASS" if ok else "FAIL", "Buy-Box intel dry-run: 1 hike, 1 defence drop, 1 deal lock, 2 no-signal (PENDING)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "competitor_buybox_intel.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "Buy-Box intel --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "sku_contribution_matrix.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "sku_portfolio_actions_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        quads = doc.get("quadrants", {})
        ok = doc.get("status") == "PENDING" and {k: len(v) for k, v in quads.items()} == {
            "STAR": 1, "CASH_COW": 1, "MARGIN_BLEEDER": 1, "DEAD_CASH_TRAP": 1}
        record("PASS" if ok else "FAIL", "SKU matrix dry-run: one SKU in each of the 4 quadrants (PENDING)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "sku_contribution_matrix.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "SKU matrix --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "d2c_retention_engine.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "retention_campaigns_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        ok = doc.get("status") == "PENDING" and doc.get("campaign_count") == 1 and doc.get("skipped_count") == 0
        record("PASS" if ok else "FAIL", "D2C retention dry-run: 1 PENDING campaign, zero-commission link gated (PENDING)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "d2c_retention_engine.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "D2C retention --live is refused (exit 3)")

        ist_fixture_profile = REPO_ROOT / "scripts" / "tests" / "fixtures" / "advanced" / "ist" / "company_profile.fixture.json"
        code, out_txt, err = run_cmd([str(SCRIPTS / "regional_stock_allocator.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--profile", str(ist_fixture_profile), "--out-root", str(out)])
        doc = json.loads((out / "ist_allocation_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        proposals = doc.get("proposals", [])
        ok = (doc.get("status") == "PENDING" and doc.get("ca_verified") is False and len(proposals) == 2
              and all(p.get("status") == "PENDING" and p.get("taxable_sale") is False for p in proposals))
        leaked = fixture_gstin in (out / "ist_allocation_20261225.json").read_text(encoding="utf-8")
        record("PASS" if ok and not leaked else "FAIL",
               "IST allocator dry-run with fixture profile: 2 PENDING proposals, ca_verified false, no GSTIN value written",
               "" if ok and not leaked else f"exit {code}; leaked={leaked}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "regional_stock_allocator.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--profile", str(out / "no_such_profile.json"), "--out-root", str(out)])
        doc = json.loads((out / "ist_allocation_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        proposals = doc.get("proposals", [])
        ok = bool(proposals) and all(p.get("status") == "BLOCKED_GSTIN" for p in proposals)
        record("PASS" if ok else "FAIL", "IST allocator with no company profile blocks every proposal (BLOCKED_GSTIN)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "regional_stock_allocator.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "IST allocator --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "einvoice_eway_bridge.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "einvoice_ewb_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        by_no = {i.get("invoice_no"): i for i in doc.get("invoices", [])}
        ok = (doc.get("status") == "PENDING" and doc.get("ca_verified") is False and doc.get("schema_verified") is False
              and by_no.get("INV-2026-0001", {}).get("ewb", {}).get("status") == "EWB_NOT_REQUIRED"
              and by_no.get("INV-2026-0002", {}).get("irn", {}).get("status") == "IRN_FIELDS_MISSING"
              and by_no.get("INV-2026-0002", {}).get("ewb", {}).get("status") == "EWB_FIELDS_MISSING"
              and by_no.get("INV-2026-0003", {}).get("irn", {}).get("status") == "IRN_NOT_REQUIRED")
        record("PASS" if ok else "FAIL",
               "e-invoice bridge dry-run: IRN and E-Way Bill statuses for B2B, B2C and consignment cases (PENDING, D9)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "einvoice_eway_bridge.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "e-invoice bridge --live is refused (exit 3)")


def check_cash_and_returns() -> None:
    """Razorpay settlement and bank reconciler, and RTO grading and claim drafts: PENDING packets with fixture counts,
    ca_verified false, the blocked GST split without a gateway profile, no gateway GSTIN in output, and --live exit 3."""
    import tempfile

    fixture_profile = REPO_ROOT / "scripts" / "tests" / "fixtures" / "recon" / "gateway_profile.fixture.json"
    fixture_gstin = "29AAAAA0000A1Z5"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        code, out_txt, err = run_cmd([str(SCRIPTS / "razorpay_bank_recon.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--profile", str(fixture_profile), "--out-root", str(out)])
        raw = (out / "razorpay_recon_20261225.json").read_text(encoding="utf-8") if code == 0 else "{}"
        doc = json.loads(raw)
        ok = (doc.get("status") == "PENDING" and doc.get("ca_verified") is False
              and doc.get("counts", {}).get("settlements") == 3 and doc.get("counts", {}).get("journal_entries_pending") == 3
              and doc.get("counts", {}).get("payment_entries") == 1 and doc.get("counts", {}).get("unmatched_bank_lines") == 1)
        leaked = fixture_gstin in raw
        record("PASS" if ok and not leaked else "FAIL",
               "Razorpay recon dry-run: 3 balanced PENDING JEs, 1 B2B Payment Entry, 1 unmatched bank line (ca_verified false)",
               "" if ok and not leaked else f"exit {code}; leaked={leaked}; {(err or out_txt).strip()[:200]}")

        code, out_txt, err = run_cmd([str(SCRIPTS / "razorpay_bank_recon.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--profile", str(out / "no_such_profile.json"), "--out-root", str(out)])
        doc = json.loads((out / "razorpay_recon_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        ok = doc.get("counts", {}).get("journal_entries_blocked") == 3 and doc.get("gateway_gstin_status") == "BLOCKED_PROFILE_ABSENT"
        record("PASS" if ok else "FAIL", "Razorpay recon with no gateway profile blocks every JE (GST split BLOCKED)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "razorpay_bank_recon.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "Razorpay recon --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "rto_claims_prep.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "rto_claims_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        counts = doc.get("bucket_counts", {})
        ok = (doc.get("status") == "PENDING" and doc.get("claims_drafted") == 3
              and counts == {"RESELLABLE": 1, "REFURBISHABLE": 1, "WRITE_OFF_CLAIM": 6})
        record("PASS" if ok else "FAIL",
               "RTO claims dry-run: 3 PENDING Safe-T, SPF and Meesho drafts; buckets 1 / 1 / 6",
               "" if ok else f"exit {code}; counts {counts}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "rto_claims_prep.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "RTO claims --live is refused (exit 3)")


def check_erpnext_payments() -> None:
    """ERPNext payments provisioner, dry-run only: no ERP calls, the planned ledgers, gateways and singles present, and no
    Razorpay secret or key value in the output. --apply is never run here, because a host with real .env credentials would
    write to the live ERP."""
    import re

    code, out_txt, err = run_cmd([str(SCRIPTS / "setup_erpnext_payments.py"), "--dry-run"])
    doc = parse_json(out_txt) if code == 0 else None
    doc = doc or {}
    doctypes = [s.get("doctype") for s in doc.get("steps", [])]
    ok = (doc.get("mode") == "dry-run" and doc.get("erp_calls") == 0
          and doctypes.count("Account") == 3 and doctypes.count("Payment Gateway Account") == 2
          and "Mode of Payment" in doctypes and "Webshop Settings" in doctypes and "Razorpay Settings" in doctypes)
    leaked = bool(re.search(r"rzp_(live|test)_[A-Za-z0-9]{6,}", out_txt))
    record("PASS" if ok and not leaked else "FAIL",
           "ERPNext payments dry-run: 0 ERP calls, 3 ledgers, 2 gateway accounts, COD mode, no secret in output",
           "" if ok and not leaked else f"exit {code}; leaked={leaked}; {(err or out_txt).strip()[:200]}")


def check_implementation_gaps() -> None:
    """Gap fixes (FR-08 scan verify, FR-19 coupon guard, FR-16 fee drift, M1 webstore ingest): dry-run PENDING packets with
    fixture results, the drift gate that blocks placeholder rate cards, and --live exit 3 for each script."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        code, out_txt, err = run_cmd([str(SCRIPTS / "scan_pack_verifier.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "scan_verify_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        ok = doc.get("status") == "PENDING" and doc.get("sealable") == ["ORD-FAKE-1"] and len(doc.get("blocked", [])) == 5
        record("PASS" if ok else "FAIL", "scan verify dry-run: 1 sealable order, 5 blocked (PENDING)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "scan_pack_verifier.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "scan verify --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "coupon_margin_guard.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "coupon_guard_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        counts = doc.get("counts", {})
        ok = doc.get("status") == "PENDING" and counts.get("PENDING") == 1 and counts.get("BLOCKED_DEAL_LOCK") == 1
        record("PASS" if ok else "FAIL", "coupon guard dry-run: 1 passing coupon, deal lock and margin floor blocks (PENDING)",
               "" if ok else f"exit {code}; counts {counts}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "coupon_margin_guard.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "coupon guard --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "rate_card_drift.py"), "--dry-run", "--as-of", "2026-12-25",
                                      "--out-root", str(out)])
        doc = json.loads((out / "rate_drift_20261225.json").read_text(encoding="utf-8")) if code == 0 else {}
        cards = doc.get("card_status", {})
        ok = (doc.get("status") == "PENDING" and doc.get("alert_count") == 0
              and cards.get("meesho") == "BLOCKED_UNVERIFIED_RATE_CARD")
        record("PASS" if ok else "FAIL", "fee drift dry-run: placeholder rate cards are blocked, no alert raised (PENDING)",
               "" if ok else f"exit {code}; cards {cards}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "rate_card_drift.py"), "--live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "fee drift --live is refused (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "sync_webstore_csv.py"), "--input",
                                      str(REPO_ROOT / "scripts" / "tests" / "fixtures" / "webstore_sample.csv"),
                                      "--staging-dir", str(out)])
        doc = parse_json(out_txt) if code == 0 else None
        doc = doc or {}
        ok = doc.get("status") == "PENDING" and doc.get("orders_valid") == 3 and "warning" in doc
        record("PASS" if ok else "FAIL", "webstore ingest dry-run: 3 orders staged PENDING with provisional-mapping warning",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")


def run_cmd_no_live(args: list[str]) -> tuple[int, str, str]:
    """Like run_cmd, but with OPALCOM_LIVE_ENABLED removed, so a live path must refuse."""
    env = {k: v for k, v in os.environ.items() if k != "OPALCOM_LIVE_ENABLED"}
    proc = subprocess.run([sys.executable, *args], capture_output=True, text=True, encoding="utf-8",
                          cwd=REPO_ROOT, env=env)
    return proc.returncode, proc.stdout, proc.stderr


def check_live_bridge_tools() -> None:
    """Roadmap §6.1-§6.3: read-only schema probe, rate-card importer (PENDING then APPROVED-only apply) and the Telegram
    approval bot (fixture replay, digest-bound buttons, D9 refusal). Temporary folders only; live paths must refuse."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        out, cards = Path(tmp) / "out", Path(tmp) / "cards"
        out.mkdir()
        cards.mkdir()
        code, out_txt, err = run_cmd([str(SCRIPTS / "erpnext_schema_probe.py"), "--dry-run", "--out-dir", str(out)])
        report = json.loads((out / "schema_probe_report.json").read_text(encoding="utf-8")) if code == 0 else {}
        summary = report.get("summary", {})
        ok = (report.get("mode") == "dry-run" and report.get("writes_performed") == 0
              and summary.get("MISSING_DOCTYPE") == 2 and summary.get("TYPE_MISMATCH") == 1
              and summary.get("MISSING_CUSTOM_FIELD") == 1)
        record("PASS" if ok else "FAIL", "schema probe dry-run: fixture drift found, 0 writes",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd_no_live([str(SCRIPTS / "erpnext_schema_probe.py"), "--probe-live"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL", "schema probe --probe-live is refused without env (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "import_rate_cards.py"), "--input",
                                      str(REPO_ROOT / "scripts" / "tests" / "fixtures" / "rate_import" / "fee_schedule_meesho.csv"),
                                      "--staging-dir", str(out), "--rate-card-dir", str(cards)])
        doc = parse_json(out_txt) if code == 0 else None
        doc = doc or {}
        proposal = Path(doc.get("proposal", "/nonexistent"))
        record_ok = {}
        if proposal.exists():
            record_ok = json.loads(proposal.read_text(encoding="utf-8"))
        ok = (doc.get("status") == "PENDING" and doc.get("verified") is False
              and record_ok.get("status") == "PENDING" and record_ok.get("payload", {}).get("card", {}).get("verified") is False)
        record("PASS" if ok else "FAIL", "rate-card import dry-run: fixture staged PENDING with verified false",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd([str(SCRIPTS / "import_rate_cards.py"), "--apply-approved",
                                      str(proposal), "--staging-dir", str(out), "--rate-card-dir", str(cards)])
        record("PASS" if code == 3 and not (cards / "meesho_fees.json").exists() else "FAIL",
               "rate-card apply refuses a PENDING proposal and writes no card (exit 3)")

        fixture = FIXTURES / "telegram_approval"
        settings = json.loads((fixture / "settings_sample.json").read_text(encoding="utf-8"))
        code, out_txt, err = run_cmd([str(SCRIPTS / "telegram_approval_bot.py"), "--staging-dir", str(fixture / "packets"),
                                      "--callbacks-file", str(fixture / "callbacks_sample.json"),
                                      "--chat-id", settings["chat_id"], "--allowed-user", settings["allowed_user_ids"][0]])
        doc = parse_json(out_txt) if code == 0 else None
        actions = [d.get("action") for d in (doc or {}).get("decisions", [])]
        expected = ["WOULD_APPROVED", "HELD", "REFUSED_CA_LOCKED", "REFUSED_STALE", "REFUSED_UNAUTHORISED",
                    "REFUSED_BAD_DATA", "HELD"]
        record("PASS" if actions == expected else "FAIL",
               "telegram approval dry-run: fixture buttons decided as expected (no writes, D9 lock holds)",
               "" if actions == expected else f"exit {code}; actions {actions}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd_no_live([str(SCRIPTS / "telegram_approval_bot.py"), "--poll-once"])
        record("PASS" if code == 3 and "REFUSED" in out_txt else "FAIL",
               "telegram --poll-once is refused without --live and env (exit 3)")


def check_owner_decisions_and_safe_pause() -> None:
    """Locked owner decisions (D2/D3/D5/D7/D10) validate, the D7 gate reports names only, and the Safe Pause lifecycle
    (pause, refused resume, resume) runs in a temporary state file and audit log, never the owner's real files."""
    import tempfile

    code, out_txt, err = run_cmd([str(SCRIPTS / "owner_decisions.py"), "--validate"])
    doc = parse_json(out_txt) or {}
    ok = code == 0 and doc.get("status") == "OK"
    record("PASS" if ok else "FAIL", "owner decisions D2/D3/D5/D7/D10 are LOCKED and valid",
           "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")

    code, out_txt, err = run_cmd([str(SCRIPTS / "owner_decisions.py"), "--d7-check"])
    doc = parse_json(out_txt) or {}
    consistent = (doc.get("status") == "READY" and code == 0) or (doc.get("status") == "REFUSED" and code == 3)
    names_only = all(name.startswith("COMPANY_") for name in doc.get("missing_or_placeholder", []))
    ok = consistent and names_only
    record("PASS" if ok else "FAIL", "D7 gate reports status and variable names only (no values)",
           "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")

    with tempfile.TemporaryDirectory() as tmp:
        state, audit = Path(tmp) / "safe_pause_state.json", Path(tmp) / "audit.jsonl"
        base = [str(SCRIPTS / "safe_pause.py"), "--state-path", str(state), "--audit-path", str(audit)]
        code, out_txt, err = run_cmd(base + ["--evaluate", "--ai-halt"])
        paused = parse_json(out_txt) or {}
        ok = code == 3 and paused.get("paused") is True and "AI_SPEND_AT_85_PERCENT" in paused.get("reasons", [])
        record("PASS" if ok else "FAIL", "Safe Pause: AI spend at 85% pauses (exit 3)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd(base + ["--resume", "--actor-id", "verifier", "--reason", "short"])
        record("PASS" if code == 3 else "FAIL", "Safe Pause: a resume without a real reason is refused (exit 3)")
        code, out_txt, err = run_cmd(base + ["--resume", "--actor-id", "verifier",
                                             "--reason", "verifier lifecycle check"])
        record("PASS" if code == 0 else "FAIL", "Safe Pause: explicit resume with actor and reason lifts the pause (exit 0)",
               "" if code == 0 else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd(base + ["--status"])
        doc = parse_json(out_txt) or {}
        ok = code == 0 and doc.get("paused") is False
        record("PASS" if ok else "FAIL", "Safe Pause: status is clear after resume (exit 0)")


def check_crossrun_channel_dedupe() -> None:
    """Meesho and Flipkart ingest twice on the same temp CSV (fake IDs): the second run must be NOTHING_NEW and
    must not write a second proposal. Temporary folders only; dry-run only."""
    import csv
    import tempfile

    mappings = json.loads((SCRIPTS / "config" / "channel_mappings.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for channel in ("meesho", "flipkart"):
            req = mappings[channel]["required"]
            csv_path = tmp / f"{channel}_orders.csv"
            with csv_path.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow([req["channel_order_id"], req["sku"], req["quantity"], req["order_date"], req["amount"]])
                writer.writerow(["FAKE-VER-0001", "FAKE-SKU-A", "1", "10/12/2026", "499.00"])
            staging = tmp / f"staging_{channel}"
            staging.mkdir()
            args = [str(SCRIPTS / f"sync_{channel}_csv.py"), "--input", str(csv_path), "--staging-dir", str(staging)]
            code1, out1, err1 = run_cmd(args)
            code2, out2, err2 = run_cmd(args)
            first, second = parse_json(out1) or {}, parse_json(out2) or {}
            proposals = len(list(staging.glob("*.json")))
            ok = (code1 == 0 and first.get("status") == "PENDING" and code2 == 0
                  and second.get("status") == "NOTHING_NEW" and proposals == 1)
            record("PASS" if ok else "FAIL",
                   f"{channel} cross-run dedupe: re-running the same export stages nothing new (NOTHING_NEW, one proposal)",
                   "" if ok else f"codes {code1},{code2}; statuses {first.get('status')},{second.get('status')}; "
                                 f"proposals {proposals}; {(err1 or err2).strip()[:160]}")


def check_live_transports() -> None:
    """Gated live transports: every live path refuses without its gate (exit 3); dry-runs stage PENDING into a temp
    folder only. Amazon, Razorpay and Shiprocket. No network call is made by this check."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        staging = tmp / "staging"
        staging.mkdir()

        code, out, err = run_cmd_no_live([str(SCRIPTS / "sync_amazon_spapi.py"), "--live", "--staging-dir", str(staging)])
        record("PASS" if code == 3 else "FAIL", "Amazon SP-API live fetch refused without OPALCOM_LIVE_ENABLED and credentials (exit 3)",
               "" if code == 3 else f"exit {code}; {(err or out).strip()[:160]}")

        code, out, err = run_cmd_no_live([str(SCRIPTS / "razorpay_webhook_receiver.py"), "--serve-live"])
        record("PASS" if code == 3 else "FAIL", "Razorpay --serve-live refused without the gate (no socket bound, exit 3)",
               "" if code == 3 else f"exit {code}; {(err or out).strip()[:160]}")
        code, out, err = run_cmd([str(SCRIPTS / "razorpay_webhook_receiver.py"), "--staging-dir", str(staging)])
        doc = parse_json(out) or {}
        statuses = [r.get("status") for r in doc.get("results", [])]
        ok = code == 0 and statuses == ["PENDING", "PENDING", "IGNORED", "REJECTED"] and doc.get("rejected") == 1
        record("PASS" if ok else "FAIL", "Razorpay webhook fixture dry-run: valid HMAC staged PENDING, tampered rejected (401)",
               "" if ok else f"exit {code}; statuses {statuses}")

        code, out, err = run_cmd_no_live([str(SCRIPTS / "shiprocket_awb_sync.py"), "--live", "--staging-dir", str(staging),
                                          "--state", str(tmp / "state.json")])
        record("PASS" if code == 3 else "FAIL", "Shiprocket AWB tracking live refused without the gate (exit 3)",
               "" if code == 3 else f"exit {code}; {(err or out).strip()[:160]}")
        code, out, err = run_cmd([str(SCRIPTS / "shiprocket_awb_sync.py"), "--staging-dir", str(staging),
                                  "--state", str(tmp / "state.json")])
        doc = parse_json(out) or {}
        ok = code == 0 and doc.get("ndr_events") == 1 and doc.get("rto_events") == 1 and not (tmp / "state.json").exists()
        record("PASS" if ok else "FAIL", "Shiprocket AWB fixture dry-run: NDR and RTO staged PENDING, no state written",
               "" if ok else f"exit {code}; {(err or out).strip()[:160]}")

        pending = [p for p in staging.glob("*.json")]
        bad = []
        for p in pending:
            rec = parse_json(p.read_text(encoding="utf-8")) or {}
            if rec.get("status") != "PENDING":
                bad.append(p.name)
        record("PASS" if pending and not bad else "FAIL", "every live-transport proposal is PENDING (D8)",
               "" if not bad else f"not PENDING: {bad}")


def check_simulation_harness() -> None:
    """Fast end-to-end simulation (2 synthetic days) in a temporary folder: completes OK, zero live calls,
    zero tracked repo changes, every proposal PENDING. Dry-run only; no network call."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "run"
        code, out_text, err = run_cmd([str(SCRIPTS / "simulate_e2e_business.py"), "--days", "2", "--out-dir", str(out)])
        doc = parse_json(out_text) or {}
        summary = parse_json((out / "simulation_summary.json").read_text(encoding="utf-8")) if (out / "simulation_summary.json").exists() else {}
        ok = (code == 0 and doc.get("status") == "OK" and doc.get("live_calls") == 0 and doc.get("real_repo_changes") == 0
              and summary.get("status") == "OK" and (out / "simulation_report.md").exists()
              and all(c.get("non_pending", 0) == 0 for c in summary.get("staged_pending_by_action", {}).values()))
        record("PASS" if ok else "FAIL", "end-to-end simulation (2 days): OK, 0 live calls, 0 tracked-repo changes, all proposals PENDING",
               "" if ok else f"exit {code}; status {doc.get('status')}; live {doc.get('live_calls')}; repo changes {doc.get('real_repo_changes')}; {(err or '').strip()[-160:]}")


def check_final_gap_closure() -> None:
    """Final gap closure: digest acknowledgement staging and live refusal, the CA review pack (bundles, refuses a
    ca_verified true source), the Amazon SP-API adapter (idempotent dry-run, live refused), and holiday-mode payloads
    (staged only while paused, live and approved-apply refused). Temporary folders only."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        staging = tmp / "staging"
        staging.mkdir()
        digest_file = tmp / "digest.json"
        digest_file.write_text(json.dumps({"digest_id": "digest-20261225", "lines": ["Verifier digest line"]}), encoding="utf-8")
        code, out_txt, err = run_cmd([str(SCRIPTS / "telegram_approval_bot.py"), "--stage-digest", "--digest-file",
                                      str(digest_file), "--staging-dir", str(staging)])
        doc = parse_json(out_txt) or {}
        ok = code == 0 and doc.get("mode") == "dry-run" and "ack:" in json.dumps(doc.get("rendered", {}))
        record("PASS" if ok else "FAIL", "digest acknowledgement: digest staged with an Acknowledge button (dry-run)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd_no_live([str(SCRIPTS / "telegram_approval_bot.py"), "--send-digest", "--live",
                                              "--digest-file", str(digest_file), "--staging-dir", str(staging)])
        record("PASS" if code == 3 else "FAIL", "digest send is refused without --live and the env gate (exit 3)")

        sources = tmp / "src"
        for key in ("gst", "tds", "msme", "recon"):
            (sources / key).mkdir(parents=True)
        (sources / "gst" / "gstr1_summary_202611.json").write_text(json.dumps({"ca_verified": False}), encoding="utf-8")
        (sources / "tds" / "challan_totals_202611.json").write_text(json.dumps({"ca_verified": False}), encoding="utf-8")
        out_root = tmp / "packs"
        out_root.mkdir()
        argv = ["--period", "2026-11", "--gst-dir", str(sources / "gst"), "--tds-dir", str(sources / "tds"),
                "--msme-dir", str(sources / "msme"), "--recon-dir", str(sources / "recon"), "--out-root", str(out_root)]
        code, out_txt, err = run_cmd([str(SCRIPTS / "ca_review_pack.py"), *argv])
        doc = parse_json(out_txt) or {}
        manifest = out_root / "ca_review_pack_202611" / "manifest.json"
        ok = code == 0 and doc.get("ca_verified") is False and manifest.exists()
        record("PASS" if ok else "FAIL", "CA review pack: bundled with manifest, ca_verified false (D9)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        (sources / "gst" / "gstr1_summary_202611.json").write_text(json.dumps({"ca_verified": True}), encoding="utf-8")
        code, out_txt, err = run_cmd([str(SCRIPTS / "ca_review_pack.py"), *argv])
        record("PASS" if code == 3 else "FAIL", "CA review pack refuses a source that claims ca_verified true (exit 3)")

        amazon_staging = tmp / "amazon"
        amazon_staging.mkdir()
        code, out_txt, err = run_cmd([str(SCRIPTS / "sync_amazon_spapi.py"), "--input",
                                      str(REPO_ROOT / "scripts" / "tests" / "fixtures" / "amazon_spapi" / "orders_sample.json"),
                                      "--staging-dir", str(amazon_staging)])
        doc = parse_json(out_txt) or {}
        ok = code == 0 and doc.get("status") == "PENDING" and doc.get("duplicates_skipped") == 1
        record("PASS" if ok else "FAIL", "Amazon SP-API ingest: fixture staged PENDING, duplicates skipped (dry-run)",
               "" if ok else f"exit {code}; {(err or out_txt).strip()[:200]}")
        code, out_txt, err = run_cmd_no_live([str(SCRIPTS / "sync_amazon_spapi.py"), "--live", "--staging-dir", str(amazon_staging)])
        record("PASS" if code == 3 else "FAIL", "Amazon SP-API --live is refused without the env gate and credentials (exit 3)")

        code, out_txt, err = run_cmd([str(SCRIPTS / "marketplace_holiday_mode.py"), "--staging-dir", str(staging)])
        record("PASS" if code == 0 else "FAIL", "holiday mode dry-run: nothing staged while not paused (exit 0)")
        code, out_txt, err = run_cmd([str(SCRIPTS / "marketplace_holiday_mode.py"), "--live"])
        record("PASS" if code == 3 else "FAIL", "holiday mode --live is refused (exit 3)")
        code, out_txt, err = run_cmd([str(SCRIPTS / "marketplace_holiday_mode.py"), "--apply-approved", str(staging / "x.json")])
        record("PASS" if code == 3 else "FAIL", "holiday mode --apply-approved is refused (exit 3)")


def check_deploy_executor_units() -> None:
    """Executor unit files exist, run --live, use a 15-minute interval, and install.sh ships them disabled."""
    svc = REPO_ROOT / "deploy" / "opalcom-executor.service"
    tmr = REPO_ROOT / "deploy" / "opalcom-executor.timer"
    install = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    svc_text = svc.read_text(encoding="utf-8") if svc.exists() else ""
    tmr_text = tmr.read_text(encoding="utf-8") if tmr.exists() else ""
    record("PASS" if svc.exists() and tmr.exists() else "FAIL", "deploy executor service and timer files exist")
    record("PASS" if "execute_approved.py --live" in svc_text else "FAIL",
           "executor service runs execute_approved.py --live")
    record("PASS" if "OnUnitActiveSec=15min" in tmr_text else "FAIL", "executor timer runs every 15 minutes")
    record("PASS" if "systemctl disable --now opalcom-executor.timer" in install
           and "systemctl enable --now opalcom-executor" not in install
           and "systemctl enable opalcom-executor" not in install else "FAIL",
           "install.sh installs the executor timer disabled and never enables it")


def check_bootstrap_and_executor() -> None:
    """config_bootstrap and execute_approved: dry-run and refusal paths only, nothing written to live config or ERP."""
    import hashlib
    import tempfile
    import shutil as _shutil

    fixture = FIXTURES / "onboarding"
    bom = REPO_ROOT / "data" / "packaging_bom.json"
    before = hashlib.sha256(bom.read_bytes()).hexdigest() if bom.exists() else None
    code, out, err = run_cmd([str(SCRIPTS / "config_bootstrap.py"), "--input-dir", str(fixture)])
    ok = code == 0 and "DRY-RUN (nothing written)" in out and "READY_TO_APPLY" in out
    record("PASS" if ok else "FAIL", "config_bootstrap dry-run scores the onboarding fixtures and writes nothing",
           "" if ok else f"exit {code}; {(err or out).strip()[:200]}")
    after = hashlib.sha256(bom.read_bytes()).hexdigest() if bom.exists() else None
    record("PASS" if before == after else "FAIL", "config_bootstrap dry-run leaves data/packaging_bom.json unchanged")

    code, out, err = run_cmd([str(SCRIPTS / "config_bootstrap.py"), "--input-dir", str(fixture), "--apply"])
    ok = code == 3 and "fixture folder" in out
    record("PASS" if ok else "FAIL", "config_bootstrap --apply refuses the fixture folder (exit 3)",
           "" if ok else f"exit {code}")

    with tempfile.TemporaryDirectory(prefix="opalcom-exec-") as tmp:
        staging = Path(tmp) / "staging"
        staging.mkdir()
        rec_path = staging / "ad_margin_proposals_20261222.json"
        rec_path.write_text(json.dumps({"action_type": "ad_margin_proposals", "status": "APPROVED", "executed_at": None,
                                        "payload": {"results": []}}), encoding="utf-8")
        sha_before = hashlib.sha256(rec_path.read_bytes()).hexdigest()
        code, out, err = run_cmd([str(SCRIPTS / "execute_approved.py"), "--staging-dir", str(staging),
                                  "--bookings", str(Path(tmp) / "bookings.json"), "--details-dir", str(Path(tmp) / "details")])
        data = parse_json(out) or {}
        ok = code == 0 and data.get("mode") == "dry-run" and data.get("scanned") == 1
        record("PASS" if ok else "FAIL", "execute_approved dry-run plans an APPROVED record and exits 0",
               "" if ok else f"exit {code}; {(err or out).strip()[:200]}")
        sha_after = hashlib.sha256(rec_path.read_bytes()).hexdigest()
        record("PASS" if sha_before == sha_after else "FAIL", "execute_approved dry-run leaves the record unchanged")

        env = {k: v for k, v in os.environ.items() if k != "OPALCOM_LIVE_ENABLED"}
        proc = subprocess.run([sys.executable, str(SCRIPTS / "execute_approved.py"), "--live", "--staging-dir", str(staging)],
                              capture_output=True, text=True, env=env, timeout=60)
        ok = proc.returncode == 3 and "OPALCOM_LIVE_ENABLED" in proc.stdout
        record("PASS" if ok else "FAIL", "execute_approved --live without OPALCOM_LIVE_ENABLED=1 is refused (exit 3)",
               "" if ok else f"exit {proc.returncode}")


def check_automation_suite() -> None:
    """Autonomous suite: each new script's dry-run writes PENDING output or refuses, into temp folders only."""
    import tempfile
    import os as _os
    from unittest import mock as _mock

    with tempfile.TemporaryDirectory(prefix="opalcom-auto-") as tmp:
        base = Path(tmp)
        staging = base / "staging"

        def check(label: str, args: list[str], want_key: str, want_value) -> dict | None:
            code, out, err = run_cmd([str(SCRIPTS / args[0]), *args[1:]])
            data = parse_json(out) or {}
            ok = code == 0 and data.get(want_key) == want_value
            record("PASS" if ok else "FAIL", label, "" if ok else f"exit {code}; {(err or out).strip()[:200]}")
            return data if ok else None

        check("fetch_email_reports --dry-run routes the fake mailbox (PENDING, no IMAP)",
              ["fetch_email_reports.py", "--dry-run", "--ledger", str(base / "ledger.json"),
               "--staging-dir", str(staging)], "dry_run", True)

        check("china_import_calculator --parse-pi --dry-run writes pi_<ID>.csv (PENDING)",
              ["china_import_calculator.py", "--parse-pi", str(FIXTURES / "email_attachments" / "pi_sample_factory.txt"),
               "--dry-run", "--pi-output-dir", str(base / "pi")], "status", "PENDING")

        check("china_import_calculator --generate-lmpc-pdf renders no PDF while importer details are placeholders",
              ["china_import_calculator.py", "--generate-lmpc-pdf", "--input", str(base / "pi" / "pi_PI-2026-0007.csv"),
               "--dry-run", "--lmpc-dir", str(base / "lmpc")], "pdf_count", 0)

        check("wave_picker --dry-run builds PENDING picklists and material issues",
              ["wave_picker.py", "--dry-run", "--staging-dir", str(staging), "--stamp", "20260821"], "status", "PENDING")

        check("cod_firewall decide --dry-run stages PENDING decisions",
              ["cod_firewall.py", "--mode", "decide", "--dry-run", "--staging-dir", str(staging), "--stamp", "20260822"],
              "status", "PENDING")

        check("sync_shiprocket stage --dry-run stages mock AWB proposals (no booking)",
              ["sync_shiprocket.py", "--mode", "stage", "--dry-run", "--staging-dir", str(staging),
               "--stamp", "20260822", "--bookings", str(base / "bookings.json")], "status", "PENDING")

        media = base / "unbox.jpg"
        media.write_bytes(b"verifier fake capture")
        check("return_station --dry-run uploads nothing and stages PENDING records",
              ["return_station.py", "--awb", "RTN0001234", "--media", str(media), "--channel", "amazon",
               "--dry-run", "--staging-dir", str(staging)], "dry_run", True)

        code, out, err = run_cmd([str(SCRIPTS / "telegram_approver.py"), "--dry-run",
                                  "--staging-dir", str(staging), "--state", str(base / "tg.json")])
        with _mock.patch.dict(_os.environ, {"TELEGRAM_ALLOWED_USER_IDS": "", "TELEGRAM_CHAT_ID": "111111"}):
            code, out, err = run_cmd([str(SCRIPTS / "telegram_approver.py"), "--staging-dir", str(staging),
                                      "--state", str(base / "tg2.json")])
        ok = code == 3 and (parse_json(out) or {}).get("status") == "REFUSED"
        record("PASS" if ok else "FAIL", "telegram_approver refuses everyone when the allowlist is empty (fail closed)",
               "" if ok else f"exit {code}")

        check("ad_margin_controller --dry-run proposes PENDING actions only",
              ["ad_margin_controller.py", "--dry-run", "--staging-dir", str(staging), "--stamp", "20260822"],
              "status", "PENDING")

        check("bank_od_and_liquidation bank-od --dry-run: drawing power is CALCULATED ONLY",
              ["bank_od_and_liquidation.py", "--mode", "bank-od", "--dry-run", "--as-of", "2026-08-31",
               "--staging-dir", str(staging)], "status", "PENDING")

        check("bank_od_and_liquidation dead-stock --dry-run stages bundles (not published)",
              ["bank_od_and_liquidation.py", "--mode", "dead-stock", "--dry-run", "--as-of", "2026-08-31",
               "--staging-dir", str(staging)], "status", "PENDING")

        code, out, err = run_cmd([str(SCRIPTS / "sync_shiprocket.py"), "--mode", "book", "--live",
                                  "--staging-dir", str(staging)])
        ok = code == 3 and (parse_json(out) or {}).get("status") == "REFUSED"
        record("PASS" if ok else "FAIL", "sync_shiprocket book refuses without OPALCOM_LIVE_ENABLED (live gate)",
               "" if ok else f"exit {code}")


def check_inspect_fixtures() -> None:
    """The header inspector must report MATCHES for the fixtures under the repo's own schema."""
    code, out, err = run_cmd([str(SCRIPTS / "inspect_channel_headers.py"), "--samples-dir", str(FIXTURES)])
    data = parse_json(out)
    if code != 0 or data is None:
        record("FAIL", "header inspector run", f"exit {code}; {err.strip()[:200]}")
        return
    for entry in data:
        if entry.get("channel") in ("flipkart", "meesho"):
            ok = entry.get("status") == "MATCHES"
            record("PASS" if ok else "FAIL", f"header inspector vs repo schema: {entry['file']}", entry.get("status", ""))


def check_compose() -> None:
    path = REPO_ROOT / "docker-compose.yml"
    if not path.exists():
        record("FAIL", "docker-compose.yml present")
        return
    text = path.read_text(encoding="utf-8")
    needed = [
        "127.0.0.1:9000:9000", "127.0.0.1:9001:9001", "127.0.0.1:3001:3001",
        "./data/minio", "./data/uptime-kuma", "${MINIO_ROOT_USER}", "${MINIO_ROOT_PASSWORD}",
    ]
    missing = [n for n in needed if n not in text]
    if missing:
        record("FAIL", "docker-compose.yml: loopback ports, data volumes, credentials from .env", f"missing {missing}")
    else:
        record("PASS", "docker-compose.yml: loopback ports, data volumes, credentials from .env")


def check_usage_logger() -> None:
    code, out, err = run_cmd([
        str(SCRIPTS / "log_ai_usage.py"), "--dry-run", "--model", "claude-haiku-5-5",
        "--input-tokens", "10", "--output-tokens", "5", "--cost-inr", "0.01",
    ])
    data = parse_json(out)
    ok = code == 0 and data is not None and data.get("dry_run") is True and data.get("written_to") is None
    record("PASS" if ok else "FAIL", "AI usage logger --dry-run writes nothing", "" if ok else f"exit {code}; {err.strip()[:200]}")


def check_new_modules() -> None:
    """Dry-run self-tests for media, listing and dashboard scripts. All output goes to temp folders."""
    import json as _json
    import tempfile

    with tempfile.TemporaryDirectory(prefix="opalcom-verify-") as tmp:
        tmp_path = Path(tmp)
        try:
            from PIL import Image

            raw = tmp_path / "raw" / "VERIFY-1"
            raw.mkdir(parents=True)
            Image.new("RGB", (640, 480), (10, 120, 200)).save(raw / "a.png")
        except Exception as exc:  # noqa: BLE001 - report class only
            record("FAIL", "media fixture", f"could not build test image: {type(exc).__name__}")
            return

        code, out, err = run_cmd([
            str(SCRIPTS / "media_pipeline.py"), "--dry-run", "--sku", "VERIFY-1",
            "--raw-dir", str(tmp_path / "raw"), "--preview-dir", str(tmp_path / "preview"),
        ])
        data = parse_json(out) or {}
        ok = code == 0 and data.get("mode") == "dry-run" and (tmp_path / "preview" / "VERIFY-1" / "manifest.json").exists()
        record("PASS" if ok else "FAIL", "media_pipeline --dry-run writes previews, uploads nothing",
               "" if ok else f"exit {code}; {err.strip()[:200]}")

        specs = tmp_path / "specs.json"
        specs.write_text(_json.dumps([{"sku": "VERIFY-1", "product_name": "Test Bottle", "facts": ["Holds 1 litre"],
                                       "keywords": ["bottle"], "deal_lock": 0, "min_margin_pct": "10",
                                       "current_price": "499", "unit_cost": "200"}]), encoding="utf-8")
        staging = tmp_path / "staging"
        code, out, err = run_cmd([
            str(SCRIPTS / "optimize_listing.py"), "--dry-run", "--specs", str(specs), "--staging-dir", str(staging),
        ])
        rec_path = staging / "listings_VERIFY-1.json"
        status_ok = rec_path.exists() and _json.loads(rec_path.read_text(encoding="utf-8")).get("status") == "PENDING"
        ok = code == 0 and status_ok
        record("PASS" if ok else "FAIL", "optimize_listing --dry-run stages PENDING, no model call",
               "" if ok else f"exit {code}; {err.strip()[:200]}")

        code, out, err = run_cmd([str(SCRIPTS / "optimize_listing.py"), "--publish-approved", "--staging-dir", str(staging)])
        ok = code == 3
        record("PASS" if ok else "FAIL", "optimize_listing live publish refused (exit 3)",
               "" if ok else f"exit {code}")

        code, out, err = run_cmd([
            str(SCRIPTS / "optimize_listing.py"), "--publish-approved", "--dry-run", "--staging-dir", str(staging),
        ])
        data = parse_json(out) or {}
        ok = code == 0 and data.get("amazon_sp_api_push") == "NOT_IMPLEMENTED" and data.get("approved_count") == 0
        record("PASS" if ok else "FAIL", "optimize_listing --publish-approved --dry-run exports approved only",
               "" if ok else f"exit {code}; {err.strip()[:200]}")

        code, out, err = run_cmd([
            str(SCRIPTS / "setup_promoter_dashboard.py"), "--dry-run", "--plan-out", str(tmp_path / "plan.json"),
        ])
        data = parse_json(out) or {}
        ok = code == 0 and data.get("mode") == "dry-run" and data.get("erp_calls") == 0
        record("PASS" if ok else "FAIL", "setup_promoter_dashboard --dry-run makes no ERP calls",
               "" if ok else f"exit {code}; {err.strip()[:200]}")


REQUIRED_REPORTS = [
    "MSME Invoices Aged 30-45 Days", "SKU Gross Margin (Pre-Marketplace Fees)", "Provisional Book Output GST vs ITC",
]


def check_dashboard_reports() -> None:
    """The three Query Reports must plan in dry-run, be read-only SELECTs, and be placed on the workspace."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="opalcom-dash-") as tmp:
        plan_path = Path(tmp) / "plan.json"
        code, out, err = run_cmd([str(SCRIPTS / "setup_promoter_dashboard.py"), "--dry-run", "--plan-out", str(plan_path)])
        summary = parse_json(out) or {}
        if code != 0 or summary.get("erp_calls") != 0:
            record("FAIL", "dashboard reports: dry-run plan", f"exit {code}; {err.strip()[:200]}")
            return
        plan = json.loads(plan_path.read_text(encoding="utf-8"))

    reports = {d["name"]: d for d in plan["docs"] if d["doctype"] == "Report"}
    for name in REQUIRED_REPORTS:
        doc = reports.get(name)
        if doc is None:
            record("FAIL", f"dashboard report planned: {name}", "missing from plan")
            continue
        body = doc["body"] or {}
        sql = (body.get("query") or "").strip()
        read_only = sql.upper().startswith("SELECT") and ";" not in sql
        forbidden = any(w in sql.upper().split() for w in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE"))
        ok = body.get("report_type") == "Query Report" and read_only and not forbidden and not doc["sql_issues"]
        if name.startswith("MSME"):
            ok = ok and "COALESCE(p.custom_acceptance_date, p.posting_date)" in sql
        record("PASS" if ok else "FAIL", f"dashboard report read-only: {name}", "" if ok else f"issues {doc['sql_issues']}")

    ws = next((d["body"] for d in plan["docs"] if d["doctype"] == "Workspace"), {})
    placed = {c.get("number_card_name") for c in ws.get("number_cards", [])} | {c.get("chart_name") for c in ws.get("charts", [])}
    missing = [n for n in REQUIRED_REPORTS if n not in placed]
    if missing:
        record("FAIL", "dashboard reports placed on workspace", f"not placed: {missing}")
    else:
        record("PASS", "dashboard reports placed on workspace", f"{len(REQUIRED_REPORTS)} report(s)")


def check_margin_simulator() -> None:
    """product-scout: rate cards load and stay unverified; the simulator runs on the fixture and writes a PENDING report."""
    import tempfile

    cards = [REPO_ROOT / "data" / "rate_cards" / n for n in ("amazon_fees.json", "flipkart_fees.json", "meesho_fees.json")]
    missing = [p.name for p in cards if not p.exists()]
    if missing:
        record("FAIL", "product-scout rate cards present", f"missing {missing}")
    else:
        unverified = [p.name for p in cards if json.loads(p.read_text(encoding="utf-8")).get("verified") is not True]
        record("PASS" if len(unverified) == len(cards) else "FAIL", "product-scout rate cards load, verified: false",
               f"{len(cards)} card(s)")

    with tempfile.TemporaryDirectory(prefix="opalcom-scout-") as tmp:
        staging = Path(tmp) / "staging"
        code, out, err = run_cmd([
            str(SCRIPTS / "margin_simulator.py"), "--dry-run", "--input", str(FIXTURES / "candidates_sample.csv"),
            "--date", "20261218", "--staging-dir", str(staging),
        ])
        data = parse_json(out) or {}
        ok = code == 0 and data.get("status") == "PENDING" and data.get("candidates") == 5
        record("PASS" if ok else "FAIL", "margin_simulator --dry-run writes PENDING evaluation",
               "" if ok else f"exit {code}; {err.strip()[:200]}")
        if not ok:
            return
        report_path = staging / "product_scout_20261218.json"
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
        pending_ok = report.get("status") == "PENDING" and report.get("approved_by") is None
        record("PASS" if pending_ok else "FAIL", "product-scout report is PENDING with no approval",
               "" if pending_ok else f"status={report.get('status')!r}")
        unverified_warn = not report.get("rate_cards_verified", True) and bool(report.get("warnings"))
        record("PASS" if unverified_warn else "FAIL", "product-scout warns while rate cards are unverified")
        flags = {f["regime"] for r in report.get("results", []) for f in r.get("compliance_flags", [])}
        record("PASS" if {"BIS", "FSSAI", "LMPC"} <= flags else "FAIL", "product-scout compliance flags (BIS, FSSAI, LMPC)",
               ", ".join(sorted(flags)))


def check_courier_analyzer() -> None:
    """courier-optimizer: quote and weight-audit dry runs on fixtures write PENDING outputs to temp staging."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="opalcom-courier-") as tmp:
        staging = Path(tmp) / "staging"
        code, out, err = run_cmd([
            str(SCRIPTS / "courier_rate_analyzer.py"), "--mode", "quote", "--dry-run", "--state", "TN", "--payment", "COD",
            "--order-value", "1800", "--dead-weight-g", "900", "--length-cm", "20", "--width-cm", "15", "--height-cm", "10",
            "--date", "20261221", "--staging-dir", str(staging),
        ])
        data = parse_json(out) or {}
        quote_path = staging / "courier_quotes_20261221.json"
        ok = code == 0 and data.get("status") == "PENDING" and quote_path.exists()
        record("PASS" if ok else "FAIL", "courier_rate_analyzer --mode quote --dry-run ranks couriers (PENDING)",
               "" if ok else f"exit {code}; {err.strip()[:200]}")
        if ok:
            q = json.loads(quote_path.read_text(encoding="utf-8"))
            pending_ok = q.get("status") == "PENDING" and q.get("approved_by") is None and bool(q.get("ranking"))
            record("PASS" if pending_ok else "FAIL", "courier quote is PENDING with no approval")

        code, out, err = run_cmd([
            str(SCRIPTS / "courier_rate_analyzer.py"), "--mode", "weight-audit", "--dry-run",
            "--billing", str(FIXTURES / "courier_billing_sample.csv"),
            "--master-weights", str(FIXTURES / "master_weights_sample.csv"),
            "--date", "20261221", "--staging-dir", str(staging),
        ])
        data = parse_json(out) or {}
        csv_path = staging / "weight_disputes_20261221.csv"
        ok = code == 0 and data.get("status") == "PENDING" and csv_path.exists() and data.get("disputes", 0) >= 1
        record("PASS" if ok else "FAIL", "courier_rate_analyzer --mode weight-audit --dry-run flags overweight AWBs (PENDING)",
               "" if ok else f"exit {code}; {err.strip()[:200]}")
        unverified = any("UNVERIFIED" in w for w in data.get("warnings", []))
        record("PASS" if unverified else "FAIL", "courier rate card warns while UNVERIFIED")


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
    check_install_script()
    check_compose()
    check_usage_logger()
    check_new_modules()
    check_dashboard_reports()
    check_margin_simulator()
    check_courier_analyzer()
    check_china_import()
    check_export_calculator()
    check_export_documents()
    check_automation_suite()
    check_bootstrap_and_executor()
    check_deploy_executor_units()
    check_dead_stock_aging()
    check_brand_registry()
    check_gst_filing_packet()
    check_tds_msme_packets()
    check_image_sync()
    check_growth_ops()
    check_advanced_scaling()
    check_cash_and_returns()
    check_erpnext_payments()
    check_implementation_gaps()
    check_live_bridge_tools()
    check_owner_decisions_and_safe_pause()
    check_final_gap_closure()
    check_crossrun_channel_dedupe()
    check_live_transports()
    check_simulation_harness()
    check_inspect_fixtures()
    pending = check_dry_runs()
    pending += check_full_cycle()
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
