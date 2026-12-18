import csv
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import margin_simulator as ms  # noqa: E402

FIXTURE = SCRIPTS / "tests" / "fixtures" / "candidates_sample.csv"
CONFIG = json.loads((SCRIPTS / "config" / "product_scout.json").read_text(encoding="utf-8"))

ROW = {
    "candidate_id": "T-1", "product_name": "Test Item", "category": "Misc", "hsn_code": "0000", "gst_pct": "18",
    "supplier_landed_cost_inr": "80", "packaging_bom_inr": "0", "dead_weight_g": "500", "length_cm": "10",
    "width_cm": "10", "height_cm": "10", "target_selling_price_inr": "100", "expected_rto_pct": "0",
    "competitor_avg_reviews": "10", "estimated_monthly_units": "10",
}


def cand(**overrides):
    return ms.parse_candidate({**ROW, **{k: str(v) for k, v in overrides.items()}})


def zero_card(**extra):
    base = {"commission_pct_by_category": {"default": 0}, "shipping_slabs": [{"up_to_kg": 1000, "inr": 0}],
            "fee_gst_pct": 18, "closing_fee_inr": 0, "fixed_fee_inr": 0, "collection_fee_inr": 0,
            "return_penalty_inr": 0}
    return {**base, **extra}


class WeightTests(unittest.TestCase):
    def test_volumetric_wins_when_larger(self):
        # 30 x 20 x 10 = 6000 cm3 / 5000 = 1.2 kg; dead weight 0.5 kg
        c = cand(length_cm=30, width_cm=20, height_cm=10, dead_weight_g=500)
        kg, basis = ms.chargeable(c)
        self.assertEqual(basis, "volumetric")
        self.assertEqual(kg, Decimal("1.2"))

    def test_dead_weight_wins_when_larger(self):
        c = cand(length_cm=10, width_cm=10, height_cm=10, dead_weight_g=2000)
        kg, basis = ms.chargeable(c)
        self.assertEqual((kg, basis), (Decimal("2"), "dead_weight"))

    def test_shipping_slab_selection_and_overflow(self):
        slabs = [{"up_to_kg": 0.5, "inr": 60}, {"up_to_kg": 1.0, "inr": 75}]
        self.assertEqual(ms.shipping_for(Decimal("0.4"), slabs), Decimal("60.00"))
        self.assertEqual(ms.shipping_for(Decimal("1.0"), slabs), Decimal("75.00"))
        with self.assertRaises(ms.SimulatorError):
            ms.shipping_for(Decimal("3"), slabs)


class MarginMathTests(unittest.TestCase):
    def test_hand_calculated_margin(self):
        # price 1000 incl 18% GST -> output GST 152.54, net revenue 847.46
        # commission 10% = 100; fee GST 18% on 100 = 18; shipping 50; landed 200; no RTO
        # net = 847.46 - (100 + 18 + 50 + 200) = 479.46
        c = cand(target_selling_price_inr=1000, supplier_landed_cost_inr=200, expected_rto_pct=0)
        rc = zero_card(commission_pct_by_category={"default": 10}, shipping_slabs=[{"up_to_kg": 1000, "inr": 50}])
        e = ms.channel_economics(c, "amazon_in", rc)
        self.assertEqual(e["output_gst_inr"], Decimal("152.54"))
        self.assertEqual(e["net_revenue_inr"], Decimal("847.46"))
        self.assertEqual(e["net_contribution_inr"], Decimal("479.46"))

    def test_rto_amortisation_formula(self):
        # rto 10% -> factor 0.10 / 0.90 = 1/9; return loss = shipping 50 + penalty 0
        c = cand(target_selling_price_inr=1000, supplier_landed_cost_inr=0, expected_rto_pct=10)
        rc = zero_card(shipping_slabs=[{"up_to_kg": 1000, "inr": 50}])
        e = ms.channel_economics(c, "flipkart", rc)
        self.assertEqual(e["rto_loss_inr"], Decimal("5.56"))

    def test_return_penalty_is_added_to_return_loss(self):
        c = cand(target_selling_price_inr=1000, expected_rto_pct=10)
        rc = zero_card(shipping_slabs=[{"up_to_kg": 1000, "inr": 50}], return_penalty_inr=60)
        e = ms.channel_economics(c, "meesho", rc)
        self.assertEqual(e["rto_loss_inr"], Decimal("12.22"))  # (1/9) x (50 + 60)

    def test_gateway_fee_for_own_storefront(self):
        c = cand(target_selling_price_inr=1000, supplier_landed_cost_inr=0)
        rc = zero_card(gateway_pct=2.0, gateway_gst_pct=18)
        e = ms.channel_economics(c, "own_storefront", rc)
        self.assertEqual(e["gateway_inr"], Decimal("23.60"))  # 1000 x 2% x 1.18


class ThresholdTests(unittest.TestCase):
    def _cards(self, own_gateway_pct=0):
        plain = zero_card()
        own = zero_card(gateway_pct=own_gateway_pct, gateway_gst_pct=0)
        return {"amazon_in": plain, "flipkart": plain, "meesho": plain, "own_storefront": own}

    def test_blended_below_25_is_rejected(self):
        # GST 0, price 100, landed 80 -> 20% margin on every channel
        c = cand(gst_pct=0, target_selling_price_inr=100, supplier_landed_cost_inr=80)
        r = ms.evaluate(c, self._cards(), CONFIG)
        self.assertEqual(r["decision"], "AUTO_REJECT")
        self.assertTrue(any("blended" in x for x in r["reject_reasons"]))

    def test_own_storefront_below_28_is_rejected_even_if_blended_passes(self):
        # three channels at 30%, own storefront at 10% -> blended exactly 25%
        c = cand(gst_pct=0, target_selling_price_inr=100, supplier_landed_cost_inr=70)
        r = ms.evaluate(c, self._cards(own_gateway_pct=20), CONFIG)
        self.assertEqual(r["blended_margin_pct"], Decimal("25.00"))
        self.assertEqual(r["decision"], "AUTO_REJECT")
        self.assertTrue(any("Own Storefront" in x for x in r["reject_reasons"]))

    def test_passing_candidate_goes_to_review(self):
        c = cand(gst_pct=0, target_selling_price_inr=100, supplier_landed_cost_inr=50)
        r = ms.evaluate(c, self._cards(), CONFIG)
        self.assertEqual(r["decision"], "REVIEW")
        self.assertEqual(r["reject_reasons"], [])


class ComplianceFlagTests(unittest.TestCase):
    def test_bis_flag_for_electrical_item(self):
        c = cand(product_name="Electric Kettle 1.5L", category="Home Appliances")
        regimes = [f["regime"] for f in ms.compliance_flags(c, CONFIG["compliance_keywords"])]
        self.assertIn("BIS", regimes)

    def test_fssai_and_lmpc_flags_for_packed_spice(self):
        c = cand(product_name="Garam Masala Spice 100g Pack", category="Grocery")
        regimes = {f["regime"] for f in ms.compliance_flags(c, CONFIG["compliance_keywords"])}
        self.assertIn("FSSAI", regimes)
        self.assertIn("LMPC", regimes)

    def test_no_flags_for_plain_item(self):
        c = cand(product_name="Adjustable Phone Stand", category="Accessories")
        self.assertEqual(ms.compliance_flags(c, CONFIG["compliance_keywords"]), [])


class RateCardStatusTests(unittest.TestCase):
    def test_repo_rate_cards_are_unverified_and_warn(self):
        cards, warnings = ms.load_rate_cards(ms.RATE_CARD_DIR, CONFIG)
        self.assertEqual(set(cards), set(ms.CHANNELS))
        self.assertEqual(len(warnings), 4)
        self.assertTrue(all("UNVERIFIED" in w for w in warnings))


class RunTests(unittest.TestCase):
    def test_run_writes_pending_report_with_no_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = ms.run_simulation([FIXTURE], rate_card_dir=ms.RATE_CARD_DIR, config=CONFIG,
                                        staging_dir=Path(tmp), stamp="20261218", dry_run=True)
            report = json.loads((Path(tmp) / "product_scout_20261218.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["status"], "PENDING")
        self.assertEqual(report["status"], "PENDING")
        self.assertIsNone(report["approved_by"])
        self.assertTrue(report["dry_run"])
        self.assertFalse(report["rate_cards_verified"])
        self.assertEqual(len(report["results"]), 5)

    def test_missing_column_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.csv"
            with bad.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["candidate_id", "product_name"])
                writer.writerow(["X-1", "Item"])
            with self.assertRaises(ms.SimulatorError):
                ms.read_candidates([bad])

    def test_negative_value_is_refused(self):
        with self.assertRaises(ms.SimulatorError):
            ms.parse_candidate({**ROW, "supplier_landed_cost_inr": "-5"})


if __name__ == "__main__":
    unittest.main()
