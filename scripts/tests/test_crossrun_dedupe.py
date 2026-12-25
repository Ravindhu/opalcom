"""Cross-run duplicate protection for Meesho and Flipkart ingest (FR-07).

CSVs are generated from scripts/config/channel_mappings.json required columns with FAKE identifiers only.
"""
import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import channel_ingest as ci  # noqa: E402

MAPPINGS = json.loads((SCRIPTS / "config" / "channel_mappings.json").read_text(encoding="utf-8"))


def write_export(path: Path, channel: str, orders: list[tuple[str, str]]) -> Path:
    """Write a CSV with the channel's required columns. orders = [(fake_order_id, fake_sku), ...]."""
    req = MAPPINGS[channel]["required"]
    columns = [req["channel_order_id"], req["sku"], req["quantity"], req["order_date"], req["amount"]]
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        for order_id, sku in orders:
            writer.writerow([order_id, sku, "1", "10/12/2026", "499.00"])
    return path


def run_ingest(channel: str, csv_path: Path, staging: Path) -> dict:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ci.run(channel, ["--input", str(csv_path), "--staging-dir", str(staging)])
    summary = json.loads(buf.getvalue())
    summary["_code"] = code
    return summary


def proposal_files(staging: Path) -> list[Path]:
    return sorted(staging.glob("*.json"))


def set_status(path: Path, status: str) -> None:
    record = json.loads(path.read_text(encoding="utf-8"))
    record["status"] = status
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")


class CrossRunDedupeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.staging = self.root / "staging"
        self.staging.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def export(self, name: str, channel: str, orders):
        return write_export(self.root / name, channel, orders)

    def test_rerun_same_file_is_nothing_new_and_writes_no_proposal(self):
        for channel in ("meesho", "flipkart"):
            with self.subTest(channel=channel):
                staging = self.root / f"staging-{channel}"
                staging.mkdir()
                csv_path = self.export(f"{channel}-same.csv", channel, [("FAKE-ORD-1", "FAKE-SKU-A"), ("FAKE-ORD-2", "FAKE-SKU-B")])
                first = run_ingest(channel, csv_path, staging)
                self.assertEqual(first["status"], "PENDING")
                self.assertEqual(len(proposal_files(staging)), 1)

                second = run_ingest(channel, csv_path, staging)
                self.assertEqual(second["status"], "NOTHING_NEW")
                self.assertEqual(second["orders_valid"], 0)
                self.assertEqual(second["already_staged_skipped"], 2)
                self.assertNotIn("proposal_file", second)
                self.assertEqual(len(proposal_files(staging)), 1)

    def test_overlapping_file_stages_only_new_orders(self):
        for channel in ("meesho", "flipkart"):
            with self.subTest(channel=channel):
                staging = self.root / f"staging-overlap-{channel}"
                staging.mkdir()
                first_csv = self.export(f"{channel}-first.csv", channel, [("FAKE-ORD-1", "FAKE-SKU-A"), ("FAKE-ORD-2", "FAKE-SKU-A")])
                run_ingest(channel, first_csv, staging)

                overlap_csv = self.export(
                    f"{channel}-overlap.csv", channel,
                    [("FAKE-ORD-2", "FAKE-SKU-A"), ("FAKE-ORD-3", "FAKE-SKU-A")],
                )
                second = run_ingest(channel, overlap_csv, staging)
                self.assertEqual(second["status"], "PENDING")
                self.assertEqual(second["orders_valid"], 1)
                self.assertEqual(second["already_staged_skipped"], 1)

                newest = max(proposal_files(staging), key=lambda p: p.stat().st_mtime)
                record = json.loads(newest.read_text(encoding="utf-8"))
                self.assertEqual([o["channel_order_id"] for o in record["payload"]["orders"]], ["FAKE-ORD-3"])

    def test_rejected_proposal_does_not_block_reingest(self):
        csv_path = self.export("meesho-rejected.csv", "meesho", [("FAKE-ORD-10", "FAKE-SKU-A")])
        run_ingest("meesho", csv_path, self.staging)
        (proposal,) = proposal_files(self.staging)
        set_status(proposal, "REJECTED")

        again = run_ingest("meesho", csv_path, self.staging)
        self.assertEqual(again["status"], "PENDING")
        self.assertEqual(again["orders_valid"], 1)
        self.assertEqual(len(proposal_files(self.staging)), 2)

    def test_pending_and_approved_proposals_block_reingest(self):
        for status in ("PENDING", "APPROVED"):
            with self.subTest(status=status):
                staging = self.root / f"staging-{status}"
                staging.mkdir()
                csv_path = self.export(f"meesho-{status}.csv", "meesho", [("FAKE-ORD-20", "FAKE-SKU-A")])
                run_ingest("meesho", csv_path, staging)
                (proposal,) = proposal_files(staging)
                set_status(proposal, status)

                again = run_ingest("meesho", csv_path, staging)
                self.assertEqual(again["status"], "NOTHING_NEW")
                self.assertEqual(len(proposal_files(staging)), 1)

    def test_keys_are_scoped_to_channel(self):
        # Same order ID and SKU staged from Meesho must not block a Flipkart import.
        self.export("shared-meesho.csv", "meesho", [("FAKE-ORD-30", "FAKE-SKU-A")])
        run_ingest("meesho", self.root / "shared-meesho.csv", self.staging)

        flipkart_csv = self.export("shared-flipkart.csv", "flipkart", [("FAKE-ORD-30", "FAKE-SKU-A")])
        result = run_ingest("flipkart", flipkart_csv, self.staging)
        self.assertEqual(result["status"], "PENDING")
        self.assertEqual(result["orders_valid"], 1)

    def test_staged_keys_helper_ignores_unreadable_and_other_action_types(self):
        (self.staging / "broken.json").write_text("{not json", encoding="utf-8")
        (self.staging / "other.json").write_text(
            json.dumps({"action_type": "PRICE_CHANGE", "status": "PENDING", "payload": {"channel": "meesho", "orders": [{"channel_order_id": "FAKE-ORD-40", "sku": "FAKE-SKU-A"}]}}),
            encoding="utf-8",
        )
        self.assertEqual(ci.staged_keys(self.staging, "meesho"), set())


if __name__ == "__main__":
    unittest.main()
