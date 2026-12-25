"""Dry-run tests for the final gap-closure round: digest acknowledgement, shared UTR matching, the CA review pack,
the Amazon SP-API adapter, and marketplace holiday-mode payloads. Offline. Every write goes to a temporary folder.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import approval_store as ast_  # noqa: E402
import ca_review_pack as crp  # noqa: E402
import marketplace_holiday_mode as mhm  # noqa: E402
import reconcile_settlements as rs  # noqa: E402
import razorpay_bank_recon as rzp  # noqa: E402
import run_engine as re_engine  # noqa: E402
import safe_pause as sp  # noqa: E402
import sync_amazon_spapi as amz  # noqa: E402
import telegram_approval_bot as bot  # noqa: E402
import utr_match as um  # noqa: E402
from common import now_ist  # noqa: E402

FIX = SCRIPTS / "tests" / "fixtures"
AMAZON_SAMPLE = FIX / "amazon_spapi" / "orders_sample.json"
CHAT, USER = "100000001", "200000001"


def quiet(fn, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*args, **kwargs)
    return code, buf.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "safe_pause_state.json"
        self.audit = self.tmp / "audit.jsonl"
        self.staging = self.tmp / "staging"
        self.staging.mkdir()
        for p in [mock.patch.object(sp, "STATE_PATH", self.state), mock.patch.object(ast_, "AUDIT_PATH", self.audit)]:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class DigestAcknowledgementTests(Base):
    def digest(self, lines=("Sales INR 1,000", "AI spend INR 40 of 500")):
        bot.stage_digest("digest-20261225", list(lines), self.staging)
        return bot.render_digest("digest-20261225", list(lines))

    def ack_update(self, data, who=USER, chat=CHAT):
        return {"update_id": 9, "callback_query": {"id": "cb9", "from": {"id": int(who)},
                "message": {"chat": {"id": int(chat)}}, "data": data}}

    def test_button_carries_digest_hash_and_fits_telegram_limit(self):
        msg = self.digest()
        data = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(data.startswith("ack:"))
        self.assertLessEqual(len(data.encode()), bot.CALLBACK_MAX_BYTES)
        expected = bot.digest_hash("digest-20261225", ["Sales INR 1,000", "AI spend INR 40 of 500"])[:16]
        self.assertEqual(data.split(":")[1], expected)

    def test_dry_run_acknowledge_writes_nothing(self):
        msg = self.digest()
        data = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        result = bot.handle_callback(self.ack_update(data), staging_dir=self.staging, chat_id=CHAT, users={USER}, apply=False,
                                     safe_state_path=self.state, audit_path=self.audit)
        self.assertEqual(result["action"], "WOULD_ACKNOWLEDGE")
        self.assertFalse(self.state.exists())

    def test_acknowledge_records_receipt_and_resets_48_hour_clock(self):
        old = (now_ist() - timedelta(hours=50)).isoformat()
        self.state.write_text(json.dumps({"paused": False, "triggers": [], "last_ack_at": old,
                                          "consecutive_api_failures": 0, "pending_breaches": []}), encoding="utf-8")
        self.assertTrue(sp.evaluate(path=self.state, audit_path=self.audit, now=now_ist())["fired"] == ["DIGEST_UNACK_48H"])
        self.state.write_text(json.dumps({"paused": False, "triggers": [], "last_ack_at": old,
                                          "consecutive_api_failures": 0, "pending_breaches": []}), encoding="utf-8")
        msg = self.digest()
        data = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        result = bot.handle_callback(self.ack_update(data), staging_dir=self.staging, chat_id=CHAT, users={USER}, apply=True,
                                     safe_state_path=self.state, audit_path=self.audit)
        self.assertEqual(result["action"], "ACKNOWLEDGED")
        stored = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(stored["last_ack_at"], result["acknowledged_at"])
        # The clock restarts from the acknowledgement: 47 hours later there is no trigger, 49 hours later there is.
        ack_time = now_ist()
        self.state.write_text(json.dumps({**stored, "last_ack_at": result["acknowledged_at"]}), encoding="utf-8")
        self.assertEqual(sp.evaluate(path=self.state, audit_path=self.audit, now=ack_time + timedelta(hours=47))["fired"], [])
        self.assertIn("DIGEST_UNACK_48H", sp.evaluate(path=self.state, audit_path=self.audit,
                                                      now=ack_time + timedelta(hours=49))["reasons"])

    def test_acknowledge_does_not_lift_a_pause(self):
        sp.evaluate({"ai_spend_halt": True}, path=self.state, audit_path=self.audit)
        msg = self.digest()
        data = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        bot.handle_callback(self.ack_update(data), staging_dir=self.staging, chat_id=CHAT, users={USER}, apply=True,
                            safe_state_path=self.state, audit_path=self.audit)
        self.assertTrue(sp.status(self.state)["paused"])

    def test_tampered_digest_is_refused(self):
        msg = self.digest()
        data = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        path = self.staging / "digests" / "digest-20261225.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["lines"][0] = "Sales INR 9,999,999"
        path.write_text(json.dumps(record), encoding="utf-8")
        result = bot.handle_callback(self.ack_update(data), staging_dir=self.staging, chat_id=CHAT, users={USER}, apply=True,
                                     safe_state_path=self.state, audit_path=self.audit)
        self.assertEqual(result["action"], "REFUSED_TAMPERED")
        self.assertFalse(self.state.exists())

    def test_unknown_digest_and_unauthorised_sender_are_refused(self):
        data = "ack:" + "a" * 16 + ":digest-20261225"
        self.assertEqual(bot.handle_callback(self.ack_update(data), staging_dir=self.staging, chat_id=CHAT, users={USER},
                                             apply=True, safe_state_path=self.state)["action"], "REFUSED_BAD_DATA")
        msg = self.digest()
        good = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(bot.handle_callback(self.ack_update(good, who="999000001"), staging_dir=self.staging, chat_id=CHAT,
                                             users={USER}, apply=True, safe_state_path=self.state)["action"], "REFUSED_UNAUTHORISED")

    def test_digests_stay_out_of_the_approval_queue(self):
        self.digest()
        self.assertEqual(bot.load_packets(self.staging), [])

    def test_digest_id_must_be_well_formed(self):
        with self.assertRaises(bot.BotError):
            bot.stage_digest("digest-2026", ["x"], self.staging)


class SharedUtrMatchingTests(unittest.TestCase):
    def test_tolerance_boundary_is_fifty_paise(self):
        self.assertTrue(um.within("100.00", "100.50"))
        self.assertFalse(um.within("100.00", "100.51"))
        self.assertTrue(um.within(Decimal("99.50"), "100.00"))

    def test_bank_index_reports_duplicates_and_skips_blank_utrs(self):
        rows = [{"utr": "UTR1", "credit_inr": "100"}, {"utr": " UTR1 ", "credit_inr": "101"},
                {"utr": "", "credit_inr": "5"}, {"utr": "UTR2", "credit_inr": "7"}]
        by_utr, dupes = um.index_bank(rows)
        self.assertEqual(sorted(by_utr), ["UTR1", "UTR2"])
        self.assertEqual(dupes, ["UTR1"])

    def test_three_way_match(self):
        bank, _ = um.index_bank([{"utr": "A", "credit_inr": "1"}, {"utr": "C", "credit_inr": "1"}])
        result = um.match_utrs(["A", "B"], bank)
        self.assertEqual(result["matched"], ["A"])
        self.assertEqual(result["settlement_without_bank"], ["B"])
        self.assertEqual(result["bank_without_settlement"], ["C"])

    def test_both_reconcilers_use_the_shared_helper(self):
        self.assertIs(rs.index_bank, um.index_bank)
        self.assertIs(rzp.index_bank, um.index_bank)
        self.assertIs(rzp.match_utrs, um.match_utrs)

    def test_gateway_reports_duplicate_bank_utrs(self):
        settlements = [{"settlement_id": "S1", "amount_inr": "100.00", "settled_on": "2026-12-18", "utr": "U1", "channel": "webstore"}]
        sales = [{"settlement_id": "S1", "net_inr": Decimal("100.00")}]
        bank = [{"utr": "U1", "credit_inr": "100.00"}, {"utr": "U1", "credit_inr": "100.00"}]
        result = rs.reconcile(sales, settlements, bank)
        self.assertEqual(result["duplicate_bank_utrs"], ["U1"])


class CaReviewPackTests(Base):
    def make_sources(self, with_recon=True):
        base = self.tmp / "src"
        dirs = {}
        for key in ("gst", "tds_194o", "msme", "reconciliation"):
            d = base / key
            d.mkdir(parents=True)
            dirs[key] = d
        (dirs["gst"] / "gstr1_summary_202611.json").write_text(json.dumps({"period": "2026-11", "ca_verified": False}), encoding="utf-8")
        (dirs["gst"] / "gstr3b_draft_202611.md").write_text("# draft\n", encoding="utf-8")
        (dirs["tds_194o"] / "challan_totals_202611.json").write_text(json.dumps({"ca_verified": False, "total": "0"}), encoding="utf-8")
        (dirs["msme"] / "msme_aging_20261231.csv").write_text("invoice_no\nINV-FAKE-1\n", encoding="utf-8")
        if with_recon:
            (dirs["reconciliation"] / "razorpay_summary.json").write_text(json.dumps({"ca_verified": False}), encoding="utf-8")
        else:
            dirs["reconciliation"] = None
        return dirs

    def test_pack_bundles_with_manifest_checksums_and_lock(self):
        sources = self.make_sources()
        out_root = self.tmp / "out"
        out_root.mkdir()
        result = crp.build("2026-11", sources, out_root)
        folder = out_root / "ca_review_pack_202611"
        self.assertEqual(Path(result["folder"]), folder)
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["ca_verified"], False)
        self.assertEqual(manifest["status"], "PENDING_CA_REVIEW")
        self.assertEqual(manifest["file_count"], 5)
        for entry in manifest["files"]:
            self.assertEqual(hashlib.sha256((folder / entry["path"]).read_bytes()).hexdigest(), entry["sha256"])
        sums = (folder / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(sums), 5)
        checklist = (folder / "CA_SIGN_OFF_CHECKLIST.md").read_text(encoding="utf-8")
        self.assertIn("- [ ] ", checklist)
        self.assertIn("ca_verified: false", checklist)
        self.assertNotIn("ca_verified\": true", checklist)

    def test_missing_section_is_flagged_not_hidden(self):
        sources = self.make_sources(with_recon=False)
        out_root = self.tmp / "out"
        out_root.mkdir()
        result = crp.build("2026-11", sources, out_root)
        self.assertEqual(result["sections_missing"], ["reconciliation"])
        self.assertIn("MISSING", (out_root / "ca_review_pack_202611" / "CA_SIGN_OFF_CHECKLIST.md").read_text(encoding="utf-8"))

    def test_a_source_claiming_ca_verified_true_is_refused_and_nothing_is_written(self):
        sources = self.make_sources()
        (sources["gst"] / "gstr1_summary_202611.json").write_text(json.dumps({"ca_verified": True}), encoding="utf-8")
        out_root = self.tmp / "out"
        out_root.mkdir()
        with self.assertRaises(crp.CaRefused):
            crp.build("2026-11", sources, out_root)
        self.assertFalse((out_root / "ca_review_pack_202611").exists())
        self.assertEqual(list(out_root.iterdir()), [])

    def test_nested_ca_verified_true_is_also_refused(self):
        sources = self.make_sources()
        (sources["tds_194o"] / "challan_totals_202611.json").write_text(json.dumps({"summary": {"ca_verified": True}}), encoding="utf-8")
        with self.assertRaises(crp.CaRefused):
            crp.build("2026-11", sources, self.tmp)

    def test_invalid_period_and_empty_sources_are_rejected(self):
        with self.assertRaises(crp.CaPackError):
            crp.build("2026-13", self.make_sources(), self.tmp)
        empty = {k: None for k in ("gst", "tds_194o", "msme", "reconciliation")}
        with self.assertRaises(crp.CaPackError):
            crp.build("2026-11", empty, self.tmp)

    def test_rebuild_replaces_the_folder(self):
        sources = self.make_sources()
        out_root = self.tmp / "out"
        out_root.mkdir()
        crp.build("2026-11", sources, out_root)
        (out_root / "ca_review_pack_202611" / "stale.txt").write_text("old", encoding="utf-8")
        crp.build("2026-11", sources, out_root)
        self.assertFalse((out_root / "ca_review_pack_202611" / "stale.txt").exists())


class AmazonSpApiTests(Base):
    def test_fixture_normalises_fba_and_mfn_and_skips_cancelled(self):
        payload = json.loads(AMAZON_SAMPLE.read_text(encoding="utf-8"))
        rows, canceled = amz.flatten(payload)
        self.assertEqual(canceled, 1)
        self.assertEqual({r["FulfillmentChannel"] for r in rows}, {"AFN", "MFN"})
        self.assertTrue(all(r["PurchaseDate"].count("-") == 2 for r in rows))

    def test_dry_run_is_idempotent_across_runs(self):
        code, out = quiet(amz.run, ["--input", str(AMAZON_SAMPLE), "--staging-dir", str(self.staging)], env={})
        self.assertEqual(code, 0)
        first = json.loads(out)
        self.assertEqual(first["orders_valid"], 2)
        self.assertEqual(first["duplicates_skipped"], 1)
        self.assertEqual(first["status"], "PENDING")
        proposal = json.loads(Path(first["proposal"]).read_text(encoding="utf-8"))
        self.assertEqual(proposal["status"], "PENDING")
        self.assertEqual(proposal["action_type"], "ORDER_IMPORT")
        code, out = quiet(amz.run, ["--input", str(AMAZON_SAMPLE), "--staging-dir", str(self.staging)], env={})
        second = json.loads(out)
        self.assertEqual(second["status"], "NOTHING_NEW")
        self.assertEqual(second["already_staged_skipped"], 2)

    def test_amazon_mapping_is_marked_provisional(self):
        mapping = json.loads((SCRIPTS / "config" / "channel_mappings.json").read_text(encoding="utf-8"))["amazon"]
        self.assertIs(mapping["verified"], False)
        self.assertEqual(mapping["required"]["channel_order_id"], "AmazonOrderId")

    def test_live_refused_without_flag_env_or_credentials(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ast_.LIVE_ENV, None)
            code, _ = quiet(amz.run, ["--live"], env={})
            self.assertEqual(code, 3)
        full = {"AMAZON_SP_REFRESH_TOKEN": "x", "AMAZON_SP_CLIENT_ID": "x", "AMAZON_SP_CLIENT_SECRET": "x"}
        with mock.patch.dict(os.environ, {ast_.LIVE_ENV: "1"}):
            code, out = quiet(amz.run, ["--live"], env={"AMAZON_SP_CLIENT_ID": "CHANGE_ME_ID"})
            self.assertEqual(code, 3)
            self.assertIn("AMAZON_SP_REFRESH_TOKEN", out)
            code, out = quiet(amz.run, ["--live"], env=full)
            self.assertEqual(code, 3)
            self.assertIn("AMAZON_SP_MARKETPLACE_ID", out)  # marketplace id is now required for live


class HolidayModeTests(Base):
    def test_nothing_staged_when_not_paused(self):
        self.assertEqual(mhm.stage_for_pause(sp.status(self.state), self.staging), [])

    def test_pause_stages_pending_payloads_for_each_channel(self):
        sp.evaluate({"ai_spend_halt": True}, path=self.state, audit_path=self.audit)
        code, out = quiet(mhm.run, ["--staging-dir", str(self.staging), "--state-path", str(self.state)])
        self.assertEqual(code, 0)
        files = sorted(self.staging.glob("holiday_mode_*.json"))
        self.assertEqual(len(files), 4)
        for f in files:
            record = json.loads(f.read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "PENDING")
            self.assertEqual(record["action_type"], "HOLIDAY_MODE_SET")
            self.assertEqual(record["payload"]["api_status"], "NOT_CALLED")
            self.assertEqual(record["payload"]["live_effect"], "none")
            self.assertIn("AI_SPEND_AT_85_PERCENT", record["payload"]["reason"])
        self.assertEqual({json.loads(f.read_text(encoding="utf-8"))["payload"]["channel"] for f in files},
                         set(mhm.CHANNELS))

    def test_live_and_approved_apply_are_refused(self):
        code, out = quiet(mhm.run, ["--live"])
        self.assertEqual(code, 3)
        code, out = quiet(mhm.run, ["--apply-approved", str(self.staging / "x.json")])
        self.assertEqual(code, 3)
        self.assertIn("refused", out)

    def test_run_engine_paused_path_stages_holiday_payloads(self):
        sp.evaluate({"ai_spend_halt": True}, path=self.state, audit_path=self.audit)
        code, out = quiet(re_engine.run, ["--mode", "full-cycle", "--dry-run", "--input-dir", str(FIX),
                                          "--staging-dir", str(self.staging)])
        self.assertEqual(code, re_engine.REFUSED)
        self.assertEqual(len(list(self.staging.glob("holiday_mode_*.json"))), 4)


class DigestSendRefusalTests(Base):
    def test_live_digest_send_refused_without_gates(self):
        digest_file = self.tmp / "digest.json"
        digest_file.write_text(json.dumps({"digest_id": "digest-20261225", "lines": ["x"]}), encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ast_.LIVE_ENV, None)
            code, _ = quiet(bot.run, ["--send-digest", "--live", "--digest-file", str(digest_file),
                                      "--staging-dir", str(self.staging)], env={})
            self.assertEqual(code, bot.EXIT_REFUSED)


if __name__ == "__main__":
    unittest.main()
