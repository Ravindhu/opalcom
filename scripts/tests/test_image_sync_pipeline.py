"""Image sync pipeline: Pillow renditions, white-background and quality gates, PENDING -> APPROVED enforcement, ERPNext
Website Item payloads, marketplace feed mapping, placeholder base-URL refusal and --live exit 3. Dry-run only.
Fixtures are synthetic and contain no secrets or tax identifiers."""
import contextlib
import csv
import io
import json
import re
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import image_sync_pipeline as ips  # noqa: E402

FIXTURE_RAW = ips.DEFAULT_INPUT
AS_OF = date(2026, 12, 25)
BASE = "https://cdn.fixture-only.test/opalcom-approved-media"
PAN_RE = re.compile(r"[A-Z]{5}[0-9]{4}[A-Z]")


def rows_of(path):
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def build(input_dir, out_root, skus=None):
    return ips.build_packet(input_dir, skus, AS_OF, out_root)


def by_sku(packet):
    return {i["sku"]: i for i in packet["items"]}


def approve(packet, *skus):
    p = json.loads(json.dumps(packet))
    for item in p["items"]:
        if item["sku"] in skus:
            item["status"] = "APPROVED"
    return p


class RenditionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name)
        _, self.packet = build(FIXTURE_RAW, self.out)
        self.ok = by_sku(self.packet)["SKU-OK-01"]

    def tearDown(self):
        self._tmp.cleanup()

    def _open(self, sku, name):
        return Image.open(self.out / ips.RENDITION_DIR_NAME / sku / name)

    def test_main_rendition_is_1600_square_jpeg_rgb_under_2mb(self):
        r = next(x for x in self.ok["renditions"] if x["role"] == "main_marketplace")
        with self._open("SKU-OK-01", r["file"]) as im:
            self.assertEqual((im.size, im.format, im.mode), ((1600, 1600), "JPEG", "RGB"))
        self.assertLess(r["bytes"], 2 * 1024 * 1024)

    def test_webshop_thumb_is_800_webp(self):
        r = next(x for x in self.ok["renditions"] if x["role"] == "webshop_thumb")
        with self._open("SKU-OK-01", r["file"]) as im:
            self.assertEqual((im.size, im.format), ((800, 800), "WEBP"))

    def test_gallery_renditions_are_1200_square_jpeg(self):
        galleries = [x for x in self.ok["renditions"] if x["role"] == "gallery_hi_res"]
        self.assertEqual(len(galleries), 2)
        for g in galleries:
            with self._open("SKU-OK-01", g["file"]) as im:
                self.assertEqual((im.size, im.format), ((1200, 1200), "JPEG"))

    def test_non_square_gallery_is_padded_on_pure_white(self):
        g = next(x for x in self.ok["renditions"] if x["role"] == "gallery_hi_res")
        with self._open("SKU-OK-01", g["file"]) as im:
            self.assertEqual(ips.border_white_fraction(im.convert("RGB")), 1.0)

    def test_every_rendition_has_a_sha256_and_a_planned_key(self):
        for r in self.ok["renditions"]:
            self.assertEqual(len(r["sha256"]), 64)
            self.assertEqual(r["planned_key"], f"SKU-OK-01/{r['file']}")

    def test_minio_upload_is_not_run(self):
        self.assertEqual(self.ok["minio_upload"], "NOT_RUN_DRY_RUN")
        self.assertEqual(self.packet["live_effect"], "none")
        self.assertEqual(self.packet["approved_bucket"], "opalcom-approved-media")


class WhiteBackgroundTests(unittest.TestCase):
    def test_pure_white_border_scores_one(self):
        self.assertEqual(ips.border_white_fraction(Image.new("RGB", (1200, 1200), (255, 255, 255))), 1.0)

    def test_grey_border_scores_zero(self):
        self.assertEqual(ips.border_white_fraction(Image.new("RGB", (1200, 1200), (128, 128, 128))), 0.0)

    def test_near_white_threshold_is_250_per_channel(self):
        self.assertEqual(ips.border_white_fraction(Image.new("RGB", (1000, 1000), (250, 250, 250))), 1.0)
        self.assertEqual(ips.border_white_fraction(Image.new("RGB", (1000, 1000), (249, 255, 255))), 0.0)

    def test_grey_background_is_a_review_flag_not_a_rejection(self):
        with tempfile.TemporaryDirectory() as t:
            _, packet = build(FIXTURE_RAW, Path(t), ["SKU-GREY-03"])
        item = by_sku(packet)["SKU-GREY-03"]
        self.assertEqual(item["status"], "PENDING")
        self.assertIn("MAIN_BACKGROUND_NOT_WHITE_REVIEW", item["review_flags"])


class QualityGateTests(unittest.TestCase):
    def test_main_under_1000px_is_rejected_with_no_renditions(self):
        with tempfile.TemporaryDirectory() as t:
            _, packet = build(FIXTURE_RAW, Path(t), ["SKU-SMALL-02"])
        item = by_sku(packet)["SKU-SMALL-02"]
        self.assertEqual(item["status"], "REJECTED_QUALITY")
        self.assertEqual(item["renditions"], [])
        self.assertIn("LONGEST_SIDE_BELOW_1000", item["rejected"][0]["reasons"])

    def test_exactly_1000px_passes(self):
        with tempfile.TemporaryDirectory() as t:
            folder = Path(t) / "in" / "SKU-EDGE-01"
            folder.mkdir(parents=True)
            Image.new("RGB", (1000, 800), (255, 255, 255)).save(folder / "main.jpg", "JPEG")
            _, packet = build(Path(t) / "in", Path(t) / "out", ["SKU-EDGE-01"])
        self.assertEqual(by_sku(packet)["SKU-EDGE-01"]["status"], "PENDING")

    def test_missing_main_is_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            _, packet = build(FIXTURE_RAW, Path(t), ["SKU-NOMAIN-04"])
        self.assertEqual(by_sku(packet)["SKU-NOMAIN-04"]["status"], "REJECTED_MISSING_MAIN")

    def test_bad_sku_name_is_refused(self):
        with self.assertRaises(Exception):
            ips.validate_sku("../escape")

    def test_gallery_files_sort_numerically_and_cap_at_eight(self):
        with tempfile.TemporaryDirectory() as t:
            folder = Path(t)
            for name in ["gallery_10.jpg", "gallery_2.jpg", *[f"gallery_{n}.jpg" for n in range(3, 10)]]:
                Image.new("RGB", (1000, 1000), (255, 255, 255)).save(folder / name, "JPEG")
            found = [p.name for p in ips.find_gallery(folder)]
        self.assertEqual(found, [f"gallery_{n}.jpg" for n in range(2, 10)])
        self.assertEqual(len(found), ips.MAX_GALLERY)


class ApprovalGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name)
        _, self.packet = build(FIXTURE_RAW, self.out)

    def tearDown(self):
        self._tmp.cleanup()

    def test_pending_items_produce_no_feed_rows_and_no_erp_payload(self):
        summary = ips.apply_approved(self.packet, BASE, self.out, AS_OF)
        self.assertEqual(summary["approved"], [])
        self.assertEqual(json.loads((self.out / f"erp_website_items_{AS_OF:%Y%m%d}.json").read_text(encoding="utf-8")), [])
        rows = list(rows_of(self.out / ips.FEEDS_DIR_NAME / "amazon_images_20261225.csv"))
        self.assertEqual(rows, [])

    def test_only_approved_items_are_processed(self):
        summary = ips.apply_approved(approve(self.packet, "SKU-OK-01"), BASE, self.out, AS_OF)
        self.assertEqual(summary["approved"], ["SKU-OK-01"])
        skipped = {s["sku"]: s["reason"] for s in summary["skipped"]}
        self.assertIn("SKU-GREY-03", skipped)
        self.assertIn("PENDING", skipped["SKU-GREY-03"])

    def test_rejected_quality_item_cannot_be_forced_to_approved_output(self):
        packet = json.loads(json.dumps(self.packet))
        for item in packet["items"]:
            if item["sku"] == "SKU-SMALL-02":
                item["status"] = "APPROVED"
        summary = ips.apply_approved(packet, BASE, self.out, AS_OF)
        self.assertIn("SKU-SMALL-02", [r["sku"] for r in summary["refused"]])
        self.assertNotIn("SKU-SMALL-02", summary["approved"])

    def test_tampered_rendition_is_refused_on_sha_mismatch(self):
        target = self.out / ips.RENDITION_DIR_NAME / "SKU-OK-01" / "webshop_thumb.webp"
        target.write_bytes(target.read_bytes() + b"x")
        summary = ips.apply_approved(approve(self.packet, "SKU-OK-01"), BASE, self.out, AS_OF)
        self.assertEqual(summary["approved"], [])
        self.assertIn("SHA-256 mismatch", summary["refused"][0]["reason"])

    def test_approved_item_without_main_rendition_is_refused(self):
        packet = approve(self.packet, "SKU-OK-01")
        item = by_sku(packet)["SKU-OK-01"]
        item["renditions"] = [r for r in item["renditions"] if r["role"] != "main_marketplace"]
        summary = ips.apply_approved(packet, BASE, self.out, AS_OF)
        self.assertEqual(summary["refused"][0]["reason"], "no main_marketplace rendition")


class PayloadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name)
        _, self.packet = build(FIXTURE_RAW, self.out)
        ips.apply_approved(approve(self.packet, "SKU-OK-01"), BASE, self.out, AS_OF)
        self.erp = json.loads((self.out / f"erp_website_items_{AS_OF:%Y%m%d}.json").read_text(encoding="utf-8"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_erp_website_item_payload_shape(self):
        doc = self.erp[0]
        self.assertEqual(doc["doctype"], "Website Item")
        self.assertEqual(doc["item_code"], "SKU-OK-01")
        self.assertEqual(doc["website_image"], f"{BASE}/SKU-OK-01/main_marketplace.jpg")
        self.assertEqual([g["image"] for g in doc["website_item_images"]],
                         [f"{BASE}/SKU-OK-01/gallery_hi_res_01.jpg", f"{BASE}/SKU-OK-01/gallery_hi_res_02.jpg"])
        self.assertEqual(doc["_status"], "PENDING_EXECUTION")
        self.assertIn("UNVERIFIED", doc["_schema"])

    def test_amazon_feed_maps_main_and_eight_locator_slots(self):
        rows = list(rows_of(self.out / ips.FEEDS_DIR_NAME / "amazon_images_20261225.csv"))
        self.assertEqual(rows[0]["main_product_image_locator"], f"{BASE}/SKU-OK-01/main_marketplace.jpg")
        self.assertEqual(rows[0]["other_product_image_locator_1"], f"{BASE}/SKU-OK-01/gallery_hi_res_01.jpg")
        self.assertEqual(rows[0]["other_product_image_locator_2"], f"{BASE}/SKU-OK-01/gallery_hi_res_02.jpg")
        self.assertEqual(rows[0]["other_product_image_locator_3"], "")
        self.assertEqual(sum(1 for k in rows[0] if k.startswith("other_product_image_locator_")), 8)

    def test_flipkart_and_meesho_feed_mapping(self):
        fk = list(rows_of(self.out / ips.FEEDS_DIR_NAME / "flipkart_images_20261225.csv"))
        mesho = list(rows_of(self.out / ips.FEEDS_DIR_NAME / "meesho_images_20261225.csv"))
        self.assertEqual(fk[0]["image_url"], f"{BASE}/SKU-OK-01/main_marketplace.jpg")
        self.assertEqual(mesho[0]["image_urls"].split(","),
                         [f"{BASE}/SKU-OK-01/main_marketplace.jpg", f"{BASE}/SKU-OK-01/gallery_hi_res_01.jpg",
                          f"{BASE}/SKU-OK-01/gallery_hi_res_02.jpg"])

    def test_summary_carries_pending_execution_and_unverified_warnings(self):
        summary = json.loads((self.out / f"image_sync_apply_{AS_OF:%Y%m%d}.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["status"], "PENDING_EXECUTION")
        self.assertEqual(summary["live_effect"], "none")
        self.assertTrue(any("UNVERIFIED" in w for w in summary["warnings"]))


class BaseUrlAndLiveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name)
        _, self.packet = build(FIXTURE_RAW, self.out)

    def tearDown(self):
        self._tmp.cleanup()

    def test_placeholder_or_non_https_base_urls_are_refused(self):
        for bad in ["https://CHANGE_ME.example.com", "http://cdn.fixture-only.test", "https://TODO.cdn.test",
                    "https://[REPLACE].cdn.test", "https://media.example.com", ""]:
            with self.subTest(base=bad), self.assertRaises(ips.ImageSyncError):
                ips.apply_approved(approve(self.packet, "SKU-OK-01"), bad, self.out, AS_OF)

    def test_live_flag_exits_three_for_build_and_apply(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ips.run(["--live"]), ips.EXIT_REFUSED)
            self.assertEqual(ips.run(["--live", "--apply-approved", "--packet", "x.json", "--base-url", BASE]),
                             ips.EXIT_REFUSED)
        self.assertIn("REFUSED", out.getvalue())

    def test_apply_without_packet_or_base_url_is_rejected(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ips.run(["--apply-approved"]), 2)

    def test_cli_dry_run_writes_packet_only(self):
        with contextlib.redirect_stdout(io.StringIO()):
            code = ips.run(["--dry-run", "--input-dir", str(FIXTURE_RAW), "--out-root", str(self.out), "--as-of", "2026-12-25"])
        self.assertEqual(code, 0)
        self.assertTrue((self.out / "image_sync_20261225.json").exists())
        self.assertFalse((self.out / ips.FEEDS_DIR_NAME).exists())


class SecretHygieneTests(unittest.TestCase):
    def test_outputs_and_fixture_text_carry_no_pan_or_secret_markers(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t)
            _, packet = build(FIXTURE_RAW, out)
            ips.apply_approved(approve(packet, "SKU-OK-01"), BASE, out, AS_OF)
            for f in out.rglob("*"):
                if f.is_file() and f.suffix in {".json", ".csv"}:
                    text = f.read_text(encoding="utf-8")
                    self.assertIsNone(PAN_RE.search(text.replace("ZZZZZ", "")), f.name)
                    self.assertNotIn("api_secret", text.lower())
                    self.assertNotIn("api_key", text.lower())


if __name__ == "__main__":
    unittest.main()
