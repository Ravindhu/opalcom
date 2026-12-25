"""Growth and ops automation: inventory ROP and lead-time forecaster, WhatsApp support engine, B2B credit guard and
studio photo prep. Dry-run only. Fixtures are synthetic: fake phone numbers (+91 0000 00000x), example.invalid emails,
no tax identifiers and no real customers."""
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import b2b_credit_guard as b2b  # noqa: E402
import inventory_forecast as inv  # noqa: E402
import studio_photo_prep as studio  # noqa: E402
import whatsapp_support_engine as wa  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "growth_ops"
RULES = inv.load_rules()
WA_RULES = wa.load_rules()
AS_OF = date(2026, 12, 25)


# ---------------------------------------------------------------- inventory
def sales_rows(sku, per_day_last30, per_day_before, as_of=AS_OF, channel="amazon"):
    rows = []
    for offset in range(90):
        d = as_of - timedelta(days=offset)
        qty = per_day_last30 if offset < 30 else per_day_before
        if qty:
            rows.append({"date": d.isoformat(), "sku": sku, "channel": channel, "qty": str(qty)})
    return rows


class InventoryTests(unittest.TestCase):
    def test_window_velocity_is_average_over_the_window(self):
        sales = sales_rows("S", 3, 0)
        self.assertEqual(inv.window_velocity(sales, "S", AS_OF, 30), Decimal("3"))
        self.assertEqual(inv.window_velocity(sales, "S", AS_OF, 60), Decimal("1.5"))
        self.assertEqual(inv.window_velocity(sales, "S", AS_OF, 90), Decimal("1"))

    def test_weighted_velocity_uses_50_30_20_weights(self):
        v, windows = inv.weighted_velocity(sales_rows("S", 3, 0), "S", AS_OF, RULES)
        self.assertEqual(v, Decimal("2.15"))  # 0.5*3 + 0.3*1.5 + 0.2*1
        self.assertEqual(windows["30"], "3.0000")

    def test_other_skus_and_outside_window_sales_are_ignored(self):
        sales = sales_rows("S", 3, 0) + sales_rows("OTHER", 99, 99)
        self.assertEqual(inv.window_velocity(sales, "S", AS_OF, 30), Decimal("3"))

    def test_classify_boundaries(self):
        band = RULES["warning_band_days"]
        self.assertEqual(inv.classify(Decimal("20.9"), 21, band), "CRITICAL")
        self.assertEqual(inv.classify(Decimal("21"), 21, band), "WARNING")   # equal to lead time is not critical
        self.assertEqual(inv.classify(Decimal("35.9"), 21, band), "WARNING")
        self.assertEqual(inv.classify(Decimal("36"), 21, band), "OK")        # lead time + 15 is OK
        self.assertEqual(inv.classify(None, 21, band), "OK")                 # zero demand has no cover limit

    def test_order_quantity_covers_lead_time_buffer_and_cycle_rounded_to_moq(self):
        # target 21 + 7 + 30 = 58 days; need 2*58 - 40 = 76 units; MOQ 100 -> 100
        self.assertEqual(inv.order_quantity(Decimal("2"), 40, 0, 21, RULES, 100), 100)
        # MOQ 50 rounds 76 up to 100
        self.assertEqual(inv.order_quantity(Decimal("2"), 40, 0, 21, RULES, 50), 100)
        # enough stock already: no order
        self.assertEqual(inv.order_quantity(Decimal("2"), 500, 0, 21, RULES, 100), 0)

    def test_fixture_flags_the_china_air_sku_and_stages_one_po_line(self):
        from gst_filing_prep import read_csv
        d = FIX / "inventory"
        res = inv.analyse(read_csv(d / "sku_master.csv"), read_csv(d / "sales_daily.csv"), read_csv(d / "stock.csv"),
                          read_csv(d / "open_pos.csv"), AS_OF, RULES)
        by = {l["sku"]: l for l in res["lines"]}
        self.assertEqual(by["SKU-C-03"]["status"], "CRITICAL")
        self.assertEqual(by["SKU-C-03"]["order_qty"], 100)
        self.assertEqual(by["SKU-C-03"]["order_value_inr"], "4500.00")
        self.assertEqual(by["SKU-A-01"]["status"], "OK")  # open PO of 300 counted as cover
        self.assertEqual(res["total_order_value_inr"], "4500.00")
        self.assertEqual([l["sku"] for l in res["po_lines"]], ["SKU-C-03"])
        self.assertTrue(any(line.startswith("CRITICAL SKU-C-03") for line in res["digest_lines"]))

    def test_open_po_counts_toward_cover(self):
        from gst_filing_prep import read_csv
        d = FIX / "inventory"
        res = inv.analyse(read_csv(d / "sku_master.csv"), read_csv(d / "sales_daily.csv"), read_csv(d / "stock.csv"),
                          read_csv(d / "open_pos.csv"), AS_OF, RULES)
        self.assertEqual(next(l for l in res["lines"] if l["sku"] == "SKU-A-01")["in_transit"], 300)

    def test_cli_stages_pending_packet_and_live_is_refused(self):
        with tempfile.TemporaryDirectory() as t:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(inv.run(["--dry-run", "--as-of", "2026-12-25", "--out-root", t]), 0)
            packet = json.loads((Path(t) / "po_reorder_20261225.json").read_text(encoding="utf-8"))
        self.assertEqual(packet["status"], "PENDING")
        self.assertEqual(packet["live_effect"], "none")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(inv.run(["--live"]), inv.EXIT_REFUSED)


# ---------------------------------------------------------------- whatsapp
class WhatsAppTests(unittest.TestCase):
    def test_each_event_maps_to_a_template_payload_in_cloud_api_shape(self):
        events = json.loads((FIX / "whatsapp" / "events.json").read_text(encoding="utf-8"))
        names = {}
        for e in events:
            p = wa.template_payload(e, WA_RULES)
            self.assertEqual(p["payload"]["messaging_product"], "whatsapp")
            self.assertEqual(p["payload"]["type"], "template")
            self.assertEqual(p["payload"]["to"], e["customer_phone"].lstrip("+"))
            self.assertEqual(p["status"], "PENDING")
            names[e["event"]] = p["payload"]["template"]["name"]
        self.assertEqual(names, {"ORDER_CONFIRMED": "order_confirmed", "AWB_DISPATCHED": "awb_dispatched",
                                 "NDR": "ndr_reattempt_prompt", "DELIVERED": "delivered_feedback"})

    def test_template_parameters_follow_configured_order(self):
        e = {"event": "AWB_DISPATCHED", "order_id": "SO-1", "customer_phone": "+910000000009",
             "customer_first_name": "Test", "courier": "C", "awb": "A1", "eta": "2026-12-28"}
        body = wa.template_payload(e, WA_RULES)["payload"]["template"]["components"][0]["parameters"]
        self.assertEqual([b["text"] for b in body], ["Test", "SO-1", "C", "A1", "2026-12-28"])

    def test_invalid_phone_is_flagged_not_dropped(self):
        e = {"event": "DELIVERED", "order_id": "SO-2", "customer_phone": "12345", "customer_first_name": "T"}
        self.assertEqual(wa.template_payload(e, WA_RULES)["review_flags"], ["PHONE_NOT_INDIA_12_DIGIT"])

    def test_unknown_event_is_refused(self):
        with self.assertRaises(wa.WhatsAppError):
            wa.template_payload({"event": "MYSTERY", "customer_phone": "+910000000001"}, WA_RULES)

    def test_intent_classification_and_precedence(self):
        cases = {
            "Please reattempt delivery tomorrow": "REATTEMPT_DELIVERY",
            "I moved, my address changed": "ADDRESS_UPDATE",
            "I want to return this, it arrived damaged": "RETURN_REQUEST",
            "Do you give a bulk wholesale quote?": "B2B_BULK_QUOTE",
            "What is the colour of the bottle?": "UNCLASSIFIED",
            "return the item to my new address": "RETURN_REQUEST",  # return is checked first
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(wa.classify_text(text, WA_RULES)[0], want)

    def test_inbound_fixture_parses_five_drafts_with_pending_tickets(self):
        webhook = json.loads((FIX / "whatsapp" / "inbound_webhook.json").read_text(encoding="utf-8"))
        drafts = wa.parse_inbound(webhook, WA_RULES)
        self.assertEqual(len(drafts), 5)
        self.assertTrue(all(d["status"] == "PENDING" for d in drafts))
        self.assertTrue(all(d["ticket"]["doctype"] == "Issue" and d["ticket"]["_status"] == "PENDING" for d in drafts))
        first = next(d for d in drafts if d["intent"] == "REATTEMPT_DELIVERY")
        self.assertIn("Test Buyer Three", first["reply_draft"])

    def test_live_flag_exits_three(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(wa.run(["--live"]), wa.EXIT_REFUSED)


# ---------------------------------------------------------------- b2b
class B2BTests(unittest.TestCase):
    def test_aging_bucket_boundaries(self):
        cases = {-5: "0-30", 0: "0-30", 30: "0-30", 31: "31-60", 60: "31-60", 61: "61-90", 90: "61-90", 91: "90+"}
        for dpd, want in cases.items():
            with self.subTest(dpd=dpd):
                self.assertEqual(b2b.bucket(dpd), want)

    def test_reminder_tier_boundaries(self):
        self.assertIsNone(b2b.reminder_tier(0))
        self.assertEqual(b2b.reminder_tier(1), "GENTLE")
        self.assertEqual(b2b.reminder_tier(30), "GENTLE")
        self.assertEqual(b2b.reminder_tier(31), "FIRM")
        self.assertEqual(b2b.reminder_tier(61), "ESCALATE")

    def _run(self, customers, orders, invoices, as_of=AS_OF):
        return b2b.analyse(customers, orders, invoices, as_of)

    def test_exposure_equal_to_limit_is_not_a_breach_but_one_rupee_over_is(self):
        cust = [{"customer_id": "C", "customer_name": "N", "credit_limit_inr": "100.00", "payment_terms_days": 30,
                 "phone": "+910000000150", "email": "x@example.invalid"}]
        at_limit = self._run(cust, [{"order_id": "O", "customer_id": "C", "order_value_inr": "100.00", "status": "TO_DISPATCH"}], [])
        self.assertEqual(at_limit["holds"], [])
        over = self._run(cust, [{"order_id": "O", "customer_id": "C", "order_value_inr": "100.01", "status": "TO_DISPATCH"}], [])
        self.assertEqual(over["holds"][0]["reasons"], ["CREDIT_LIMIT_BREACH"])

    def test_overdue_hold_starts_after_30_days_not_at_30(self):
        cust = [{"customer_id": "C", "customer_name": "N", "credit_limit_inr": "1000000.00", "payment_terms_days": 30,
                 "phone": "+910000000150", "email": "x@example.invalid"}]
        order = [{"order_id": "O", "customer_id": "C", "order_value_inr": "100.00", "status": "TO_DISPATCH"}]
        due_30 = (AS_OF - timedelta(days=30)).isoformat()
        due_31 = (AS_OF - timedelta(days=31)).isoformat()
        at_30 = self._run(cust, order, [{"invoice_id": "I", "customer_id": "C", "outstanding_inr": "5", "due_date": due_30}])
        self.assertEqual(at_30["holds"], [])
        at_31 = self._run(cust, order, [{"invoice_id": "I", "customer_id": "C", "outstanding_inr": "5", "due_date": due_31}])
        self.assertEqual(at_31["holds"][0]["reasons"], ["OVERDUE_30PLUS"])

    def test_fixture_holds_only_the_breaching_customer_with_override_status(self):
        from gst_filing_prep import read_csv
        d = FIX / "b2b"
        res = b2b.analyse(read_csv(d / "customers.csv"), read_csv(d / "open_orders.csv"), read_csv(d / "invoices.csv"), AS_OF)
        self.assertEqual([(h["order_id"], h["reasons"]) for h in res["holds"]],
                         [("SO-B-1002", ["CREDIT_LIMIT_BREACH", "OVERDUE_30PLUS"])])
        self.assertTrue(all(h["status"] == "PENDING_OVERRIDE" for h in res["holds"]))
        tiers = {r["invoice_id"]: r["tier"] for r in res["reminders"]}
        self.assertEqual(tiers, {"SI-B-0501": "GENTLE", "SI-B-0502": "FIRM", "SI-B-0503": "GENTLE"})

    def test_escalation_reminder_is_flagged_for_promoter_review(self):
        cust = [{"customer_id": "C", "customer_name": "N", "credit_limit_inr": "1000.00", "payment_terms_days": 30,
                 "phone": "+910000000150", "email": "x@example.invalid"}]
        old = (AS_OF - timedelta(days=75)).isoformat()
        res = self._run(cust, [], [{"invoice_id": "I", "customer_id": "C", "outstanding_inr": "5", "due_date": old}])
        self.assertEqual(res["reminders"][0]["tier"], "ESCALATE")
        self.assertTrue(res["reminders"][0]["review_flags"])

    def test_live_flag_exits_three(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(b2b.run(["--live"]), b2b.EXIT_REFUSED)


# ---------------------------------------------------------------- studio
class StudioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name)
        self.root = FIX / "studio" / "raw_studio_uploads"

    def tearDown(self):
        self._tmp.cleanup()

    def test_off_center_product_is_centred_on_pure_white(self):
        item = studio.process_sku("SKU-OFFCENTER-01", self.root / "SKU-OFFCENTER-01", self.out, [])
        self.assertEqual(item["status"], "PENDING")
        main = Image.open(self.out / "SKU-OFFCENTER-01" / "main.jpg").convert("RGB")
        w, h = main.size
        self.assertEqual(w, h)
        self.assertGreaterEqual(w, 1000)
        from image_sync_pipeline import border_white_fraction
        self.assertEqual(border_white_fraction(main), 1.0)
        px = main.load()
        dark = [(x, y) for x in range(w) for y in range(h) if min(px[x, y]) < 200]
        cx = (min(x for x, _ in dark) + max(x for x, _ in dark)) / 2
        cy = (min(y for _, y in dark) + max(y for _, y in dark)) / 2
        self.assertLessEqual(abs(cx - w / 2), 2)
        self.assertLessEqual(abs(cy - h / 2), 2)

    def test_grey_background_is_replaced_with_pure_white(self):
        item = studio.process_sku("SKU-GREY-02", self.root / "SKU-GREY-02", self.out, [])
        self.assertEqual(item["status"], "PENDING")
        main = Image.open(self.out / "SKU-GREY-02" / "main.jpg").convert("RGB")
        from image_sync_pipeline import border_white_fraction
        self.assertEqual(border_white_fraction(main), 1.0)
        self.assertIn("UNDER_EXPOSED_REVIEW", item["review_flags"])  # the fixture product is very dark

    def test_blank_frame_is_rejected_for_no_subject(self):
        item = studio.process_sku("SKU-BLANK-04", self.root / "SKU-BLANK-04", self.out, [])
        self.assertEqual(item["status"], "REJECTED_NO_SUBJECT")
        self.assertFalse((self.out / "SKU-BLANK-04" / "main.jpg").exists())

    def test_small_frame_is_rejected_for_size(self):
        item = studio.process_sku("SKU-TINY-03", self.root / "SKU-TINY-03", self.out, [])
        self.assertEqual(item["status"], "REJECTED_QUALITY")

    def test_brief_has_four_alternating_slots_and_only_supplied_facts(self):
        b = studio.brief("SKU-X-1", ["Holds 1 litre"])
        self.assertEqual([s["slot"] for s in b["slots"]], ["gallery_1", "gallery_2", "gallery_3", "gallery_4"])
        self.assertEqual([s["type"] for s in b["slots"]], ["INFOGRAPHIC", "LIFESTYLE", "INFOGRAPHIC", "LIFESTYLE"])
        self.assertTrue(all("Holds 1 litre" in s["prompt"] for s in b["slots"]))
        none = studio.brief("SKU-X-2", [])
        self.assertIn("none supplied yet", none["slots"][0]["prompt"])

    def test_live_flag_exits_three(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(studio.run(["--live"]), studio.EXIT_REFUSED)


# ---------------------------------------------------------------- fixture hygiene
class FixtureHygieneTests(unittest.TestCase):
    def _text_fixtures(self):
        return [p for p in FIX.rglob("*") if p.is_file() and p.suffix in {".csv", ".json"}]

    def test_no_real_looking_mobile_numbers(self):
        mobile = re.compile(r"(?<!\d)[6-9]\d{9}(?!\d)")
        for p in self._text_fixtures():
            self.assertIsNone(mobile.search(p.read_text(encoding="utf-8")), p.name)

    def test_no_pan_like_values_outside_zz_placeholder(self):
        pan = re.compile(r"[A-Z]{5}[0-9]{4}[A-Z]")
        for p in self._text_fixtures():
            for m in pan.findall(p.read_text(encoding="utf-8")):
                self.assertTrue(m.startswith("ZZZZZ") or m.startswith("FAKE"), f"{p.name}: {m}")

    def test_emails_use_reserved_invalid_domain(self):
        for p in self._text_fixtures():
            for addr in re.findall(r"[\w.+-]+@[\w.-]+", p.read_text(encoding="utf-8")):
                self.assertTrue(addr.endswith(".invalid"), f"{p.name}: {addr}")


if __name__ == "__main__":
    unittest.main()
