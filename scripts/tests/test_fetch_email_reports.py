import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import fetch_email_reports as fer  # noqa: E402


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "data" / "processed_emails.json"
        self.staging = self.root / "staging"
        self.config = fer.load_routes()

    def tearDown(self):
        self.tmp.cleanup()

    def live(self, messages, loader=fer.fixture_loader, max_bytes=None):
        config = dict(self.config)
        if max_bytes:
            config["max_attachment_bytes"] = max_bytes
        return fer.process_messages(messages, load_bytes=loader, config=config, ledger_path=self.ledger,
                                    staging_dir=self.staging, repo_root=self.root, dry_run=False, runner=None)

    def test_fixture_dry_run_routes_expected_categories(self):
        report = fer.process_messages(fer.fixture_messages(), load_bytes=fer.fixture_loader, config=self.config,
                                      ledger_path=self.ledger, staging_dir=self.staging, repo_root=self.root,
                                      dry_run=True, runner=None)
        cats = {s["file"]: s["category"] for s in report["saved"]}
        self.assertEqual(cats["amazon_settlement_aug.csv"], "marketplace_settlement")
        self.assertEqual(cats["meesho_orders_20260821.csv"], "marketplace_orders")
        self.assertEqual(cats["shipping_bill_sample.txt"], "export_document")
        self.assertEqual(cats["ebrc_sample.txt"], "export_document")
        self.assertEqual(cats["pi_sample_factory.txt"], "china_proforma")
        statuses = [s["status"] for s in report["skipped"]]
        self.assertIn("UNSUPPORTED", statuses)
        self.assertIn("DUPLICATE_MESSAGE", statuses)
        self.assertIn("MALFORMED", statuses)
        self.assertFalse(self.ledger.exists(), "dry-run must not write the ledger")
        self.assertFalse((self.root / "data").exists(), "dry-run must not write attachments")

    def test_live_run_is_idempotent_across_reruns(self):
        first = self.live(fer.fixture_messages())
        self.assertGreater(len(first["saved"]), 0)
        second = self.live(fer.fixture_messages())
        self.assertEqual(second["saved"], [])
        statuses = {s["status"] for s in second["skipped"]}
        self.assertIn("DUPLICATE_MESSAGE", statuses)
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(ledger["attachments"]), 5)

    def test_same_attachment_under_new_message_id_is_duplicate(self):
        msg = {"message_id": "<a@x>", "sender": "reports@amazon.example", "subject": "Settlement", "attachments": [{"filename": "amazon_settlement_aug.csv"}]}
        self.live([msg])
        again = dict(msg, message_id="<b@x>")
        report = self.live([again])
        self.assertTrue(any(s["status"] == "DUPLICATE_ATTACHMENT" for s in report["skipped"]))

    def test_partial_failure_continues_with_next_attachment(self):
        msgs = [{"message_id": "<p@x>", "sender": "reports@amazon.example", "subject": "Settlement", "attachments": [
            {"filename": "amazon_settlement_aug.csv"}, {"filename": "meesho_orders_20260821.csv"}]}]

        def flaky(message, attachment):
            if "amazon" in attachment["filename"]:
                raise OSError("connection dropped")
            return fer.fixture_loader(message, attachment)

        report = self.live(msgs, loader=flaky)
        self.assertEqual(report["errors"][0]["status"], "FETCH_FAILED")
        self.assertEqual([s["file"] for s in report["saved"]], ["meesho_orders_20260821.csv"])

    def test_oversize_attachment_is_skipped(self):
        report = self.live(fer.fixture_messages()[:1], max_bytes=5)
        self.assertEqual(report["skipped"][0]["status"], "TOO_LARGE")

    def test_file_names_cannot_escape_the_folder(self):
        self.assertEqual(fer.safe_basename("../../etc/passwd"), "passwd")
        self.assertEqual(fer.safe_basename("..\\..\\bad name.csv"), "bad_name.csv")
        with self.assertRaises(fer.FetchError):
            fer.safe_basename("..")

    def test_imap_refuses_placeholders_without_connecting(self):
        with mock.patch.object(fer.imaplib, "IMAP4_SSL") as ssl:
            with self.assertRaises(fer.FetchError):
                fer.fetch_imap({"IMAP_HOST": "CHANGE_ME_imap_host", "IMAP_USER": "u", "IMAP_APP_PASSWORD": "p"})
        ssl.assert_not_called()

    def test_live_refused_without_env_flag(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            code = fer.run(["--live", "--ledger", str(self.ledger)])
        self.assertEqual(code, 3)

    def test_export_document_runs_parser_via_runner(self):
        calls = []

        def runner(path, staging):
            calls.append((path.name, staging.name))
            return {"exit": 0, "status": "OK"}

        msg = [{"message_id": "<sb@x>", "sender": "ops@cha.example", "subject": "Shipping bill", "attachments": [{"filename": "shipping_bill_sample.txt"}]}]
        fer.process_messages(msg, load_bytes=fer.fixture_loader, config=self.config, ledger_path=self.ledger,
                             staging_dir=self.staging, repo_root=self.root, dry_run=False, runner=runner)
        self.assertEqual(calls[0][0].endswith("shipping_bill_sample.txt"), True)


if __name__ == "__main__":
    unittest.main()
