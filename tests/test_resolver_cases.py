"""Resolver output against after_approval.rules[].checks of ex-01 to ex-07."""

from datetime import date, timedelta
from fractions import Fraction
import json
import math
from pathlib import Path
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


def variant(name: str, **fields) -> dict:
    """One of the teammate's drafts with some fields of its first rule replaced."""
    draft = her_draft(name)
    draft["operations"][0]["rules"][0].update(fields)
    return draft


SNACKS = {"kind": "match", "field": "category", "values": ["Snacks"]}
DAYS = lambda n: {"value": n, "unit": "days_of_stock"}  # noqa: E731


class LaterFamiliesCasesTest(unittest.TestCase):
    check_turn = SingleTurnCasesTest.check_turn

    def test_ex08_closure_by_calendar_dates(self):
        rule = variant("ex-02 closure", time={"basis": "order_week", "start_policy": "planning_start", "selection": {
            "kind": "date_range", "from_date": "2027-01-25", "to_date": "2027-02-07"}})
        rule["operations"][0]["rules"][0]["scope"]["suppliers"]["values"] = ["Brenkhof Produktion"]
        resolved = self.check_turn(rule, "ex-08").adds[0]
        self.assertTrue(any("weeks 4-5" in d for d in resolved.applied_defaults))

    def test_ex10_pallet_multiple(self):
        self.check_turn(her_draft("ex-10 pallet decision from notes"), "ex-10")

    def test_ex14_quantity_sum(self):
        self.check_turn(her_draft("ex-14 coconut quantity cap"), "ex-14")

    def test_ex16_turn7_arrival_maximum(self):
        rule = resolve(her_draft("ex-16 arrival-triggered maximum"), catalog()).adds[0]
        want = [c for r in case_turn("ex-16", 7)["after_approval"]["rules"] for c in r["checks"]
                if c["type"] == "start_stock_max_on_arrival"]
        self.assertIn(list(rule.checks), [[c] for c in want])

    def test_ex12_turns_1_and_3(self):
        floor = variant("ex-01 safety stock", scope={"products": SNACKS, "suppliers": {"kind": "all"},
                                                     "warehouses": {"kind": "all"}}, bound={"operator": ">=", "amount": DAYS(45)})
        self.check_turn(floor, "ex-12", 1)
        maximum = variant("ex-16 arrival-triggered maximum", bound={"operator": "<=", "amount": DAYS(30)}, scope={
            "products": {"kind": "exclude", "base": {"kind": "all"}, "excluded": SNACKS},
            "suppliers": {"kind": "all"}, "warehouses": {"kind": "all"}})
        rule = resolve(maximum, catalog()).adds[0]
        want = case_turn("ex-12", 3)["after_approval"]["rules"][1]["checks"]
        assert_checks_equal(self, rule.checks, want, "ex-12 T3 maximum")


class CalendarTest(unittest.TestCase):
    def weeks(self, selection: dict):
        draft = variant("ex-02 closure", time={"basis": "order_week", "start_policy": "planning_start",
                                               "selection": selection})
        resolution = resolve(draft, catalog())
        return resolution.adds[0].weeks if resolution.ok else [p.code for p in resolution.problems]

    def test_dates_select_every_week_they_touch_and_months_go_by_monday(self):
        cat = catalog()
        start = date.fromisoformat(cat.planning_start)
        monday = lambda w: start + timedelta(weeks=w - 1)  # noqa: E731
        wednesday, next_tuesday = monday(4) + timedelta(days=2), monday(5) + timedelta(days=1)
        self.assertEqual(self.weeks({"kind": "date_range", "from_date": str(wednesday),
                                     "to_date": str(next_tuesday)}), (4, 5))
        self.assertEqual(self.weeks({"kind": "date_range", "from_date": str(monday(3) + timedelta(days=6)),
                                     "to_date": str(monday(3) + timedelta(days=6))}), (3,))
        february = tuple(w for w in cat.weeks if monday(w).month == 2)
        self.assertEqual(self.weeks({"kind": "month", "year": monday(1).year, "month": 2}), february)
        self.assertEqual(self.weeks({"kind": "month", "year": monday(1).year + 1, "month": 2}), ["week_out_of_range"])


class LaterFamiliesTest(unittest.TestCase):
    def test_minimum_rounds_up_and_maximum_rounds_down(self):
        cat = catalog()
        floor = resolve(variant("ex-01 safety stock", measure="start_stock"), catalog()).adds[0]
        cap = resolve(variant("ex-01 safety stock", bound={"operator": "<=", "amount": DAYS(30)}), catalog()).adds[0]
        self.assertEqual((floor.checks[0]["type"], cap.checks[0]["type"]), ("start_stock_min", "start_stock_max_on_arrival"))
        for (p, w, _, low), (_, _, _, high) in zip(floor.checks[0]["items"], cap.checks[0]["items"]):
            exact_units = Fraction(30 * cat.demand_13[p, w], 91)
            self.assertEqual((low, high), (math.ceil(exact_units), math.floor(exact_units)))

    def test_equal_sum_becomes_two_checks_and_soft_sum_keeps_its_penalty(self):
        draft = variant("ex-14 coconut quantity cap", bound={"operator": "==", "amount": {"value": 3000, "unit": "units"}},
                        strength={"mode": "soft", "penalty_euros_per_measure_unit": 2})
        checks = resolve(draft, catalog()).adds[0].checks
        self.assertEqual([(c["op"], c["penalty"]) for c in checks], [("<=", 2), (">=", 2)])

    def test_arrival_week_basis(self):
        arrival = lambda selection: {"basis": "arrival_week", "start_policy": "planning_start",  # noqa: E731
                                     "selection": selection}
        for name in ("ex-16 arrival-triggered maximum", "ex-14 coconut quantity cap"):
            same = resolve(variant(name, time=arrival({"kind": "planning_horizon"})), catalog())
            self.assertEqual(same.adds[0].checks, resolve(her_draft(name), catalog()).adds[0].checks, name)
        part = resolve(variant("ex-14 coconut quantity cap", time=arrival({"kind": "week_range", "from_week": 5,
                                                                           "to_week": 8})), catalog())
        self.assertEqual([(p.code, p.reply_type) for p in part.problems], [("arrival_weeks", "question")])

    def test_undefined_stock_value_asks(self):
        draft = variant("ex-06 purchase budget", measure="stock_value",
                        aggregation={"mode": "per_product_warehouse_week", "group_by": []})
        (problem,) = resolve(draft, catalog()).problems
        self.assertEqual((problem.code, problem.reply_type), ("undefined_measure", "question"))

    def test_country_without_any_or_all_asks(self):
        draft = her_draft("ex-11 country correction and clarified draft; original instruction remains in context")
        draft["operations"][0]["rules"][0]["scope"]["products"]["quantifier"] = None
        codes = {p.code for p in resolve(draft, catalog()).problems}
        self.assertIn("quantifier_missing", codes)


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
