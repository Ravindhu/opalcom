"""Advanced scaling suite: Buy-Box repricing and margin-floor clamping, SKU quadrants and portfolio actions, D2C replenishment
windows, inter-state stock allocation with GSTIN checks, and e-invoice / e-way bill validation with the GSTR-2B hook.
Dry-run only. Fixtures are synthetic (fake GSTINs such as 33AAAAA0000A1Z5, fake phones, example.invalid emails)."""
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import competitor_buybox_intel as bb  # noqa: E402
import d2c_retention_engine as d2c  # noqa: E402
import einvoice_eway_bridge as ew  # noqa: E402
import regional_stock_allocator as ist  # noqa: E402
import sku_contribution_matrix as sku  # noqa: E402
from gst_filing_prep import read_csv  # noqa: E402
from margin_rules import floor_price_inc_gst, net_margin_pct  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "advanced"
AS_OF = date(2026, 12, 25)
BB_RULES = bb.load_rules()
SKU_RULES = sku.load_rules()
D2C_RULES = d2c.load_rules()
IST_RULES = ist.load_rules()
EW_RULES = ew.load_rules()


def econ(cost="220.00", fee="15", gst="18", lock="0"):
    return {"sku": "S", "unit_variable_cost_inr": cost, "fee_pct": fee, "gst_pct": gst, "campaign_deal_lock": lock}


def snap(**kw):
    base = {"sku": "S", "channel": "AMAZON", "our_price_inc_gst": "499.00", "competitor_price_inc_gst": "520.00",
            "competitor_in_stock": "N", "competitor_reviews_30d": "3", "our_buybox_share_pct": "40", "mrp_inr": "699.00"}
    base.update(kw)
    return base


# ---------------------------------------------------------------- buy-box
class BuyBoxTests(unittest.TestCase):
    def test_margin_floor_is_the_marketplace_25_percent(self):
        self.assertEqual(BB_RULES["floor_pct"], Decimal("25.0"))

    def test_competitor_out_of_stock_is_a_margin_capture_hike_capped_at_mrp(self):
        r = bb.evaluate(snap(our_price_inc_gst="499.00", mrp_inr="699.00"), econ(), BB_RULES)
        self.assertEqual((r["signal"], r["proposed_price"]), ("MARGIN_CAPTURE_HIKE", "523.95"))
        capped = bb.evaluate(snap(our_price_inc_gst="690.00", mrp_inr="699.00"), econ(), BB_RULES)
        self.assertEqual(capped["proposed_price"], "699.00")

    def test_defense_drop_is_competitor_less_nudge_when_above_floor(self):
        r = bb.evaluate(snap(competitor_in_stock="Y", competitor_price_inc_gst="455.00", our_buybox_share_pct="30"),
                        econ(), BB_RULES)
        self.assertEqual((r["signal"], r["proposed_price"]), ("BUYBOX_DEFENSE_DROP", "454.00"))

    def test_defense_drop_is_clamped_strictly_above_the_floor(self):
        floor = floor_price_inc_gst(Decimal("220.00"), Decimal("18"), Decimal("15"), Decimal("25.0"))
        r = bb.evaluate(snap(competitor_in_stock="Y", competitor_price_inc_gst="400.00", our_buybox_share_pct="20"),
                        econ(), BB_RULES)
        self.assertEqual(r["signal"], "BUYBOX_DEFENSE_DROP")
        proposed = Decimal(r["proposed_price"])
        self.assertGreater(proposed, floor)
        self.assertEqual(proposed, floor + Decimal("0.01"))
        self.assertGreaterEqual(net_margin_pct(proposed, Decimal("18"), Decimal("15"), Decimal("220.00")), Decimal("25.0"))
        self.assertIn("may not win the Buy-Box", r["reason"])

    def test_no_room_above_floor_gives_no_signal(self):
        r = bb.evaluate(snap(our_price_inc_gst="199.00", mrp_inr="249.00", competitor_in_stock="Y",
                             competitor_price_inc_gst="189.00", our_buybox_share_pct="35"),
                        econ(cost="110.00"), BB_RULES)
        self.assertEqual(r["signal"], "NO_SIGNAL")
        self.assertIn("leaves no room", r["reason"])

    def test_deal_lock_blocks_every_signal(self):
        r = bb.evaluate(snap(), econ(lock="1"), BB_RULES)
        self.assertEqual((r["signal"], r["proposed_price"]), ("LOCKED", None))

    def test_fixture_run_stages_pending_signals_and_locks_sku_c(self):
        with tempfile.TemporaryDirectory() as t:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(bb.run(["--dry-run", "--as-of", "2026-12-25", "--out-root", t]), 0)
            packet = json.loads((Path(t) / "buybox_reprice_20261225.json").read_text(encoding="utf-8"))
        self.assertEqual(packet["status"], "PENDING")
        self.assertEqual(packet["counts"], {"BUYBOX_DEFENSE_DROP": 1, "LOCKED": 1, "MARGIN_CAPTURE_HIKE": 1, "NO_SIGNAL": 2})

    def test_live_flag_exits_three(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bb.run(["--live"]), bb.EXIT_REFUSED)


# ---------------------------------------------------------------- sku quadrants
def pnl(sales, costs_sum_ex_ad, ad, days, inventory="100000", sku_id="X"):
    base = {"sku": sku_id, "net_sales_inr": str(sales), "cogs_inr": str(costs_sum_ex_ad), "landed_duty_inr": "0",
            "ad_spend_inr": str(ad), "forward_courier_inr": "0", "rto_loss_inr": "0",
            "marketplace_commission_inr": "0", "storage_fee_inr": "0", "inventory_value_inr": inventory,
            "days_of_stock": str(days)}
    return base


class SkuQuadrantTests(unittest.TestCase):
    def test_four_quadrants(self):
        self.assertEqual(sku.classify(Decimal("30"), 35, SKU_RULES), "STAR")
        self.assertEqual(sku.classify(Decimal("30"), 95, SKU_RULES), "CASH_COW")
        self.assertEqual(sku.classify(Decimal("-50"), 20, SKU_RULES), "MARGIN_BLEEDER")
        self.assertEqual(sku.classify(Decimal("-50"), 200, SKU_RULES), "DEAD_CASH_TRAP")

    def test_boundaries_margin_exactly_15_and_days_exactly_60_are_high(self):
        self.assertEqual(sku.classify(Decimal("15"), 60, SKU_RULES), "STAR")
        self.assertEqual(sku.classify(Decimal("14.99"), 60, SKU_RULES), "MARGIN_BLEEDER")
        self.assertEqual(sku.classify(Decimal("15"), 61, SKU_RULES), "CASH_COW")

    def test_contribution_includes_every_cost_line(self):
        row = {**pnl(1000, 100, 50, 30), "landed_duty_inr": "20", "forward_courier_inr": "30", "rto_loss_inr": "10",
               "marketplace_commission_inr": "40", "storage_fee_inr": "5"}
        r = sku.evaluate(row, SKU_RULES)
        self.assertEqual(r["total_cost_inr"], "255.00")
        self.assertEqual(r["contribution_inr"], "745.00")

    def test_ad_cut_is_half_of_ad_spend_and_reports_post_cut_margin(self):
        # costs 700 incl. 200 ad -> contribution 100 (10%), a bleeder with 30 days of stock
        r = sku.evaluate(pnl(1000, 700, 200, 30, sku_id="B"), SKU_RULES)
        self.assertEqual(r["quadrant"], "MARGIN_BLEEDER")
        self.assertEqual(r["action"]["type"], "AD_CUT")
        self.assertEqual(r["action"]["ad_cut_inr"], "100.00")
        self.assertEqual(r["action"]["post_cut_margin_pct"], "20.00")

    def test_dead_stock_liquidation_is_blocked_when_markdown_breaks_the_floor(self):
        r = sku.evaluate(pnl(1000, 900, 50, 200, sku_id="T"), SKU_RULES)
        self.assertEqual(r["quadrant"], "DEAD_CASH_TRAP")
        self.assertEqual(r["action"]["status"], "BLOCKED_MARGIN_FLOOR")

    def test_low_margin_sku_that_breaks_the_floor_on_markdown_is_blocked(self):
        for costs, ad in [(950, 0), (850, 90)]:
            r = sku.evaluate(pnl(1000, costs, ad, 200, sku_id="T"), SKU_RULES)
            self.assertEqual(r["quadrant"], "DEAD_CASH_TRAP")
            self.assertEqual(r["action"]["status"], "BLOCKED_MARGIN_FLOOR")

    def test_markdown_exactly_at_the_floor_is_allowed_and_just_below_is_blocked(self):
        # 20% markdown on 1000 -> 800 net. Costs ex-ad 600 -> post-markdown margin exactly 25.00 (allowed).
        at_floor = sku.evaluate(pnl(1000, 600, 300, 200, sku_id="T"), SKU_RULES)
        self.assertEqual(at_floor["quadrant"], "DEAD_CASH_TRAP")
        self.assertEqual(at_floor["action"]["post_markdown_margin_pct"], "25.00")
        self.assertEqual(at_floor["action"]["status"], "PENDING")
        # Costs ex-ad 620 -> post-markdown margin 22.50, below the floor (blocked).
        below = sku.evaluate(pnl(1000, 620, 280, 200, sku_id="T"), SKU_RULES)
        self.assertEqual(below["action"]["status"], "BLOCKED_MARGIN_FLOOR")

    def test_star_has_no_action_and_cash_cow_gets_bundle(self):
        self.assertIsNone(sku.evaluate(pnl(1000, 300, 0, 30, sku_id="S"), SKU_RULES)["action"])
        cow = sku.evaluate(pnl(1000, 300, 0, 90, sku_id="C"), SKU_RULES)
        self.assertEqual(cow["action"]["type"], "BUNDLE_TO_CLEAR")

    def test_fixture_digest_states_loss_as_a_positive_figure(self):
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
            sku.run(["--dry-run", "--as-of", "2026-12-25", "--out-root", t])
            packet = json.loads((Path(t) / "sku_portfolio_actions_20261225.json").read_text(encoding="utf-8"))
        self.assertTrue(any("loses INR 132000.00" in line for line in packet["digest_lines"]))

    def test_zero_sales_is_refused(self):
        with self.assertRaises(sku.ContributionError):
            sku.evaluate(pnl(0, 0, 0, 30), SKU_RULES)

    def test_live_flag_exits_three(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sku.run(["--live"]), sku.EXIT_REFUSED)


# ---------------------------------------------------------------- d2c
def order(cust, sku_id, d, qty=1, value=100):
    return {"order_id": f"{cust}-{d}", "customer_ref": cust, "order_date": d, "sku": sku_id, "qty": str(qty),
            "order_value_inr": str(value), "channel": "WEBSHOP"}


class D2CTests(unittest.TestCase):
    def test_replenishment_window_matching(self):
        windows, tol = D2C_RULES["windows"], D2C_RULES["tolerance"]
        self.assertEqual(d2c.nearest_window([30], windows, tol), 30)
        self.assertEqual(d2c.nearest_window([60], windows, tol), 60)
        self.assertEqual(d2c.nearest_window([90], windows, tol), 90)
        self.assertEqual(d2c.nearest_window([33], windows, tol), 30)
        self.assertEqual(d2c.nearest_window([35], windows, tol), 30)   # exactly 5 days off: inside tolerance
        self.assertIsNone(d2c.nearest_window([36], windows, tol))      # 6 days off: no window
        self.assertIsNone(d2c.nearest_window([45], windows, tol))

    def test_due_within_lead_window_triggers_a_campaign(self):
        base = AS_OF - timedelta(days=29)  # last order 29 days ago: due in 1 day
        last2 = base - timedelta(days=30)
        orders = [order("C1", "SKU-A", last2.isoformat()), order("C1", "SKU-A", base.isoformat())]
        contacts = {"C1": {"first_name": "T", "phone": "+910000000199", "email": "c1@example.invalid", "marketing_consent": "Y"}}
        res = d2c.analyse(orders, contacts, AS_OF, {**D2C_RULES, "storefront": "https://shop.fixture-only.test"})
        self.assertEqual(len(res["campaigns"]), 1)
        self.assertEqual(res["campaigns"][0]["days_to_due"], 1)

    def test_not_yet_due_outside_lead_window_is_not_campaigned(self):
        last = AS_OF - timedelta(days=10)  # due in 20 days
        orders = [order("C1", "SKU-A", (last - timedelta(days=30)).isoformat()), order("C1", "SKU-A", last.isoformat())]
        contacts = {"C1": {"first_name": "T", "phone": "+910000000199", "email": "c1@example.invalid", "marketing_consent": "Y"}}
        self.assertEqual(d2c.analyse(orders, contacts, AS_OF, D2C_RULES)["campaigns"], [])

    def test_no_marketing_consent_is_skipped_not_sent(self):
        last = AS_OF - timedelta(days=40)
        orders = [order("C2", "SKU-A", (last - timedelta(days=30)).isoformat()), order("C2", "SKU-A", last.isoformat())]
        contacts = {"C2": {"first_name": "T", "phone": "+910000000299", "email": "c2@example.invalid", "marketing_consent": "N"}}
        res = d2c.analyse(orders, contacts, AS_OF, D2C_RULES)
        self.assertEqual(res["campaigns"], [])
        self.assertEqual(res["skipped"][0]["reason"], "NO_MARKETING_CONSENT")

    def test_storefront_link_rules(self):
        self.assertEqual(d2c.storefront_link("", "SKU-A"), ("", ["STOREFRONT_URL_NOT_SET"]))
        self.assertEqual(d2c.storefront_link("http://shop.test", "SKU-A"), ("", ["STOREFRONT_URL_INVALID"]))
        self.assertEqual(d2c.storefront_link("https://CHANGE_ME.example", "SKU-A"), ("", ["STOREFRONT_URL_INVALID"]))
        link, flags = d2c.storefront_link("https://shop.fixture-only.test/", "SKU-A")
        self.assertEqual((link, flags), ("https://shop.fixture-only.test/products/SKU-A?ref=retention", []))

    def test_vip_tier_thresholds(self):
        cases = {"19999.99": "STANDARD", "20000": "VIP", "49999.99": "VIP", "50000": "VIP_PLATINUM"}
        for total, want in cases.items():
            with self.subTest(total=total):
                rows = [order("C", "SKU-A", "2026-12-01", value=total)]
                tier = d2c.analyse(rows, {}, AS_OF, D2C_RULES)["vip_tiers"][0]["tier"]
                self.assertEqual(tier, want)

    def test_b2b_upgrade_needs_three_orders_of_twenty_units(self):
        big = [order("B", "SKU-A", f"2026-1{i}-01", qty=20) for i in range(3)]
        self.assertEqual(len(d2c.analyse(big, {}, AS_OF, D2C_RULES)["b2b_candidates"]), 1)
        small = big[:2]
        self.assertEqual(d2c.analyse(small, {}, AS_OF, D2C_RULES)["b2b_candidates"], [])

    def test_fixture_run_is_pending_and_live_is_refused(self):
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(d2c.run(["--dry-run", "--as-of", "2026-12-25", "--out-root", t]), 0)
            packet = json.loads((Path(t) / "retention_campaigns_20261225.json").read_text(encoding="utf-8"))
        self.assertEqual(packet["status"], "PENDING")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(d2c.run(["--live"]), d2c.EXIT_REFUSED)


# ---------------------------------------------------------------- ist
def ist_rows():
    state = read_csv(FIX / "ist" / "state_orders_30d.csv")
    stock = read_csv(FIX / "ist" / "home_hub_stock.csv")
    return state, stock


def fixture_profile():
    return json.loads((FIX / "ist" / "company_profile.fixture.json").read_text(encoding="utf-8"))


class IstTests(unittest.TestCase):
    def test_gstin_format_requires_fifteen_characters(self):
        self.assertEqual(ist.gstin_status(fixture_profile(), "33"), "OK")
        bad = {"branch_gstins": {"33": "33AAAAA0000A1Z"}}
        self.assertEqual(ist.gstin_status(bad, "33"), "BLOCKED_GSTIN_FORMAT")
        lower = {"branch_gstins": {"33": "33aaaaa0000a1z5"}}
        self.assertEqual(ist.gstin_status(lower, "33"), "BLOCKED_GSTIN_FORMAT")
        self.assertEqual(ist.gstin_status({"branch_gstins": {}}, "27"), "BLOCKED_GSTIN_NOT_CONFIGURED")
        self.assertEqual(ist.gstin_status(None, "27"), "BLOCKED_PROFILE_ABSENT")

    def test_transfer_only_where_saving_beats_cost(self):
        state, stock = ist_rows()
        res = ist.analyse(state, stock, IST_RULES, fixture_profile())
        skipped = {(s["state_code"], s["sku"]): s["reason"] for s in res["skipped"]}
        self.assertEqual(skipped[("DL", "SKU-A-01")], "TRANSFER_COST_EXCEEDS_SAVING")
        self.assertEqual(skipped[("MH", "SKU-B-02")], "TRANSFER_COST_EXCEEDS_SAVING")
        props = [(p["source_customer_state"], p["qty"]) for p in res["proposals"]]
        self.assertEqual(props, [("MH", 90), ("KA", 60)])

    def test_allocation_gives_stock_to_largest_saving_first_and_stops_at_stock(self):
        state = [
            {"state_code": "MH", "sku": "S", "units_30d": "100", "ship_fee_home_inr": "60", "ship_fee_regional_inr": "40"},
            {"state_code": "KA", "sku": "S", "units_30d": "100", "ship_fee_home_inr": "60", "ship_fee_regional_inr": "55"},
        ]
        stock = [{"sku": "S", "available_qty": "120"}]
        res = ist.analyse(state, stock, IST_RULES, fixture_profile())
        self.assertEqual([(p["source_customer_state"], p["qty"]) for p in res["proposals"]], [("MH", 100), ("KA", 20)])

    def test_home_state_and_unmapped_states_are_not_transferred(self):
        state = [{"state_code": "TN", "sku": "S", "units_30d": "50", "ship_fee_home_inr": "60", "ship_fee_regional_inr": "10"},
                 {"state_code": "XX", "sku": "S", "units_30d": "50", "ship_fee_home_inr": "60", "ship_fee_regional_inr": "10"}]
        res = ist.analyse(state, [{"sku": "S", "available_qty": "500"}], IST_RULES, fixture_profile())
        self.assertEqual(res["proposals"], [])
        self.assertEqual(res["skipped"][0]["reason"], "NO_REGIONAL_HUB_FOR_STATE")

    def test_proposals_are_pending_not_taxable_and_ca_unverified_with_no_gstin_values(self):
        state, stock = ist_rows()
        res = ist.analyse(state, stock, IST_RULES, fixture_profile())
        for p in res["proposals"]:
            self.assertEqual((p["status"], p["taxable_sale"], p["ca_verified"]), ("PENDING", False, False))
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
            ist.run(["--dry-run", "--profile", str(FIX / "ist" / "company_profile.fixture.json"),
                     "--as-of", "2026-12-25", "--out-root", t])
            text = (Path(t) / "ist_allocation_20261225.json").read_text(encoding="utf-8")
        self.assertNotIn("33AAAAA0000A1Z5", text)
        self.assertNotIn("27AAAAA0000A1Z5", text)

    def test_missing_profile_blocks_every_proposal(self):
        state, stock = ist_rows()
        res = ist.analyse(state, stock, IST_RULES, None)
        self.assertTrue(res["proposals"])
        self.assertTrue(all(p["status"] == "BLOCKED_GSTIN" for p in res["proposals"]))

    def test_live_flag_exits_three(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ist.run(["--live"]), ist.EXIT_REFUSED)


# ---------------------------------------------------------------- e-invoice / e-way bill
def inv(**kw):
    base = {"invoice_no": "INV-1", "invoice_date": "2026-12-20", "supply_type": "B2B", "seller_gstin": "33AAAAA0000A1Z5",
            "buyer_gstin": "27AAAAA0000A1Z5", "place_of_supply": "27", "hsn": "392330", "taxable_value": "100.00",
            "total_value": "118.00", "consignment_value_inr": "118.00", "distance_km": "", "transporter_id": "",
            "vehicle_no": ""}
    base.update(kw)
    return base


class EInvoiceTests(unittest.TestCase):
    def test_schema_is_unverified_and_ca_flags_stay_false(self):
        self.assertFalse(ew.SCHEMA_VERIFIED)
        self.assertEqual(EW_RULES["irn_types"] & {"B2B"}, {"B2B"})

    def test_valid_b2b_invoice_gets_unsubmitted_irn_payload(self):
        r = ew.validate_invoice(inv(), EW_RULES)
        self.assertEqual(r["irn"]["status"], "IRN_VALID_NOT_SUBMITTED")
        self.assertEqual(r["irn"]["payload"]["_submit"], "NOT_SUBMITTED")
        self.assertEqual(r["irn"]["payload"]["DocDtls"]["Dt"], "20/12/2026")

    def test_missing_buyer_gstin_and_bad_hsn_are_reported(self):
        r = ew.validate_invoice(inv(buyer_gstin="", hsn="39233"), EW_RULES)
        self.assertEqual(r["irn"]["status"], "IRN_FIELDS_MISSING")
        self.assertEqual(sorted(r["irn"]["missing"]), ["buyer_gstin", "hsn"])

    def test_hsn_accepts_four_six_or_eight_digits_only(self):
        for good in ["3923", "392330", "39233010"]:
            self.assertEqual(ew.validate_invoice(inv(hsn=good), EW_RULES)["irn"]["status"], "IRN_VALID_NOT_SUBMITTED")
        for bad in ["392", "39233", "3923301"]:
            self.assertIn("hsn", ew.validate_invoice(inv(hsn=bad), EW_RULES)["irn"]["missing"])

    def test_total_below_taxable_and_zero_taxable_are_rejected(self):
        self.assertIn("total_value", ew.validate_invoice(inv(total_value="90.00"), EW_RULES)["irn"]["missing"])
        self.assertIn("taxable_value", ew.validate_invoice(inv(taxable_value="0"), EW_RULES)["irn"]["missing"])

    def test_b2c_is_not_irn_applicable(self):
        self.assertEqual(ew.validate_invoice(inv(supply_type="B2C"), EW_RULES)["irn"]["status"], "IRN_NOT_REQUIRED")

    def test_export_needs_no_buyer_gstin(self):
        r = ew.validate_invoice(inv(supply_type="EXPWP", buyer_gstin=""), EW_RULES)
        self.assertEqual(r["irn"]["status"], "IRN_VALID_NOT_SUBMITTED")

    def test_eway_threshold_boundary_is_strictly_above_50000(self):
        at = ew.validate_invoice(inv(consignment_value_inr="50000"), EW_RULES)
        self.assertEqual(at["ewb"]["status"], "EWB_NOT_REQUIRED")
        above = ew.validate_invoice(inv(consignment_value_inr="50000.01", distance_km="120", vehicle_no="FAKE0000"), EW_RULES)
        self.assertEqual(above["ewb"]["status"], "EWB_VALID_NOT_SUBMITTED")
        self.assertEqual(above["ewb"]["payload"]["_submit"], "NOT_SUBMITTED")

    def test_eway_needs_distance_and_transporter_or_vehicle(self):
        no_dist = ew.validate_invoice(inv(consignment_value_inr="70000", vehicle_no="FAKE0000"), EW_RULES)
        self.assertEqual(no_dist["ewb"]["missing"], ["distance_km"])
        no_transport = ew.validate_invoice(inv(consignment_value_inr="70000", distance_km="50"), EW_RULES)
        self.assertEqual(no_transport["ewb"]["missing"], ["transporter_id_or_vehicle_no"])

    def test_fixture_counts(self):
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
            ew.run(["--dry-run", "--as-of", "2026-12-25", "--out-root", t])
            packet = json.loads((Path(t) / "einvoice_ewb_20261225.json").read_text(encoding="utf-8"))
        by = {i["invoice_no"]: i for i in packet["invoices"]}
        self.assertEqual(by["INV-2026-0002"]["irn"]["missing"], ["buyer_gstin", "hsn"])
        self.assertEqual(by["INV-2026-0003"]["irn"]["status"], "IRN_NOT_REQUIRED")
        self.assertEqual(by["INV-2026-0004"]["ewb"]["status"], "EWB_FIELDS_MISSING")
        self.assertFalse(packet["ca_verified"])
        self.assertFalse(packet["schema_verified"])

    def test_gstr2b_hook_drops_malformed_supplier_rows_and_marks_unverified(self):
        gstr2b_fixture = Path(__file__).resolve().parent / "fixtures" / "gst" / "gstr2b_official_2026-12.json"
        raw = json.loads(gstr2b_fixture.read_text(encoding="utf-8"))
        out = ew.normalise_gstr2b(raw)
        self.assertNotIn("data", out)  # gst_filing_prep uses it as-is
        self.assertFalse(out["ca_verified"])
        self.assertFalse(out["schema_verified"])
        self.assertTrue(all(ew.GSTIN_RE.fullmatch(r["ctin"]) for r in out["b2b"]))
        bad = {"b2b": [{"ctin": "BADGSTIN", "inum": "X1", "itms": []}, {"ctin": "33AAAAA0000A1Z5", "inum": "X2", "itms": []}]}
        cleaned = ew.normalise_gstr2b(bad)
        self.assertEqual([r["inum"] for r in cleaned["b2b"]], ["X2"])
        self.assertEqual(cleaned["invalid_rows"][0]["reason"], "CTIN_FORMAT")

    def test_gstr2b_hook_writes_the_file_name_gst_filing_prep_reads(self):
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
            ew.run(["--gstr2b", str(FIX.parent / "gst" / "gstr2b_official_2026-12.json"), "--period", "2026-12",
                    "--as-of", "2026-12-25", "--out-root", t])
            self.assertTrue((Path(t) / "gstr2b_2026-12.json").exists())

    def test_live_flag_exits_three(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ew.run(["--live"]), ew.EXIT_REFUSED)


# ---------------------------------------------------------------- hygiene
class FixtureHygieneTests(unittest.TestCase):
    def test_no_real_looking_pan_mobile_or_email(self):
        pan = re.compile(r"[A-Z]{5}[0-9]{4}[A-Z]")
        mobile = re.compile(r"(?<!\d)[6-9]\d{9}(?!\d)")
        for p in FIX.rglob("*"):
            if not p.is_file() or p.suffix not in {".csv", ".json"}:
                continue
            text = p.read_text(encoding="utf-8")
            for m in pan.findall(text):
                self.assertTrue(m.startswith(("ZZZZZ", "AAAAA", "FAKE")), f"{p.name}: {m}")
            self.assertIsNone(mobile.search(text), p.name)
            for addr in re.findall(r"[\w.+-]+@[\w.-]+", text):
                self.assertTrue(addr.endswith(".invalid"), f"{p.name}: {addr}")


if __name__ == "__main__":
    unittest.main()
