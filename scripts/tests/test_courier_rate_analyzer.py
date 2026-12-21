import argparse
import csv
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import courier_rate_analyzer as cr  # noqa: E402

RATE_CARD = SCRIPTS.parent / "data" / "rate_cards" / "courier_rates.json"
D = Decimal


def card(**overrides):
    base = {
        "gst_pct": 0, "reverse_multiplier": 1.0, "packaging_loss_on_rto_inr": 25.0, "default_zone": "rest_of_india",
        "state_zone_map": {"local_tn": ["TN"]},
        "policy": {"cod_block_order_value_inr": 1500, "cod_block_rto_pct": 10.0},
        "couriers": {
            "cheap": {"cod_fee_pct": 0, "cod_fee_min_inr": 0,
                      "zones": {"rest_of_india": {"slab_0_5": 50, "slab_1_0": 50, "additional_0_5": 10,
                                                  "rto_pct": 20, "avg_delivery_days": 4, "pickup_sla_score": 0.8}}},
            "steady": {"cod_fee_pct": 0, "cod_fee_min_inr": 0,
                       "zones": {"rest_of_india": {"slab_0_5": 60, "slab_1_0": 60, "additional_0_5": 10,
                                                   "rto_pct": 2, "avg_delivery_days": 3, "pickup_sla_score": 0.95}}},
        },
    }
    base.update(overrides)
    return base


class WeightTests(unittest.TestCase):
    def test_dead_weight_rounded_up_to_half_kg(self):
        r = cr.chargeable_kg(D("400"), D("10"), D("10"), D("10"))  # vol 0.2 kg, dead 0.4 kg
        self.assertEqual(r["basis"], "dead_weight")
        self.assertEqual(r["chargeable_kg"], "0.5")

    def test_volumetric_rounded_up_to_next_half_kg(self):
        r = cr.chargeable_kg(D("500"), D("30"), D("20"), D("10"))  # vol 1.2 kg beats dead 0.5 kg
        self.assertEqual(r["basis"], "volumetric")
        self.assertEqual(r["chargeable_kg"], "1.5")

    def test_exact_half_kg_is_not_bumped(self):
        r = cr.chargeable_kg(D("1000"), D("10"), D("10"), D("10"))
        self.assertEqual(r["chargeable_kg"], "1.0")


class SlabTests(unittest.TestCase):
    def test_slab_steps(self):
        z = {"slab_0_5": 50, "slab_1_0": 60, "additional_0_5": 10}
        self.assertEqual(cr.slab_price(z, D("0.5")), D("50"))
        self.assertEqual(cr.slab_price(z, D("1.0")), D("60"))
        self.assertEqual(cr.slab_price(z, D("1.5")), D("70"))
        self.assertEqual(cr.slab_price(z, D("2.5")), D("90"))  # 60 + 3 x 10


class RankingTests(unittest.TestCase):
    def test_low_rto_courier_beats_cheap_high_rto_courier_on_prepaid(self):
        # cheap: 50 + 0.20 x (50 + 25) = 65.00 ; steady: 60 + 0.02 x (60 + 25) = 61.70
        ranking = cr.rank_couriers(card(), zone="rest_of_india", kg=D("1.0"), payment="PREPAID", order_value=D("900"))
        self.assertEqual(ranking[0]["courier"], "steady")
        self.assertTrue(ranking[0]["recommended"])
        self.assertEqual(ranking[0]["effective_landed_cost_inr"], D("61.70"))
        self.assertEqual(ranking[1]["effective_landed_cost_inr"], D("65.00"))

    def test_cod_fee_is_added_for_cod_orders_only(self):
        c = card()
        c["couriers"]["steady"]["cod_fee_pct"] = 2.0
        c["couriers"]["steady"]["cod_fee_min_inr"] = 30
        prepaid = {r["courier"]: r for r in cr.rank_couriers(c, zone="rest_of_india", kg=D("1.0"), payment="PREPAID", order_value=D("1000"))}
        cod = {r["courier"]: r for r in cr.rank_couriers(c, zone="rest_of_india", kg=D("1.0"), payment="COD", order_value=D("1000"))}
        self.assertEqual(prepaid["steady"]["cod_fee_inr"], D("0.00"))
        self.assertEqual(cod["steady"]["cod_fee_inr"], D("30.00"))  # max(min 30, 2% of 1000 = 20) = 30

    def test_policy_blocks_high_rto_courier_on_large_cod_order(self):
        # cheap has 20% RTO (above 10%) on a COD order above 1500 -> blocked, even though it is cheaper
        ranking = cr.rank_couriers(card(), zone="rest_of_india", kg=D("1.0"), payment="COD", order_value=D("2000"))
        by_name = {r["courier"]: r for r in ranking}
        self.assertTrue(by_name["cheap"]["policy_blocked"])
        self.assertFalse(by_name["steady"]["policy_blocked"])
        self.assertEqual(ranking[0]["courier"], "steady")
        self.assertTrue(ranking[0]["recommended"])

    def test_no_recommendation_when_every_courier_is_blocked(self):
        c = card()
        c["couriers"]["steady"]["zones"]["rest_of_india"]["rto_pct"] = 25
        ranking = cr.rank_couriers(c, zone="rest_of_india", kg=D("1.0"), payment="COD", order_value=D("2000"))
        self.assertTrue(all(r["policy_blocked"] for r in ranking))
        self.assertFalse(any(r["recommended"] for r in ranking))


class QuoteRefusalTests(unittest.TestCase):
    def _args(self, **kw):
        base = dict(state="TN", payment="PREPAID", order_value="500", dead_weight_g="300", length_cm="10",
                    width_cm="10", height_cm="10", dry_run=True)
        return argparse.Namespace(**{**base, **kw})

    def test_run_quote_uses_state_zone(self):
        c = card(state_zone_map={"local_tn": ["TN"]}, default_zone="rest_of_india")
        c["couriers"]["steady"]["zones"]["local_tn"] = dict(c["couriers"]["steady"]["zones"]["rest_of_india"])
        c["couriers"]["cheap"]["zones"]["local_tn"] = dict(c["couriers"]["cheap"]["zones"]["rest_of_india"])
        result = cr.run_quote(self._args(state="tn"), c)
        self.assertEqual(result["input"]["zone"], "local_tn")
        self.assertEqual(result["status"], "PENDING")

    def test_bad_payment_mode_is_refused(self):
        with self.assertRaises(cr.CourierError):
            cr.run_quote(self._args(payment="UPI"), card())


class WeightAuditTests(unittest.TestCase):
    def _write(self, folder: Path, billing_rows: list[list[str]]):
        b = folder / "billing.csv"
        with b.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(cr.BILLING_COLUMNS)
            w.writerows(billing_rows)
        m = folder / "master.csv"
        with m.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(cr.MASTER_COLUMNS)
            w.writerows([["SKU-A", "1.0"], ["SKU-B", "1.5"]])
        return b, m

    def _args(self, billing, master):
        return argparse.Namespace(billing=billing, master_weights=master, dry_run=True)

    def test_overweight_billing_is_disputed_with_recoverable_amount(self):
        # billed 1.5 kg vs master 1.0 kg on delhivery local_tn: master price 55 x 1.18 = 64.90; billed 118.00
        real = cr.load_card(RATE_CARD)[0]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            b, m = self._write(folder, [["AWB1", "delhivery", "SKU-A", "local_tn", "1.5", "118.00"]])
            summary = cr.run_weight_audit(self._args(b, m), real, folder, "20261221")
            text = (folder / "weight_disputes_20261221.csv").read_text(encoding="utf-8")
        self.assertEqual(summary["disputes"], 1)
        self.assertEqual(summary["total_recoverable_overcharge_inr"], "53.10")
        self.assertIn("AWB1", text)

    def test_matching_or_lighter_weight_is_not_flagged(self):
        real = cr.load_card(RATE_CARD)[0]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            b, m = self._write(folder, [["AWB2", "delhivery", "SKU-A", "local_tn", "1.0", "68.88"],
                                        ["AWB3", "delhivery", "SKU-B", "local_tn", "1.2", "90.00"]])
            summary = cr.run_weight_audit(self._args(b, m), real, folder, "20261221")
        self.assertEqual(summary["flagged_billed_above_master"], 0)  # AWB3 1.2 is below master 1.5
        self.assertEqual(summary["disputes"], 0)

    def test_overweight_but_not_overpriced_is_skipped_not_disputed(self):
        real = cr.load_card(RATE_CARD)[0]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            b, m = self._write(folder, [["AWB4", "delhivery", "SKU-A", "local_tn", "1.5", "50.00"]])
            summary = cr.run_weight_audit(self._args(b, m), real, folder, "20261221")
        self.assertEqual(summary["flagged_billed_above_master"], 1)
        self.assertEqual(summary["disputes"], 0)
        self.assertEqual(summary["skipped"][0]["awb"], "AWB4")


class VerificationStatusTests(unittest.TestCase):
    def test_repo_courier_card_is_unverified(self):
        _, warnings = cr.load_card(RATE_CARD)
        self.assertTrue(any("UNVERIFIED" in w for w in warnings))


if __name__ == "__main__":
    unittest.main()
