"""config_bootstrap: CSV validation, dry-run safety, fixture guard, apply behaviour and the readiness scorecard."""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config_bootstrap as cb  # noqa: E402
from common import REPO_ROOT  # noqa: E402

FIX = REPO_ROOT / "scripts" / "tests" / "fixtures" / "onboarding"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_paths(tmp: Path) -> cb.Paths:
    """Temp copies of every live config file, so tests never touch the repository."""
    cfg, rc = tmp / "config", tmp / "rate_cards"
    cfg.mkdir()
    rc.mkdir()
    shutil.copy(REPO_ROOT / "scripts" / "config" / "import_customs_rules.json", cfg / "import.json")
    shutil.copy(REPO_ROOT / "scripts" / "config" / "export_rules.json", cfg / "export.json")
    shutil.copy(REPO_ROOT / "scripts" / "config" / "automation_rules.json", cfg / "auto.json")
    for name in cb.RATE_CARD_FILES:
        shutil.copy(REPO_ROOT / "data" / "rate_cards" / name, rc / name)
    (tmp / "bom.json").write_text(json.dumps({"verified": False, "bom": {}, "stock": {}}), encoding="utf-8")
    return cb.Paths(bom=tmp / "bom.json", import_rules=cfg / "import.json", export_rules=cfg / "export.json",
                    rate_cards=rc, automation_rules=cfg / "auto.json")


def copy_fixture(tmp: Path) -> Path:
    dest = tmp / "onboarding"
    shutil.copytree(FIX, dest)
    return dest


class ValidationTests(unittest.TestCase):
    def sku_rows(self):
        return cb.read_rows(FIX / "master_sku_bom.csv", ("sku_code", "box_item", "box_qty", "bubble_item",
                                                        "bubble_qty", "label_item", "label_qty", "packed_weight_g"))

    def stock_rows(self):
        return cb.read_rows(FIX / "packaging_stock.csv", ("item", "on_hand_qty"))

    def test_fixture_bom_is_complete(self):
        doc, errors = cb.build_bom(self.sku_rows(), self.stock_rows())
        self.assertEqual(errors, [])
        self.assertEqual(doc["bom"]["KT-02"][0], {"item": "BOX-S", "qty_per_unit": "1"})
        self.assertEqual(doc["packed_weight_g"]["EB-01"], "260")

    def test_item_without_stock_row_blocks_bom(self):
        stock = [r for r in self.stock_rows() if r["item"] != "BUBBLE-WRAP-S"]
        _, errors = cb.build_bom(self.sku_rows(), stock)
        self.assertTrue(any("BUBBLE-WRAP-S" in e and "no row" in e for e in errors), errors)

    def test_zero_or_non_numeric_quantities_refused(self):
        rows = self.sku_rows()
        rows[0]["box_qty"] = "0"
        rows[1]["packed_weight_g"] = "heavy"
        _, errors = cb.build_bom(rows, self.stock_rows())
        self.assertTrue(any("KT-02 box_qty" in e for e in errors))
        self.assertTrue(any("EB-01 packed_weight_g" in e for e in errors))

    def test_duplicate_sku_refused(self):
        rows = self.sku_rows() + [self.sku_rows()[0]]
        _, errors = cb.build_bom(rows, self.stock_rows())
        self.assertTrue(any("duplicate" in e for e in errors))

    def test_fixture_profile_is_complete(self):
        rows = cb.read_rows(FIX / "company_profile.csv", ("field", "value"))
        values, errors = cb.build_profile(rows)
        self.assertEqual(errors, [])
        self.assertEqual(values["gstin"], "27AAAAA0000A1Z5")

    def test_bad_format_and_placeholder_refused(self):
        rows = [{"field": "gstin", "value": "27BAD"}, {"field": "iec", "value": "[REPLACE_IEC_10_DIGIT]"},
                {"field": "lut_arn", "value": "AD330"}, {"field": "ad_code", "value": "12A"}]
        _, errors = cb.build_profile(rows)
        joined = " | ".join(errors)
        self.assertIn("gstin has an invalid format", joined)
        self.assertIn("iec is blank or a placeholder", joined)
        self.assertIn("lut_arn has an invalid format", joined)
        self.assertIn("ad_code has an invalid format", joined)

    def test_unknown_profile_field_refused(self):
        _, errors = cb.build_profile([{"field": "gstn", "value": "x"}])
        self.assertTrue(any("unknown field 'gstn'" in e for e in errors))


class BootstrapRunTests(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            paths = make_paths(tmp)
            before = {p: sha(p) for p in (paths.bom, paths.import_rules, paths.export_rules, paths.automation_rules)}
            result = cb.bootstrap(FIX, apply=False, paths=paths)
            self.assertEqual(result["written"], [])
            self.assertEqual(before, {p: sha(p) for p in before})
            self.assertEqual(result["scorecard"][0]["status"], "READY_TO_APPLY")

    def test_apply_refuses_the_fixture_folder(self):
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaisesRegex(cb.ConfigError, "fixture folder"):
                cb.bootstrap(FIX, apply=True, paths=make_paths(Path(t)))

    def test_apply_writes_valid_sections_and_keeps_other_keys(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            paths = make_paths(tmp)
            folder = copy_fixture(tmp)
            result = cb.bootstrap(folder, apply=True, paths=paths)
            bom = json.loads(paths.bom.read_text(encoding="utf-8"))
            self.assertTrue(bom["verified"])
            self.assertEqual(bom["bom"]["EB-01"][1], {"item": "BUBBLE-WRAP-S", "qty_per_unit": "1"})
            imp = json.loads(paths.import_rules.read_text(encoding="utf-8"))
            self.assertEqual(imp["importer"]["gstin"], "27AAAAA0000A1Z5")
            self.assertFalse(imp["ca_verified"])  # bootstrap never grants CA sign-off
            exp = json.loads(paths.export_rules.read_text(encoding="utf-8"))
            self.assertEqual(exp["lut"]["lut_arn"], "AD3303260FAKE01")
            self.assertEqual(exp["lut"]["lut_financial_year"], "2026-27")  # untouched key kept
            self.assertEqual(len(result["written"]), 3)

    def test_invalid_profile_does_not_touch_config_but_bom_still_writes(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            paths = make_paths(tmp)
            folder = copy_fixture(tmp)
            text = (folder / "company_profile.csv").read_text(encoding="utf-8").replace("27AAAAA0000A1Z5", "27BAD")
            (folder / "company_profile.csv").write_text(text, encoding="utf-8")
            before = sha(paths.import_rules), sha(paths.export_rules)
            result = cb.bootstrap(folder, apply=True, paths=paths)
            self.assertEqual((sha(paths.import_rules), sha(paths.export_rules)), before)
            self.assertTrue(json.loads(paths.bom.read_text(encoding="utf-8"))["verified"])
            self.assertTrue(result["errors"]["profile"])

    def test_incomplete_bom_is_not_written(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            paths = make_paths(tmp)
            folder = copy_fixture(tmp)
            (folder / "packaging_stock.csv").write_text("item,on_hand_qty\nBOX-S,8\n", encoding="utf-8")
            before = sha(paths.bom)
            cb.bootstrap(folder, apply=True, paths=paths)
            self.assertEqual(sha(paths.bom), before)

    def test_scorecard_keeps_ca_and_rate_items_awaiting(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            paths = make_paths(tmp)
            result = cb.bootstrap(copy_fixture(tmp), apply=True, paths=paths)
            statuses = {row["item"]: row["status"] for row in result["scorecard"]}
            self.assertEqual(statuses["packaging BOM (data/packaging_bom.json)"], "VERIFIED")
            self.assertEqual(statuses["import profile (import_customs_rules.json)"], "AWAITING_CA_SIGNOFF")
            self.assertEqual(statuses["rate card (courier_rates.json)"], "AWAITING_RATE_SLABS")
            self.assertNotIn("VERIFIED", [s for k, s in statuses.items() if "rate card" in k])

    def test_missing_folder_reports_awaiting_input(self):
        with tempfile.TemporaryDirectory() as t:
            result = cb.bootstrap(Path(t) / "absent", apply=False, paths=make_paths(Path(t)))
            self.assertFalse(result["input_present"])
            self.assertEqual(result["scorecard"][0]["status"], "AWAITING_INPUT")


if __name__ == "__main__":
    unittest.main()
