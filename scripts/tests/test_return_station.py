import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import return_station as rs  # noqa: E402


class ReturnStationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.media = self.d / "unbox.jpg"
        self.media.write_bytes(b"fake jpeg bytes")

    def tearDown(self):
        self.tmp.cleanup()

    def test_validate_rejects_bad_inputs(self):
        cases = [("bad awb!", self.media, "amazon"), ("RTN0001", self.d / "x.exe", "amazon"),
                 ("RTN0001", self.d / "missing.jpg", "amazon"), ("RTN0001", self.media, "snapdeal")]
        for awb, media, channel in cases:
            with self.subTest(awb=awb, media=media.name, channel=channel), self.assertRaises(rs.ReturnError):
                rs.validate(awb, media, channel)

    def test_empty_file_rejected(self):
        empty = self.d / "empty.jpg"
        empty.write_bytes(b"")
        with self.assertRaises(rs.ReturnError):
            rs.validate("RTN0001", empty, "amazon")

    def test_dry_run_uploads_nothing_and_stages_pending(self):
        client = mock.MagicMock()
        result = rs.run_station("RTN0001234", self.media, "amazon", dry_run=True, env={}, staging_dir=self.d, client=client)
        client.put_object.assert_not_called()
        self.assertEqual(result["evidence"]["reference"], "mock://opalcom-media/returns/RTN0001234/unbox.jpg")
        self.assertEqual(len(result["staged"]), 2)
        self.assertTrue(all(Path(p).exists() for p in result["staged"]))

    def test_live_upload_uses_returns_prefix(self):
        client = mock.MagicMock()
        result = rs.run_station("RTN0001234", self.media, "flipkart", dry_run=False, env={}, staging_dir=self.d, client=client)
        args = client.put_object.call_args.kwargs
        self.assertEqual(args["Bucket"], "opalcom-media")
        self.assertEqual(args["Key"], "returns/RTN0001234/unbox.jpg")
        self.assertTrue(result["uploaded"])
        self.assertEqual(result["evidence"]["reference"], "s3://opalcom-media/returns/RTN0001234/unbox.jpg")
        self.assertFalse(result["evidence"]["public"])

    def test_public_link_only_when_explicitly_configured_https(self):
        ref = rs.evidence_reference("returns/A/b.jpg", {"RETURN_EVIDENCE_PUBLIC_BASE_URL": "https://media.example.invalid"}, False)
        self.assertTrue(ref["public"])
        blank = rs.evidence_reference("returns/A/b.jpg", {"RETURN_EVIDENCE_PUBLIC_BASE_URL": "CHANGE_ME"}, False)
        self.assertFalse(blank["public"])
        http = rs.evidence_reference("returns/A/b.jpg", {"RETURN_EVIDENCE_PUBLIC_BASE_URL": "http://insecure.example"}, False)
        self.assertFalse(http["public"])

    def test_cli_live_refused_without_env(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            code = rs.run(["--awb", "RTN0001234", "--media", str(self.media), "--channel", "amazon", "--live"])
        self.assertEqual(code, 3)


if __name__ == "__main__":
    unittest.main()
