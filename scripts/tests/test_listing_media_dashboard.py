import json
import sys
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from PIL import Image  # noqa: E402

import log_ai_usage as usage  # noqa: E402
import media_pipeline as media  # noqa: E402
import optimize_listing as ol  # noqa: E402
import setup_promoter_dashboard as dash  # noqa: E402
from erpnext_client import ErpClient, ErpError  # noqa: E402

CONFIG = SCRIPTS / "config" / "ai_governor.json"
PRICING = SCRIPTS / "config" / "ai_pricing.json"
IST = ZoneInfo("Asia/Kolkata")
WHEN = datetime(2026, 12, 18, 9, 30, tzinfo=IST)


def make_raw(folder: Path, names_sizes: list[tuple[str, tuple[int, int]]]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, size in names_sizes:
        Image.new("RGB", size, (200, 30, 30)).save(folder / name)


class MediaPipelineTests(unittest.TestCase):
    def test_outputs_have_spec_sizes_formats_and_white_padding(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "raw" / "SKU-1"
            make_raw(raw, [("a.png", (800, 600)), ("b.jpg", (300, 900))])
            outs = {o["file"]: o for o in media.build_outputs("SKU-1", media.list_raw(Path(tmp) / "raw", "SKU-1"))}
        self.assertEqual(outs["SKU-1_amazon_main.jpg"]["width"], 2000)
        self.assertEqual(outs["SKU-1_flipkart_1.jpg"]["width"], 1500)
        self.assertEqual(outs["SKU-1_meesho_1.jpg"]["width"], 1080)
        self.assertEqual(outs["SKU-1_web_1.webp"]["format"], "WEBP")
        self.assertIn("amazon_gallery_01.jpg", outs)
        self.assertLess(len(outs["SKU-1_meesho_1.jpg"]["bytes"]), 1024 * 1024)
        self.assertLess(len(outs["SKU-1_web_1.webp"]["bytes"]), 250 * 1024)
        self.assertLess(len(outs["SKU-1_amazon_main.jpg"]["bytes"]), 5 * 1024 * 1024)

    def test_padding_is_pure_white(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "raw" / "SKU-2"
            make_raw(raw, [("a.png", (1000, 200))])
            out = media.build_outputs("SKU-2", media.list_raw(Path(tmp) / "raw", "SKU-2"))[0]
            img = Image.open(__import__("io").BytesIO(out["bytes"])).convert("RGB")
        self.assertEqual(img.getpixel((5, 5)), (255, 255, 255))

    def test_sku_is_validated(self):
        with self.assertRaises(media.MediaError):
            media.validate_sku("../etc")

    def test_dry_run_writes_preview_and_uploads_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw_dir = Path(tmp) / "raw"
            make_raw(raw_dir / "SKU-3", [("a.png", (500, 500))])
            calls = []
            result = media.process(
                ["SKU-3"], raw_dir=raw_dir, preview_dir=Path(tmp) / "prev", dry_run=True,
                client_factory=lambda env: calls.append(env) or None,
            )
            self.assertTrue((Path(tmp) / "prev" / "SKU-3" / "manifest.json").exists())
        self.assertEqual(calls, [])
        self.assertEqual(result["mode"], "dry-run")

    def test_live_upload_refused_with_placeholder_minio_settings(self):
        with self.assertRaises(media.MediaError):
            media.minio_client({"MINIO_ENDPOINT": "http://127.0.0.1:9000",
                                "MINIO_ROOT_USER": "CHANGE_ME_minio_user", "MINIO_ROOT_PASSWORD": "CHANGE_ME_minio_password"})


class ListingTests(unittest.TestCase):
    def test_copy_rules(self):
        good = {"title": "Steel Bottle", "bullets": ["x"] * 5, "backend_keywords": "bottle insulated", "description": "d"}
        self.assertEqual(ol.validate_copy(good), [])
        self.assertTrue(ol.validate_copy({**good, "bullets": ["x" * 201] + ["x"] * 4}))
        self.assertTrue(ol.validate_copy({**good, "backend_keywords": "a,b"}))
        self.assertTrue(ol.validate_copy({**good, "backend_keywords": "é" * 130}))
        self.assertTrue(ol.validate_copy({**good, "description": "Miracle product"}))

    def test_deal_lock_blocks_price_change(self):
        issues = ol.validate_price_change(current_price=Decimal("500"), proposed_price=Decimal("450"),
                                          unit_cost=Decimal("100"), min_margin_pct=Decimal("10"), deal_lock=1)
        self.assertTrue(any("deal lock" in i for i in issues))

    def test_margin_floor_rejects_low_price(self):
        issues = ol.validate_price_change(current_price=Decimal("500"), proposed_price=Decimal("110"),
                                          unit_cost=Decimal("100"), min_margin_pct=Decimal("20"), deal_lock=0)
        self.assertTrue(any("floor" in i for i in issues))
        self.assertEqual(ol.validate_price_change(current_price=Decimal("500"), proposed_price=None,
                                                  unit_cost=Decimal("100"), min_margin_pct=Decimal("20"), deal_lock=1), [])

    def test_dry_run_stages_pending_without_model_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            specs = [{"sku": "SKU-9", "product_name": "Copper Bottle", "facts": ["Holds 1 litre"], "keywords": ["copper", "bottle"],
                      "deal_lock": 0, "min_margin_pct": "10", "current_price": "499", "unit_cost": "200"}]
            result = ol.draft_all(specs, dry_run=True, staging_dir=staging, usage_path=Path(tmp) / "u.json",
                                  pricing_path=PRICING, gov_config=CONFIG, api_key="")
            rec = json.loads((staging / "listings_SKU-9.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["status"], "PENDING")
        self.assertFalse(rec["model_called"])
        self.assertEqual(result["mode"], "dry-run")

    def test_live_refused_with_placeholder_key_and_unfilled_prices(self):
        with tempfile.TemporaryDirectory() as tmp:
            specs = [{"sku": "SKU-9", "product_name": "X", "facts": [], "keywords": []}]
            with self.assertRaises(ol.ListingError):
                ol.draft_all(specs, dry_run=False, staging_dir=Path(tmp), usage_path=Path(tmp) / "u.json",
                             pricing_path=PRICING, gov_config=CONFIG, api_key="CHANGE_ME_anthropic_api_key")
            with self.assertRaises(ol.ListingError):
                ol.draft_all(specs, dry_run=False, staging_dir=Path(tmp), usage_path=Path(tmp) / "u.json",
                             pricing_path=PRICING, gov_config=CONFIG, api_key="sk-real-looking-value")

    def test_pricing_completeness(self):
        self.assertFalse(ol.pricing_is_complete({"usd_inr": None, "models": {}}))
        full = {"usd_inr": "85", "models": {"claude-sonnet-5-5": {"input_usd_per_mtok": "3", "output_usd_per_mtok": "15"}}}
        self.assertTrue(ol.pricing_is_complete(full))

    def test_publish_refuses_live_and_exports_only_approved(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            content = {"title": "T", "bullets": ["b"] * 5, "backend_keywords": "k", "description": "d"}
            approved = ol.stage_listing("A-1", content, [], staging_dir=staging, dry_run=True, model_called=False)
            rec = json.loads(approved.read_text(encoding="utf-8"))
            rec.update({"status": "APPROVED", "approved_by": "promoter"})
            approved.write_text(json.dumps(rec), encoding="utf-8")
            ol.stage_listing("B-1", content, [], staging_dir=staging, dry_run=True, model_called=False)  # stays PENDING
            code, live = ol.publish_approved(staging, dry_run=False)
            self.assertEqual(code, 3)
            code, dry = ol.publish_approved(staging, dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(dry["approved_skus"], ["A-1"])
        self.assertEqual(dry["amazon_sp_api_push"], "NOT_IMPLEMENTED")
        self.assertFalse(dry["verified"])
        self.assertIn("UNVERIFIED", dry["warning"])

    def test_confirmed_media_limits(self):
        self.assertEqual((media.SPEC_FLIPKART.size, media.SPEC_FLIPKART.max_bytes), (1500, 5 * 1024 * 1024))
        self.assertEqual((media.SPEC_WEB.size, media.SPEC_WEB.max_bytes), (1200, 250 * 1024))

    def test_edit_after_approval_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            content = {"title": "T", "bullets": ["b"] * 5, "backend_keywords": "k", "description": "d"}
            path = ol.stage_listing("C-1", content, [], staging_dir=staging, dry_run=True, model_called=False)
            rec = json.loads(path.read_text(encoding="utf-8"))
            rec.update({"status": "APPROVED", "approved_by": "promoter", "content": {**content, "title": "Changed"}})
            path.write_text(json.dumps(rec), encoding="utf-8")
            approved, rejected = ol.load_approved(staging)
        self.assertEqual(approved, [])
        self.assertEqual(rejected[0]["sku"], "C-1")


class UsageLockTests(unittest.TestCase):
    def test_record_call_creates_lock_and_accumulates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage_log.json"
            for _ in range(3):
                usage.record_call(model="claude-haiku-5-5", input_tokens=10, output_tokens=5, cost_inr="1.00",
                                  usage_path=path, config_path=CONFIG, when=WHEN)
            self.assertTrue((Path(tmp) / "usage_log.lock").exists())
            day = json.loads(path.read_text(encoding="utf-8"))[WHEN.date().isoformat()]
        self.assertEqual(len(day["calls"]), 3)
        self.assertEqual(day["spend_inr"], 3.0)

    def test_dry_run_creates_no_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            usage.record_call(model="claude-haiku-5-5", input_tokens=1, output_tokens=1, cost_inr="0.5",
                              usage_path=Path(tmp) / "usage_log.json", config_path=CONFIG, when=WHEN, dry_run=True)
            self.assertFalse((Path(tmp) / "usage_log.lock").exists())


class FakeErp:
    def __init__(self, existing_doctypes, existing_docs=()):
        self.existing = set(existing_doctypes)
        self.docs = set(existing_docs)
        self.saved = []

    def doctype_exists(self, dt):
        return dt in self.existing

    def get_doc(self, dt, name):
        return {"name": name} if (dt, name) in self.docs else None

    def save_doc(self, dt, doc):
        self.saved.append((dt, doc["name"]))
        self.docs.add((dt, doc["name"]))
        return {"name": doc["name"]}


class DashboardTests(unittest.TestCase):
    def test_plan_has_all_cards_charts_and_shortcuts(self):
        plan = dash.build_plan()
        kinds = [d["doctype"] for d in plan["docs"]]
        self.assertEqual(kinds.count("Number Card"), 4)
        self.assertEqual(kinds.count("Dashboard Chart"), 3)
        self.assertEqual(kinds.count("Workspace"), 1)
        ws = next(d for d in plan["docs"] if d["doctype"] == "Workspace")["body"]
        self.assertEqual(len(ws["shortcuts"]), 5)

    def test_dry_run_writes_plan_without_erp(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = dash.run(["--dry-run", "--plan-out", str(Path(tmp) / "plan.json")])
            self.assertTrue((Path(tmp) / "plan.json").exists())
        self.assertEqual(code, 0)

    def test_apply_refuses_when_doctype_missing(self):
        fake = FakeErp(existing_doctypes=dash.REQUIRED_DOCTYPES[:-1])
        result = dash.apply_plan(dash.build_plan(), fake)
        self.assertEqual(result["status"], "REFUSED")
        self.assertEqual(fake.saved, [])

    def test_apply_creates_missing_custom_fields_and_skips_present_ones(self):
        plan = dash.build_plan()
        present = (("Custom Field", plan["custom_fields"][0]["name"]),)
        fake = FakeErp(existing_doctypes=dash.REQUIRED_DOCTYPES, existing_docs=present)
        result = dash.apply_plan(plan, fake)
        actions = {c["name"]: c["action"] for c in result["custom_fields"]}
        self.assertEqual(actions[plan["custom_fields"][0]["name"]], "present")
        self.assertEqual(sum(1 for dt, _ in fake.saved if dt == "Custom Field"), 4)

    def test_msme_age_uses_acceptance_date_with_posting_fallback(self):
        sql = next(r["sql"] for r in dash.REPORTS if r["report_name"] == dash.MSME_REPORT)
        self.assertIn("COALESCE(p.custom_acceptance_date, p.posting_date)", sql)
        self.assertIn("custom_acceptance_date", [f["fieldname"] for f in dash.REQUIRED_CUSTOM_FIELDS])

    def test_margin_and_gst_are_labelled_provisional_or_gross(self):
        self.assertEqual(dash.MARGIN_REPORT, "SKU Gross Margin (Pre-Marketplace Fees)")
        self.assertIn("Awaiting GSTR-2B & CA Sign-Off", dash.GST_SUBTITLE)

    def test_apply_saves_reports_cards_charts_and_workspace(self):
        fake = FakeErp(existing_doctypes=dash.REQUIRED_DOCTYPES)
        result = dash.apply_plan(dash.build_plan(), fake)
        self.assertEqual(result["status"], "APPLIED")
        dashboard_saves = [dt for dt, _ in fake.saved if dt != "Custom Field"]
        # 3 Query Reports + 4 Number Cards + 3 Dashboard Charts + 1 Workspace
        self.assertEqual(len(dashboard_saves), 11)
        self.assertEqual(dashboard_saves.count("Report"), 3)

    def test_reports_are_placed_on_workspace(self):
        ws = next(d for d in dash.build_plan()["docs"] if d["doctype"] == "Workspace")["body"]
        self.assertIn(dash.MSME_REPORT, [c["number_card_name"] for c in ws["number_cards"]])
        self.assertEqual([c["chart_name"] for c in ws["charts"]][1:], [dash.MARGIN_REPORT, dash.GST_REPORT])

    def test_report_sql_passes_safety_check(self):
        for rep in dash.REPORTS:
            self.assertEqual(dash.validate_report_sql(rep["sql"]), [], rep["report_name"])

    def test_report_sql_safety_rejects_writes_and_multiple_statements(self):
        self.assertTrue(dash.validate_report_sql("DELETE FROM `tabSupplier`"))
        self.assertTrue(dash.validate_report_sql("SELECT 1; DROP TABLE x"))
        self.assertTrue(dash.validate_report_sql("SELECT name FROM tabItem WHERE 1=1 UPDATE x"))

    def test_apply_refuses_when_report_sql_is_unsafe(self):
        plan = dash.build_plan()
        plan["docs"][0]["sql_issues"] = ["report SQL must start with SELECT"]
        fake = FakeErp(existing_doctypes=dash.REQUIRED_DOCTYPES)
        self.assertEqual(dash.apply_plan(plan, fake)["status"], "REFUSED")
        self.assertEqual(fake.saved, [])

    def test_client_refuses_placeholder_credentials(self):
        with self.assertRaises(ErpError):
            ErpClient("https://erp.example.com", "CHANGE_ME_key", "secret")


if __name__ == "__main__":
    unittest.main()
