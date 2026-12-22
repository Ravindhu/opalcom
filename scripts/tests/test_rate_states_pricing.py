"""Tests for state coverage, unknown-state fallback, MRP-capped nudges and AI price limits."""
import json
import sys
from datetime import date
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_fallback  # noqa: E402
import ad_margin_controller as amc  # noqa: E402
import cod_firewall as cf  # noqa: E402
from common import REPO_ROOT  # noqa: E402
from config_util import load_automation_rules  # noqa: E402
from courier_rate_analyzer import RATE_CARD, load_card, normalize_state, resolve_zone  # noqa: E402

CARD, _ = load_card(RATE_CARD)
RULES = load_automation_rules()


def order(**kw):
    base = {"so_no": "SO-T", "payment": "COD", "order_value_inr": "1200", "state": "AS", "confirmation_status": "NONE"}
    base.update(kw)
    return base


class StateCoverageTests(unittest.TestCase):
    def test_every_alias_target_is_in_a_zone(self):
        mapped = {s for states in CARD["state_zone_map"].values() for s in states}
        self.assertEqual(set(CARD["state_aliases"].values()) - mapped, set())

    def test_union_territories_have_explicit_zones(self):
        expected = {"DL": "rest_of_india", "CH": "rest_of_india", "PY": "south_metro", "LD": "ne_jk",
                    "AN": "ne_jk", "DN": "rest_of_india", "DD": "rest_of_india", "JK": "ne_jk", "LA": "ne_jk"}
        for code, zone in expected.items():
            with self.subTest(code=code):
                self.assertEqual(resolve_zone(code, CARD), (zone, True))

    def test_full_names_resolve_to_codes(self):
        self.assertEqual(normalize_state("Tamil Nadu", CARD), "TN")
        self.assertEqual(resolve_zone("  tamil   nadu ", CARD), ("local_tn", True))
        self.assertEqual(normalize_state("Delhi", CARD), "DL")

    def test_unknown_state_falls_back_to_default_zone(self):
        self.assertEqual(resolve_zone("Atlantis", CARD), ("rest_of_india", False))


class CodFallbackTests(unittest.TestCase):
    def test_unknown_state_low_value_clears_with_warning_reason(self):
        out = cf.decide(order(state="Atlantis"), CARD, RULES)
        self.assertEqual(out["decision"], "CLEAR_FOR_AWB")
        self.assertEqual(out["zone"], "rest_of_india")
        self.assertTrue(any("not in rate card" in r for r in out["reasons"]))

    def test_unknown_state_high_value_still_holds(self):
        out = cf.decide(order(state="Atlantis", order_value_inr="2600"), CARD, RULES)
        self.assertFalse(out["clear_for_awb"])
        self.assertEqual(out["decision"], "HOLD_FOR_WHATSAPP_CONFIRM")

    def test_known_full_name_is_not_flagged(self):
        out = cf.decide(order(state="Tamil Nadu"), CARD, RULES)
        self.assertEqual(out["zone"], "local_tn")
        self.assertFalse(any("not in rate card" in r for r in out["reasons"]))


class BuyboxMrpCapTests(unittest.TestCase):
    def setUp(self):
        self.rows = {r["sku_code"]: r for r in amc.read_metrics(amc.FIXTURE)}

    def test_upward_nudge_capped_at_mrp(self):
        row = dict(self.rows["LB-04"], competitor_buybox_price="1500.00")  # target 1499, MRP 1299
        bb = amc.evaluate_buybox(row, RULES, Decimal(25))
        self.assertEqual(bb["action"], "BUYBOX_NUDGE")
        self.assertEqual(bb["proposed"], "1299.00")
        self.assertIn("capped at MRP", bb["reason"])

    def test_nudge_below_floor_blocked_even_with_mrp_room(self):
        row = dict(self.rows["KT-02"], competitor_buybox_price="800.00", mrp_inr="2000.00")
        self.assertEqual(amc.evaluate_buybox(row, RULES, Decimal(25))["action"], "NO_ACTION")

    def test_deal_lock_blocks_upward_nudge(self):
        row = dict(self.rows["TL-03"], competitor_buybox_price="1900.00")
        self.assertEqual(amc.evaluate_buybox(row, RULES, Decimal(28))["action"], "LOCKED")


class AiLimitTests(unittest.TestCase):
    def test_unverified_pricing_refuses_live_fallback(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        data = json.loads((REPO_ROOT / "scripts" / "config" / "ai_pricing.json").read_text(encoding="utf-8"))
        data.pop("verified", None)
        pricing_path = d / "ai_pricing.json"
        pricing_path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ai_fallback.AiFallbackError, "not owner-verified"):
            ai_fallback.gate(date(2026, 12, 22), usage_path=d / "usage.json",
                             pricing_path=pricing_path, env={"ANTHROPIC_API_KEY": "sk-ant-api03-test0000000000000000"})

    PRICING = json.loads((REPO_ROOT / "scripts" / "config" / "ai_pricing.json").read_text(encoding="utf-8"))

    def test_standard_tier_price_in_inr(self):
        # 1M input at $0.10 plus 1M output at $0.50 is $0.60, which is Rs 51.60 at 86.0
        self.assertEqual(ai_fallback.cost_inr(1_000_000, 1_000_000, self.PRICING), Decimal("51.60"))

    def test_prompt_above_standard_tier_is_refused_before_any_network_call(self):
        with self.assertRaises(ai_fallback.AiFallbackError):
            ai_fallback.call_json("x" * (ai_fallback.MAX_PROMPT_CHARS + 1), "fake-key-not-used")


if __name__ == "__main__":
    unittest.main()
