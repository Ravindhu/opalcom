"""Dry-run tests for locked owner decisions (D2, D3, D5, D7, D10) and Safe Pause Mode (D10).

Offline only. Every state file and audit log is a temporary path. Live execution is tested as refused.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import ai_cost_governor as acg  # noqa: E402
import approval_store as ast_  # noqa: E402
import execute_approved as ea  # noqa: E402
import owner_decisions as od  # noqa: E402
import run_engine as re_engine  # noqa: E402
import safe_pause as sp  # noqa: E402
from common import now_ist  # noqa: E402

FIX = SCRIPTS / "tests" / "fixtures"
D7_ENV = ["COMPANY_IMPORTER_NAME", "COMPANY_ADDRESS", "COMPANY_GSTIN", "COMPANY_IEC", "COMPANY_LUT_ARN", "COMPANY_AD_CODE"]


def quiet(fn, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*args, **kwargs)
    return code, buf.getvalue()


class OwnerDecisionTests(unittest.TestCase):
    def test_config_validates(self):
        self.assertEqual(od.validate(od.load()), [])

    def test_each_locked_decision_has_status_and_value(self):
        decisions = od.load()["decisions"]
        for code, value in od.EXPECTED.items():
            self.assertEqual(decisions[code]["status"], "LOCKED", code)
            self.assertEqual(decisions[code]["value"], value, code)

    def test_config_holds_no_identifiers(self):
        text = (SCRIPTS / "config" / "owner_decisions.json").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", text), "GSTIN-shaped value")
        self.assertIsNone(re.search(r"[A-Z]{5}\d{4}[A-Z]", text), "PAN-shaped value")
        # The D7 list holds variable names only (uppercase, underscores), never values.
        names = od.load()["decisions"]["D7"]["required_env"]
        self.assertTrue(all(re.fullmatch(r"COMPANY_[A-Z_]+", n) for n in names))

    def test_validate_catches_a_changed_value_or_status(self):
        config = copy.deepcopy(od.load())
        config["decisions"]["D5"]["value"] = "SOMETHING_ELSE"
        config["decisions"]["D3"]["status"] = "OPEN"
        problems = od.validate(config)
        self.assertTrue(any(p.startswith("D5") for p in problems))
        self.assertTrue(any(p.startswith("D3") for p in problems))

    def test_validate_catches_trigger_drift(self):
        config = copy.deepcopy(od.load())
        config["decisions"]["D10"]["trigger_names"] = ["AI_SPEND_AT_85_PERCENT"]
        self.assertTrue(any("trigger_names" in p for p in od.validate(config)))

    def test_d7_placeholders_are_refused_with_names_only(self):
        env = {name: "[REPLACE_" + name + "]" for name in D7_ENV}
        env["COMPANY_IEC"] = "TODO_IEC_CODE"
        env["COMPANY_AD_CODE"] = "CHANGE_ME_AD"
        env["COMPANY_ADDRESS"] = ""
        missing = od.d7_missing(env)
        self.assertEqual(sorted(missing), sorted(D7_ENV))
        with self.assertRaises(ast_.ApprovalError) as ctx:
            od.require_d7_ready(env)
        message = str(ctx.exception)
        self.assertIn("COMPANY_GSTIN", message)
        self.assertNotIn("[REPLACE_", message)
        self.assertNotIn("TODO_IEC_CODE", message)

    def test_d7_one_placeholder_still_refuses(self):
        env = {name: "FAKEVALUE-" + name for name in D7_ENV}
        env["COMPANY_LUT_ARN"] = "[REPLACE_LUT]"
        self.assertEqual(od.d7_missing(env), ["COMPANY_LUT_ARN"])
        with self.assertRaises(ast_.ApprovalError):
            od.require_d7_ready(env)
        self.assertNotIn("FAKEVALUE-COMPANY_GSTIN", str(self._raises(env)))

    def test_d7_complete_values_pass(self):
        env = {name: "FAKEVALUE-" + name for name in D7_ENV}
        self.assertEqual(od.d7_missing(env), [])
        od.require_d7_ready(env)  # no exception

    def _raises(self, env):
        try:
            od.require_d7_ready(env)
        except ast_.ApprovalError as exc:
            return exc
        return None


class SafePauseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "safe_pause_state.json"
        self.audit = self.tmp / "audit.jsonl"
        self.t0 = now_ist()
        patches = [mock.patch.object(sp, "STATE_PATH", self.state),
                   mock.patch.object(ast_, "AUDIT_PATH", self.audit)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def audit_text(self):
        return self.audit.read_text(encoding="utf-8") if self.audit.exists() else ""

    def test_fresh_state_is_not_paused(self):
        self.assertFalse(sp.status()["paused"])

    def test_ai_halt_pauses_and_enforce_refuses(self):
        result = sp.evaluate({"ai_spend_halt": True})
        self.assertTrue(result["paused"])
        self.assertEqual(result["fired"], [sp.TRIGGER_AI])
        with self.assertRaises(sp.SafePauseActive) as ctx:
            sp.enforce()
        self.assertIn(sp.TRIGGER_AI, ctx.exception.reasons)
        self.assertIn("safe_pause_triggered", self.audit_text())

    def test_trigger_fires_once_per_pause(self):
        sp.evaluate({"ai_spend_halt": True})
        again = sp.evaluate({"ai_spend_halt": True})
        self.assertEqual(again["fired"], [])
        self.assertTrue(again["paused"])
        self.assertEqual(len(sp.status()["triggers"]), 1)

    def test_resume_needs_actor_and_reason(self):
        sp.evaluate({"ai_spend_halt": True})
        with self.assertRaises(sp.SafePauseError):
            sp.resume("", "a long enough reason here")
        with self.assertRaises(sp.SafePauseError):
            sp.resume("owner", "short")
        self.assertTrue(sp.status()["paused"])

    def test_resume_clears_and_is_audited(self):
        sp.evaluate({"ai_spend_halt": True})
        result = sp.resume("owner-1", "Spend reviewed; resuming for the day.")
        self.assertTrue(result["changed"])
        state = sp.status()
        self.assertFalse(state["paused"])
        self.assertEqual(state["triggers"], [])
        self.assertEqual(state["resumed"]["by"], "owner-1")
        self.assertIn("safe_pause_resumed", self.audit_text())
        self.assertEqual(sp.resume("owner-1", "Spend reviewed; resuming for the day.")["changed"], False)
        sp.enforce()  # no exception once resumed

    def test_api_failures_pause_on_third_consecutive(self):
        sp.record_api_outcome(False)
        sp.record_api_outcome(False)
        self.assertFalse(sp.evaluate()["paused"])
        sp.record_api_outcome(False)
        result = sp.evaluate()
        self.assertTrue(result["paused"])
        self.assertIn(sp.TRIGGER_API, result["reasons"])

    def test_success_resets_api_failure_count(self):
        sp.record_api_outcome(False)
        sp.record_api_outcome(False)
        sp.record_api_outcome(True)
        sp.record_api_outcome(False)
        sp.record_api_outcome(False)
        self.assertFalse(sp.evaluate()["paused"])

    def test_breach_pauses_on_next_evaluation(self):
        sp.record_breach("ad-margin", "price drop below margin floor")
        result = sp.evaluate()
        self.assertTrue(result["paused"])
        self.assertIn(sp.TRIGGER_BREACH, result["reasons"])
        self.assertEqual(sp.status()["pending_breaches"], [])

    def test_digest_ack_48_hour_rule(self):
        sp.acknowledge("owner-1", now=self.t0)
        self.assertFalse(sp.evaluate(now=self.t0 + timedelta(hours=47))["paused"])
        result = sp.evaluate(now=self.t0 + timedelta(hours=48))
        self.assertTrue(result["paused"])
        self.assertIn(sp.TRIGGER_UNACK, result["reasons"])

    def test_no_acknowledgement_means_no_48_hour_trigger(self):
        self.assertFalse(sp.evaluate(now=self.t0 + timedelta(days=30))["paused"])

    def test_acknowledge_needs_actor(self):
        with self.assertRaises(sp.SafePauseError):
            sp.acknowledge("  ")

    def test_check_is_read_only(self):
        sp.check()  # no state file: no exception, and none created
        self.assertFalse(self.state.exists())
        sp.evaluate({"ai_spend_halt": True})
        with self.assertRaises(sp.SafePauseActive):
            sp.check()

    def test_halt_signal_maps_governor_state(self):
        self.assertTrue(acg.halt_signal({"state": "HALT_NON_CRITICAL"}))
        self.assertFalse(acg.halt_signal({"state": "OK"}))

    def test_full_lifecycle(self):
        sp.enforce()
        sp.evaluate({"ai_spend_halt": True})
        with self.assertRaises(sp.SafePauseActive):
            sp.enforce()
        sp.resume("owner-1", "Lifecycle test complete, resuming.")
        sp.enforce()

    def test_cli_status_and_evaluate_exit_codes(self):
        code, _ = quiet(sp.run, ["--state-path", str(self.state), "--audit-path", str(self.audit), "--evaluate", "--ai-halt"])
        self.assertEqual(code, sp.EXIT_REFUSED)
        code, _ = quiet(sp.run, ["--state-path", str(self.state), "--status"])
        self.assertEqual(code, sp.EXIT_REFUSED)
        code, out = quiet(sp.run, ["--state-path", str(self.state), "--resume", "--actor-id", "owner-1", "--reason", "short"])
        self.assertEqual(code, sp.EXIT_REFUSED)
        code, _ = quiet(sp.run, ["--state-path", str(self.state), "--resume", "--actor-id", "owner-1",
                                 "--reason", "CLI lifecycle test resume.", "--audit-path", str(self.audit)])
        self.assertEqual(code, 0)
        code, _ = quiet(sp.run, ["--state-path", str(self.state), "--status"])
        self.assertEqual(code, 0)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "safe_pause_state.json"
        self.audit = self.tmp / "audit.jsonl"
        self.staging = self.tmp / "staging"
        for p in [mock.patch.object(sp, "STATE_PATH", self.state), mock.patch.object(ast_, "AUDIT_PATH", self.audit)]:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dry_run_is_halted_by_a_stored_pause_and_writes_nothing(self):
        sp.evaluate({"ai_spend_halt": True})
        before = self.state.read_bytes()
        code, out = quiet(re_engine.run, ["--mode", "full-cycle", "--dry-run", "--input-dir", str(FIX),
                                          "--staging-dir", str(self.staging)])
        self.assertEqual(code, re_engine.REFUSED)
        self.assertIn("PAUSED", out)
        self.assertIn("SAFE PAUSE ACTIVE", out)
        # While paused, only holiday-mode payloads (D10/FR-20) may be staged. No other proposal runs.
        staged = list(self.staging.glob("*.json")) if self.staging.exists() else []
        self.assertTrue(all(json.loads(f.read_text(encoding="utf-8"))["action_type"] == "HOLIDAY_MODE_SET" for f in staged))
        self.assertEqual(self.state.read_bytes(), before)

    def test_dry_run_does_not_record_a_new_trigger(self):
        with mock.patch.object(re_engine, "ai_status", return_value={"state": "HALT_NON_CRITICAL", "spend_today_inr": "1",
                                                                       "cap_inr": "1", "percent_of_cap": "100",
                                                                       "calls_today": 0, "halt_at_inr": "1",
                                                                       "date": "2026-12-25", "log": "OK"}):
            quiet(re_engine.run, ["--mode", "full-cycle", "--dry-run", "--input-dir", str(FIX),
                                  "--staging-dir", str(self.staging)])
        self.assertFalse(self.state.exists(), "a dry-run must not record a pause")

    def test_live_execution_refused_while_paused(self):
        sp.evaluate({"ai_spend_halt": True})
        env = {k: v for k, v in os.environ.items() if not k.startswith("COMPANY_")}
        env[ast_.LIVE_ENV] = "1"
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(ea, "load_env", return_value=0), \
                mock.patch.object(ea, "ai_status", return_value={"state": "OK"}):
            code, out = quiet(ea.run, ["--live", "--staging-dir", str(self.staging)])
        self.assertEqual(code, ea.EXIT_REFUSED)
        self.assertIn("safe pause", out.lower())

    def test_live_execution_refused_without_d7_identity(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("COMPANY_")}
        env[ast_.LIVE_ENV] = "1"
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(ea, "load_env", return_value=0), \
                mock.patch.object(ea, "ai_status", return_value={"state": "OK"}):
            code, out = quiet(ea.run, ["--live", "--staging-dir", str(self.staging)])
        self.assertEqual(code, ea.EXIT_REFUSED)
        self.assertIn("D7", out)


class FixtureHygieneTests(unittest.TestCase):
    def test_no_real_looking_identifiers_in_new_files(self):
        text = (SCRIPTS / "config" / "owner_decisions.json").read_text(encoding="utf-8")
        self.assertNotIn("rzp_live_", text)
        self.assertNotIn("rzp_test_", text)


if __name__ == "__main__":
    unittest.main()
