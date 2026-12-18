import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(SCRIPTS))

import channel_ingest as ci  # noqa: E402
from common import payload_hash  # noqa: E402

MAPPINGS = SCRIPTS / "config" / "channel_mappings.json"


class ChannelIngestTests(unittest.TestCase):
    def setUp(self):
        self.mappings = json.loads(MAPPINGS.read_text(encoding="utf-8"))
        _, self.rows = ci.load_table(FIXTURES / "meesho_sample.csv")

    def test_valid_duplicate_and_bad_rows(self):
        result = ci.normalise(self.rows, self.mappings["meesho"], "meesho")
        self.assertEqual([o["channel_order_id"] for o in result.orders], ["MSH-1001", "MSH-1002", "MSH-1005"])
        self.assertEqual(result.duplicates_skipped, 1)
        self.assertEqual(len(result.exceptions), 3)  # zero quantity, bad amount, conflicting duplicate

    def test_dates_and_amounts_normalised(self):
        result = ci.normalise(self.rows, self.mappings["meesho"], "meesho")
        by_id = {o["channel_order_id"]: o for o in result.orders}
        self.assertEqual(by_id["MSH-1002"]["order_date"], "2026-12-10")  # DD/MM/YYYY read correctly
        self.assertEqual(by_id["MSH-1002"]["amount"], "698.00")

    def test_flipkart_fixture_normalises(self):
        _, rows = ci.load_table(FIXTURES / "flipkart_sample.csv")
        result = ci.normalise(rows, self.mappings["flipkart"], "flipkart")
        self.assertEqual(len(result.orders), 2)
        self.assertEqual(result.exceptions, [])

    def test_run_writes_pending_proposal_with_valid_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = ci.run("meesho", ["--input", str(FIXTURES / "meesho_sample.csv"), "--staging-dir", tmp])
            self.assertEqual(code, 0)
            summary = json.loads(buf.getvalue())
            proposal = json.loads(Path(summary["proposal_file"]).read_text(encoding="utf-8"))
            self.assertEqual(proposal["status"], "PENDING")
            self.assertEqual(proposal["action_type"], "ORDER_IMPORT")
            self.assertEqual(proposal["payload_hash"], payload_hash(proposal["payload"]))
            self.assertEqual(len(proposal["payload"]["orders"]), 3)

    def test_live_flag_is_refused_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = ci.run("meesho", ["--input", str(FIXTURES / "meesho_sample.csv"), "--staging-dir", tmp, "--live"])
            self.assertEqual(code, 3)
            self.assertEqual(list(Path(tmp).glob("*.json")), [])

    def test_missing_required_column_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.csv"
            bad.write_text("Order ID,SKU\nMSH-1,ABC\n", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = ci.run("meesho", ["--input", str(bad), "--staging-dir", tmp])
            self.assertEqual(code, 2)
            self.assertIn("Quantity", json.loads(buf.getvalue())["missing_columns"])


if __name__ == "__main__":
    unittest.main()
