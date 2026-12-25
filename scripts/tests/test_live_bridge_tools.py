"""Dry-run tests for the schema probe, rate-card importer and Telegram approval bot (roadmap §6.1-§6.3).

Offline only. Every write goes to a temporary folder; the real data/ folders are never touched. Fixtures are synthetic and
marked FIXTURE ONLY. The probe is checked to issue GET requests only.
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
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import approval_store as ast_  # noqa: E402
import erpnext_schema_probe as probe  # noqa: E402
import import_rate_cards as irc  # noqa: E402
import rate_card_drift as rd  # noqa: E402
import telegram_approval_bot as bot  # noqa: E402
from erpnext_client import ErpClient  # noqa: E402

FIX = SCRIPTS / "tests" / "fixtures"
RATE_CSV = FIX / "rate_import" / "fee_schedule_meesho.csv"
TG = FIX / "telegram_approval"
PACKETS = TG / "packets"
RATE_PACKET = "rate_card_update_20261218_meesho.json"
GST_PACKET = "gst_packet_fake_2026-11.json"
CHAT, USER = "100000001", "200000001"


def quiet(fn, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*args, **kwargs)
    return code, buf.getvalue()


def digest_of(path: Path) -> str:
    return json.loads(path.read_text(encoding="utf-8"))["payload_hash"][:16]


def cb(update_id: int, data: str, who: str = USER, chat: str = CHAT) -> dict:
    return {"update_id": update_id, "callback_query": {"id": f"cb{update_id}", "from": {"id": int(who)},
            "message": {"chat": {"id": int(chat)}}, "data": data}}


class SchemaProbeTests(unittest.TestCase):
    def test_fixture_findings_are_exact(self):
        manifest = probe.load_manifest()
        rows = probe.compare(manifest, probe.fixture_live())
        found = {(r["doctype"], r["fieldname"]): r["status"] for r in rows if r["status"] != probe.MATCHED}
        self.assertEqual(found[("Item", "custom_packed_weight_g")], probe.TYPE_MISMATCH)
        self.assertEqual(found[("Sales Invoice", "custom_194o_amount")], probe.MISSING_CUSTOM)
        self.assertEqual(found[("Warehouse", "warehouse_name")], probe.MISSING_DOCTYPE)
        self.assertEqual(len(rows), 38)

    def test_missing_standard_field_is_not_called_custom(self):
        manifest = {"doctypes": [{"name": "Account", "fields": [{"fieldname": "parent_account", "fieldtype": ["Link"]}]}]}
        rows = probe.compare(manifest, {"Account": {"fields": []}})
        self.assertEqual(rows[0]["status"], probe.MISSING_FIELD)

    def test_allowed_type_list_accepts_either(self):
        manifest = {"doctypes": [{"name": "Razorpay Settings", "fields": [{"fieldname": "api_key", "fieldtype": ["Data", "Password"]}]}]}
        rows = probe.compare(manifest, {"Razorpay Settings": {"fields": [{"fieldname": "api_key", "fieldtype": "Password"}]}})
        self.assertEqual(rows[0]["status"], probe.MATCHED)

    def test_live_probe_issues_only_get_requests(self):
        manifest = probe.load_manifest()
        live_fixture = probe.fixture_live()
        methods: list[str] = []

        def transport(method, url, headers, body):
            methods.append(method)
            name = url.rsplit("/DocType/", 1)[1]
            from urllib.parse import unquote
            name = unquote(name)
            if name not in live_fixture:
                return 404, b"{}"
            return 200, json.dumps({"data": live_fixture[name]}).encode("utf-8")

        client = ErpClient("https://erp.example.invalid", "fakekey123", "fakesecret123", transport=transport)
        live = probe.probe_live(manifest, client)
        report = probe.build_report("probe-live", probe.compare(manifest, live), manifest)
        self.assertTrue(methods)
        self.assertEqual(set(methods), {"GET"})
        self.assertEqual(report["writes_performed"], 0)

    def test_live_refused_without_flag_and_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ast_.LIVE_ENV, None)
            code, out = quiet(probe.run, ["--probe-live"])
        self.assertEqual(code, probe.EXIT_REFUSED)
        self.assertIn("REFUSED", out)

    def test_dry_run_writes_report_only_to_out_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = quiet(probe.run, ["--dry-run", "--out-dir", tmp])
            self.assertEqual(code, 0)
            report = json.loads((Path(tmp) / "schema_probe_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["mode"], "dry-run")
            self.assertEqual(report["writes_performed"], 0)
            self.assertFalse(report["manifest_verified_against_live_site"])
            self.assertEqual(report["summary"]["MISSING_DOCTYPE"], 2)

    def test_client_read_method_returns_none_for_404(self):
        client = ErpClient("https://erp.example.invalid", "fakekey123", "fakesecret123",
                           transport=lambda m, u, h, b: (404, b"{}"))
        self.assertIsNone(client.get_doctype_meta("Nope"))


class RateImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.staging = self.tmp / "staging"
        self.cards = self.tmp / "cards"
        self.cards.mkdir()
        self.audit = self.tmp / "audit.jsonl"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_csv(self, text: str) -> Path:
        path = self.tmp / "in.csv"
        path.write_text(text, encoding="utf-8")
        return path

    def stage_fixture(self) -> Path:
        result = irc.stage(RATE_CSV, self.staging, self.cards)
        return Path(result["proposal"])

    def test_stage_is_pending_and_unverified(self):
        result = irc.stage(RATE_CSV, self.staging, self.cards)
        self.assertEqual(result["status"], "PENDING")
        self.assertFalse(result["verified"])
        record = json.loads(Path(result["proposal"]).read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "PENDING")
        self.assertFalse(record["payload"]["card"]["verified"])
        slabs = [s["up_to_kg"] for s in record["payload"]["card"]["shipping_slabs"]]
        self.assertEqual(slabs, sorted(slabs))
        self.assertEqual(len(slabs), 5)
        self.assertFalse(any(k.startswith("_") for k in record["payload"]["card"]))

    def test_diff_against_existing_card_lists_changes(self):
        (self.cards / "meesho_fees.json").write_text(json.dumps({"channel": "meesho", "verified": False,
                                                                "fee_gst_pct": 12}), encoding="utf-8")
        result = irc.stage(RATE_CSV, self.staging, self.cards)
        changed = {d["field"] for d in result["diff"]}
        self.assertIn("fee_gst_pct", changed)
        self.assertIn("shipping_slabs", changed)

    def test_invalid_csvs_are_refused(self):
        header = ",".join(irc.REQUIRED)
        cases = {
            "missing column": "channel,category\nmeesho,default\n",
            "two channels": f"{header}\nmeesho,default,10,0,5,0,18,1,60,SRC,2026-12-18\nflipkart,default,10,0,5,0,18,1,60,SRC,2026-12-18\n",
            "placeholder source": f"{header}\nmeesho,default,10,0,5,0,18,1,60,CHANGE_ME,2026-12-18\n",
            "TODO source": f"{header}\nmeesho,default,10,0,5,0,18,1,60,TODO: fill in,2026-12-18\n",
            "non-numeric commission": f"{header}\nmeesho,default,ten,0,5,0,18,1,60,SRC,2026-12-18\n",
            "commission over 100": f"{header}\nmeesho,default,101,0,5,0,18,1,60,SRC,2026-12-18\n",
            "no default category": f"{header}\nmeesho,electronics,12,0,5,0,18,1,60,SRC,2026-12-18\n",
            "shared fee differs": (f"{header}\nmeesho,default,10,0,5,0,18,1,60,SRC,2026-12-18\n"
                                   f"meesho,default,10,0,6,0,18,2,90,SRC,2026-12-18\n"),
            "conflicting slab price": (f"{header}\nmeesho,default,10,0,5,0,18,1,60,SRC,2026-12-18\n"
                                       f"meesho,default,10,0,5,0,18,1,70,SRC,2026-12-18\n"),
            "bad as_of": f"{header}\nmeesho,default,10,0,5,0,18,1,60,SRC,18/12/2026\n",
            "unsupported channel": f"{header}\nwebstore,default,10,0,5,0,18,1,60,SRC,2026-12-18\n",
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(irc.ImportError_):
                irc.parse_csv(self.write_csv(text))

    def test_apply_refuses_pending_and_writes_nothing(self):
        proposal = self.stage_fixture()
        with self.assertRaises(ast_.ApprovalError):
            irc.apply_approved(proposal, self.cards, self.audit)
        self.assertFalse((self.cards / "meesho_fees.json").exists())

    def test_approved_proposal_writes_verified_card_and_keeps_return_penalty(self):
        (self.cards / "meesho_fees.json").write_text(json.dumps({"channel": "meesho", "return_penalty_inr": 60.0}), encoding="utf-8")
        proposal = self.stage_fixture()
        ast_.decide(proposal, "APPROVED", actor_id="42", actor_name="owner", audit_path=self.audit)
        result = irc.apply_approved(proposal, self.cards, self.audit)
        self.assertEqual(result["status"], "APPLIED")
        card = json.loads((self.cards / "meesho_fees.json").read_text(encoding="utf-8"))
        self.assertIs(card["verified"], True)
        self.assertEqual(card["verified_by"], "42")
        self.assertTrue(card["verified_at"])
        self.assertEqual(card["return_penalty_inr"], 60.0)
        self.assertTrue(rd.load_card(self.cards / "meesho_fees.json")["verified"] is True)
        self.assertIn("rate_card_verified", self.audit.read_text(encoding="utf-8"))

    def test_tampered_approved_payload_is_refused(self):
        proposal = self.stage_fixture()
        ast_.decide(proposal, "APPROVED", actor_id="42", audit_path=self.audit)
        record = json.loads(proposal.read_text(encoding="utf-8"))
        record["payload"]["card"]["commission_pct_by_category"]["default"] = 1.0
        proposal.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaises(ast_.ApprovalError):
            irc.apply_approved(proposal, self.cards, self.audit)
        self.assertFalse((self.cards / "meesho_fees.json").exists())

    def test_cli_apply_refusal_exit_code(self):
        proposal = self.stage_fixture()
        code, out = quiet(irc.run, ["--apply-approved", str(proposal), "--rate-card-dir", str(self.cards)],
                          )
        self.assertEqual(code, irc.EXIT_REFUSED)
        self.assertIn("REFUSED", out)


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.staging = self.tmp / "packets"
        shutil.copytree(PACKETS, self.staging)
        self.audit = self.tmp / "audit.jsonl"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def decide_cb(self, data: str, *, apply: bool = True, who: str = USER, chat: str = CHAT):
        return bot.handle_callback(cb(1, data, who=who, chat=chat), staging_dir=self.staging, chat_id=CHAT,
                                   users={USER}, apply=apply, audit_path=self.audit)

    def test_render_pending_packet_has_three_digest_bound_buttons(self):
        record = json.loads((self.staging / RATE_PACKET).read_text(encoding="utf-8"))
        msg = bot.render_packet(RATE_PACKET, record)
        row = msg["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in row], ["Approve", "Reject", "Hold"])
        for button in row:
            self.assertLessEqual(len(button["callback_data"].encode("utf-8")), bot.CALLBACK_MAX_BYTES)
            verb, digest, packet = bot.parse_callback(button["callback_data"])
            self.assertEqual(digest, digest_of(self.staging / RATE_PACKET))
            self.assertEqual(packet, RATE_PACKET)
        self.assertIn(RATE_PACKET, msg["text"])

    def test_render_masks_secret_looking_keys(self):
        record = {"action_type": "X", "status": "PENDING", "created_at": "2026-12-18T00:00:00", "payload_hash": "a" * 64,
                  "payload": {"channel": "meesho", "api_secret": "should-not-appear", "note": "ok"}}
        text = bot.render_packet("x.json", record)["text"]
        self.assertNotIn("should-not-appear", text)
        self.assertNotIn("api_secret", text)
        self.assertIn("note: ok", text)

    def test_ca_locked_and_non_pending_packets_get_no_buttons(self):
        gst = json.loads((self.staging / GST_PACKET).read_text(encoding="utf-8"))
        locked = bot.render_packet(GST_PACKET, gst)
        self.assertEqual(locked["reply_markup"]["inline_keyboard"], [])
        self.assertIn("D9", locked["text"])
        approved = dict(json.loads((self.staging / RATE_PACKET).read_text(encoding="utf-8")), status="APPROVED")
        self.assertEqual(bot.render_packet(RATE_PACKET, approved)["reply_markup"]["inline_keyboard"], [])

    def test_long_packet_name_gets_no_buttons(self):
        name = "rate_card_update_" + "x" * 40 + ".json"  # valid file name, but too long for a 64-byte callback
        record = json.loads((self.staging / RATE_PACKET).read_text(encoding="utf-8"))
        msg = bot.render_packet(name, record)
        self.assertEqual(msg["reply_markup"]["inline_keyboard"], [])
        self.assertIn("too long", msg["text"])

    def test_parse_callback_accepts_only_the_expected_shape(self):
        self.assertEqual(bot.parse_callback("approve:" + "a" * 16 + ":rate_card.json")[0], "approve")
        for bad in ["approve", "delete:" + "a" * 16 + ":x.json", "approve:zz:x.json", "approve:" + "a" * 16 + ":../x",
                    "approve:" + "A" * 16 + ":x.json"]:
            with self.subTest(bad), self.assertRaises(bot.BotError):
                bot.parse_callback(bad)

    def test_fixture_replay_decisions_are_exact_and_dry(self):
        before = {p.name: p.read_bytes() for p in self.staging.glob("*.json")}
        callbacks = json.loads((TG / "callbacks_sample.json").read_text(encoding="utf-8"))
        decisions = bot.replay_fixture(callbacks, staging_dir=self.staging, chat_id=CHAT, users={USER})
        actions = {d["update_id"]: d["action"] for d in decisions}
        self.assertEqual(actions, {1: "WOULD_APPROVED", 2: "HELD", 3: "REFUSED_CA_LOCKED", 4: "REFUSED_STALE",
                                   5: "REFUSED_UNAUTHORISED", 6: "REFUSED_BAD_DATA", 7: "HELD"})
        after = {p.name: p.read_bytes() for p in self.staging.glob("*.json")}
        self.assertEqual(before, after, "dry-run must not change any packet")

    def test_approve_and_reject_transition_packet_with_actor(self):
        result = self.decide_cb("approve:" + digest_of(self.staging / RATE_PACKET) + ":" + RATE_PACKET)
        self.assertEqual(result["action"], "APPROVED")
        record = json.loads((self.staging / RATE_PACKET).read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "APPROVED")
        self.assertEqual(record["approved_by"], USER)
        self.assertIsNotNone(record["decided_at"])
        self.assertIn("approval_decision", self.audit.read_text(encoding="utf-8"))

        gst_result = self.decide_cb("reject:" + digest_of(self.staging / GST_PACKET) + ":" + GST_PACKET)
        self.assertEqual(gst_result["action"], "REFUSED_CA_LOCKED")
        packet_reject = self.decide_cb("reject:" + digest_of(self.staging / RATE_PACKET) + ":" + RATE_PACKET)
        self.assertEqual(packet_reject["action"], "NO_CHANGE")

    def test_reject_transitions_pending_packet(self):
        result = self.decide_cb("reject:" + digest_of(self.staging / RATE_PACKET) + ":" + RATE_PACKET)
        self.assertEqual(result["action"], "REJECTED")
        self.assertEqual(json.loads((self.staging / RATE_PACKET).read_text(encoding="utf-8"))["status"], "REJECTED")

    def test_sha256_tamper_is_refused_and_status_unchanged(self):
        digest = digest_of(self.staging / RATE_PACKET)
        path = self.staging / RATE_PACKET
        record = json.loads(path.read_text(encoding="utf-8"))
        record["payload"]["channel"] = "amazon"  # change the payload, keep the old payload_hash
        path.write_text(json.dumps(record), encoding="utf-8")
        result = self.decide_cb(f"approve:{digest}:{RATE_PACKET}")
        self.assertEqual(result["action"], "REFUSED_TAMPERED")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "PENDING")

    def test_old_button_after_legitimate_restage_is_stale(self):
        old_digest = digest_of(self.staging / RATE_PACKET)
        path = self.staging / RATE_PACKET
        record = json.loads(path.read_text(encoding="utf-8"))
        record["payload"]["card"]["fixed_fee_inr"] = 6.0
        record["payload_hash"] = ast_.payload_hash(record["payload"]) if hasattr(ast_, "payload_hash") else \
            hashlib.sha256(json.dumps(record["payload"], sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
        path.write_text(json.dumps(record), encoding="utf-8")
        result = self.decide_cb(f"approve:{old_digest}:{RATE_PACKET}")
        self.assertEqual(result["action"], "REFUSED_STALE")

    def test_d9_ca_locked_packet_cannot_be_approved_or_rejected(self):
        digest = digest_of(self.staging / GST_PACKET)
        for verb in ("approve", "reject"):
            result = self.decide_cb(f"{verb}:{digest}:{GST_PACKET}")
            self.assertEqual(result["action"], "REFUSED_CA_LOCKED", verb)
        self.assertEqual(json.loads((self.staging / GST_PACKET).read_text(encoding="utf-8"))["status"], "PENDING")

    def test_unauthorised_sender_and_wrong_chat_are_refused(self):
        digest = digest_of(self.staging / RATE_PACKET)
        self.assertEqual(self.decide_cb(f"approve:{digest}:{RATE_PACKET}", who="999000001")["action"], "REFUSED_UNAUTHORISED")
        self.assertEqual(self.decide_cb(f"approve:{digest}:{RATE_PACKET}", chat="555")["action"], "REFUSED_UNAUTHORISED")
        self.assertEqual(json.loads((self.staging / RATE_PACKET).read_text(encoding="utf-8"))["status"], "PENDING")

    def test_empty_allowlist_refuses_everyone(self):
        digest = digest_of(self.staging / RATE_PACKET)
        result = bot.handle_callback(cb(1, f"approve:{digest}:{RATE_PACKET}"), staging_dir=self.staging,
                                     chat_id=CHAT, users=set(), apply=True, audit_path=self.audit)
        self.assertEqual(result["action"], "REFUSED_UNAUTHORISED")

    def test_live_actions_refused_without_flag_and_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ast_.LIVE_ENV, None)
            code, out = quiet(bot.run, ["--poll-once"], env={})
            self.assertEqual(code, bot.EXIT_REFUSED)
            code, out = quiet(bot.run, ["--send-pending", "--live"], env={})
            self.assertEqual(code, bot.EXIT_REFUSED)

    def test_live_flag_without_credentials_is_refused_before_any_network(self):
        env = {"TELEGRAM_BOT_TOKEN": "CHANGE_ME_TOKEN", "TELEGRAM_CHAT_ID": "CHANGE_ME_CHAT",
               "TELEGRAM_ALLOWED_USER_IDS": USER}
        with mock.patch.dict(os.environ, {ast_.LIVE_ENV: "1"}), \
                mock.patch.object(bot, "telegram_call", side_effect=AssertionError("no network")):
            code, out = quiet(bot.run, ["--poll-once", "--live", "--staging-dir", str(self.staging)], env=env)
        self.assertEqual(code, bot.EXIT_REFUSED)

    def test_dry_run_makes_no_network_call(self):
        with mock.patch.object(bot, "telegram_call", side_effect=AssertionError("no network in dry-run")):
            code, out = quiet(bot.run, ["--staging-dir", str(self.staging), "--callbacks-file",
                                        str(TG / "callbacks_sample.json"), "--chat-id", CHAT,
                                        "--allowed-user", USER], env={})
        self.assertEqual(code, 0)
        self.assertIn("WOULD_APPROVED", out)


class FixtureHygieneTests(unittest.TestCase):
    def test_new_fixtures_hold_no_real_looking_identifiers(self):
        files = [FIX / "erp_schema" / "doctypes.json", RATE_CSV, TG / "callbacks_sample.json", TG / "settings_sample.json",
                 *PACKETS.glob("*.json")]
        bad = []
        for f in files:
            text = f.read_text(encoding="utf-8")
            if "rzp_live_" in text or "rzp_test_" in text:
                bad.append(f.name)
        self.assertEqual(bad, [])
        self.assertIn("FIXTURE ONLY", RATE_CSV.read_text(encoding="utf-8"))
        self.assertIn("FIXTURE ONLY", (FIX / "erp_schema" / "doctypes.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
