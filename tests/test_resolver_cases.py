"""Resolver output against after_approval.rules[].checks of ex-01 to ex-07."""

from pathlib import Path
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolver_helpers import (  # noqa: E402
    FIXTURES, assert_checks_equal, case_turn, catalog, fixture, her_draft, jsonschema, schema_errors,
)
from rulecast.resolver import resolve  # noqa: E402


class SingleTurnCasesTest(unittest.TestCase):
    def check_turn(self, draft: dict, case_id: str, turn: int = 1):
        resolution = resolve(draft, catalog())
        self.assertEqual(resolution.problems, (), f"{case_id} T{turn}")
        want = case_turn(case_id, turn)["after_approval"]["rules"]
        self.assertEqual(len(resolution.adds), len(want), f"{case_id} T{turn}: number of rules")
        for rule, case_rule in zip(resolution.adds, want):
            assert_checks_equal(self, rule.checks, case_rule["checks"], f"{case_id} T{turn} {case_rule['rule']}")
        return resolution

    def test_ex01_safety_stock_days(self):
        self.check_turn(her_draft("ex-01 safety stock"), "ex-01")

    def test_ex03_minimum_units(self):
        self.check_turn(fixture("ex-03.json"), "ex-03")

    def test_ex05_turn1_two_warehouses(self):
        self.check_turn(fixture("ex-05-t1.json"), "ex-05")

    def test_ex02_supplier_closure_skips_lane_without_lead_time(self):
        rule = self.check_turn(her_draft("ex-02 closure"), "ex-02").adds[0]
        self.assertNotIn((5, 21), {(i[0], i[1]) for i in rule.checks[0]["items"]})

    def test_ex04_rhythm_with_stock_exception(self):
        rule = self.check_turn(her_draft("ex-04 calendar exception"), "ex-04").adds[0]
        self.assertNotIn(12, {i[3] for i in rule.checks[0]["items"]})

    def test_ex06_budget_without_drinks(self):
        self.check_turn(her_draft("ex-06 purchase budget"), "ex-06")

    def test_ex07_turn1_closure(self):
        self.check_turn(fixture("ex-07-t1.json"), "ex-07")

    def test_start_policy_is_ignored_for_stock_floors(self):
        draft = her_draft("ex-01 safety stock")
        for policy in ("planning_start", "unspecified"):
            draft["operations"][0]["rules"][0]["time"]["start_policy"] = policy
            self.check_turn(draft, "ex-01")


class DeterminismTest(unittest.TestCase):
    def test_same_draft_gives_identical_output(self):
        for draft in (her_draft("ex-01 safety stock"), fixture("ex-05-t1.json")):
            first = json.dumps(resolve(draft, catalog()).to_dict(), sort_keys=True)
            second = json.dumps(resolve(json.loads(json.dumps(draft)), catalog()).to_dict(), sort_keys=True)
            self.assertEqual(first, second)


@unittest.skipIf(jsonschema is None, "jsonschema is not installed")
class FixturesFollowSchemaTest(unittest.TestCase):
    def test_every_fixture_validates(self):
        for path in sorted(FIXTURES.glob("*.json")):
            self.assertEqual(schema_errors(fixture(path.name)), [], path.name)


if __name__ == "__main__":
    unittest.main()
